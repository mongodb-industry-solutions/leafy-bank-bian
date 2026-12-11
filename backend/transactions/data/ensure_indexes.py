"""Idempotent index creator for the transactions service's collections.

Run: ``python -m data.ensure_indexes`` from ``backend/transactions``.

``create_index`` is idempotent — re-running is a no-op when the index already
matches. This script does not seed data.

Both collections are keyed by paymentId in the service's own reads
(transactions_service.get_transactions, payments_service.retrieve_payment) and
in the ledger's trace_payment monitor query, which previously ran a COLLSCAN on
every trace poll.
"""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv
from pymongo import ASCENDING, DESCENDING

from contexts.payment_rail.domain import gpi
from database.connection import MongoDBConnection

logger = logging.getLogger(__name__)

# payments.paymentId is the server-generated natural key (one doc per payment);
# transactions may hold several docs per paymentId (debit/credit legs), so its
# index is non-unique.
PAYMENTS_INDEXES = [
    {"name": "idx_payment_id", "keys": [("paymentId", ASCENDING)]},
    # Cutoff release: the release, the janitor and the agent sweeps find a run's payments by
    # tag. PARTIAL, because only demo-clock payments carry `demo`.
    {"name": "idx_payments_demo_run", "keys": [("demo.clockRunId", ASCENDING)],
     "partialFilterExpression": {"demo.clockRunId": {"$exists": True}}},
    # The back-office workflow list sorts newest-first and filters by status, so createdAt
    # leads and status follows: this serves both the unfiltered list (sort alone) and the
    # status-filtered one. Doc 16 B2 asserted `idx_payments_customerId_createdAt` and
    # `idx_payments_debtorAccount_status` already existed — neither ever did; this is the
    # index that claim needed. Without it the list COLLSCANs and blocking-sorts `payments`.
    {
        "name": "idx_payments_createdAt_status",
        "keys": [("createdAt", DESCENDING), ("status", ASCENDING)],
    },
    # idempotency.idempotencyKey is the caller's retry key, and UNIQUE here is load-bearing,
    # not an optimisation: capture's find_one pre-check cannot serialise concurrent identical
    # requests on its own, so without this constraint two racing callers both pass the
    # check and both move money. The DuplicateKeyError handler in capture.py is what
    # makes the second caller an idempotent replay — and it can only fire if this index
    # exists.
    #
    # Stage 1 (R7) moved this off `endToEndId`, which now carries the ISO 20022
    # EndToEndIdentification and nothing else. The 2026-09-22 Doina review relocated the
    # field from flat `idempotencyKey` to nested `idempotency.idempotencyKey` (her proposed
    # `idempotency{}` object) — the index path moved with it.
    #
    # ⚠️ PARTIAL, not sparse. `payment_document.build` initialises `idempotency:
    # {idempotencyKey: null, duplicateOf: null}` — the subdoc is PRESENT with a null leaf.
    # A unique *sparse* index on a nested path treats the path as present (the parent exists)
    # and indexes the null, so two payments with an unset key collide on the unique
    # constraint — the E11000 we hit on the first live Initiate after applying the sparse
    # index (2026-09-23). The FakeCollection `unique_on` emulation skips `None` (it checks
    # `val is not None`), so the hermetic suite did NOT catch this — a hermetic-vs-live
    # divergence. A partialFilterExpression on `$type: "string"` indexes only docs where
    # the key is an actual string, excluding both null and missing, which is the correct
    # shape for an optional nested retry key. (Same lesson as defects.md `fixture-fidelity` /
    # `repo-is-not-the-database`: the fake and the real server are not the same type system.)
    #
    # APPLIED on Atlas (`fsi-bian-test-db`, verified 2026-11-19: unique, partial `$type:
    # string`). The UI now sends `Idempotency-Key` (`useSubmitKey`), so this index is LIVE
    # and load-bearing: capture.py's find_one pre-check dedupes sequential retries, but only
    # this constraint stops two concurrent requests with the same key from both moving money.
    #
    # **Any new database/deployment must have this index before the frontend points at it.**
    # Run `python -m data.ensure_indexes` as part of standing one up.
    #
    # Also for the Atlas run: `create_index` never drops, so the old
    # `idx_end_to_end_id_unique` survives until dropped by hand. Harmless (endToEndId is
    # server-derived and unique per payment) but dead weight — drop it then.
    {
        "name": "idx_idempotency_key_unique",
        "keys": [("idempotency.idempotencyKey", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"idempotency.idempotencyKey": {"$type": "string"}},
    },
    # The gpi tracker's fallback for an untracked payment (`get_tracking`): resolves a UETR
    # with no GPI events yet. Non-unique — an inbound and its return can share one.
    {"name": "idx_payments_uetr", "keys": [("uetr", ASCENDING)]},
    # `payments` is shared with ~145k smart-routing docs that carry no `lifecycle`, so these
    # are PARTIAL on the lifecycle field existing: the index holds only this demo's payments.
    # Serves `settle.complete_due` (5-15s poll; ESR: two equalities, then the submittedAt
    # range) and the statement worker's SETTLED-wires read. The `$ne null` / `$in [null,..]`
    # predicates stay out of the key: they cannot bound a scan and run on the few fetched docs.
    # Before: COLLSCAN of ~145k docs every poll, the IST-Shared CPU alert of 2026-11-30.
    {"name": "idx_payments_settlement_lifecycle",
     "keys": [("lifecycle.settlementStatus", ASCENDING), ("lifecycle.currentState", ASCENDING),
              ("clearing.submittedAt", ASCENDING)],
     "partialFilterExpression": {"lifecycle.settlementStatus": {"$exists": True}}},
    # The ledger reconciliation sweep (`currentState $in [SETTLED, POSTED]`,
    # `reconciliationStatus $ne RECONCILED`). Same partial reasoning as above.
    {"name": "idx_payments_recon_lifecycle",
     "keys": [("lifecycle.currentState", ASCENDING), ("lifecycle.reconciliationStatus", ASCENDING)],
     "partialFilterExpression": {"lifecycle.currentState": {"$exists": True}}},
    # Activity list + its total (`workflow_read_service.list_payments`, newest first) and the
    # dashboard's windowed reads, all filtered by `OWN_PAYMENTS` (`sourceSystem $in`). The
    # `$in` bounds the seek to our two tags, so the ~145k smart-routing docs are never read;
    # `createdAt` second serves the sort per tag. Leading on sourceSystem matters: an index
    # is only eligible when the query constrains its keys, and the count has no createdAt.
    {"name": "idx_payments_source_createdAt",
     "keys": [("sourceSystem", ASCENDING), ("createdAt", DESCENDING)]},
]

# `transactions` is shared with the ThreatSight 360 demo, which adds ~21k docs stamped
# sourceSystem "threatsight360". The three indexes below keep Leafy Bank's own reads
# independent of that volume; without them each read COLLSCANned the whole collection
# and blocking-sorted it just to return `limit` rows.
#
# Deliberately NOT partial indexes on sourceSystem: an equality seek on an account id
# already bounds the scan to matching entries (T360 docs carry their own account ids and
# are never visited), so a partialFilterExpression would only save index bytes while
# adding a filter/query coupling that fails silently if the two drift apart.
TRANSACTIONS_INDEXES = [
    {"name": "idx_payment_id", "keys": [("paymentId", ASCENDING)]},
    # accounts_service.get_recent_activity matches ownership with an $or over both
    # sides, so each branch needs its own index; the sort keys trail the seek key so
    # the planner can SORT_MERGE the branches and honour `limit` with no blocking sort.
    {"name": "idx_payer_account_booking", "keys": [
        ("payer.accountId", ASCENDING), ("bookingDate", DESCENDING), ("_id", DESCENDING),
    ]},
    {"name": "idx_payee_account_booking", "keys": [
        ("payee.accountId", ASCENDING), ("bookingDate", DESCENDING), ("_id", DESCENDING),
    ]},
    # pipeline_read_service.list_transactions has no account to seek on — sourceSystem
    # is its only filter, so it leads here, with createdAt trailing to serve the sort
    # and the accompanying count_documents straight from the index.
    {"name": "idx_source_system_created", "keys": [
        ("sourceSystem", ASCENDING), ("createdAt", DESCENDING),
    ]},
    # At most one reversal per original transaction. `compensation.return_of_funds` checks
    # with a find_one first, but a read-then-insert cannot serialise concurrent callers on its
    # own (write skew); this makes the invariant hold at the server, independent of which other
    # documents the transaction happens to touch. PARTIAL on `$type: "string"`, not sparse:
    # originals carry no `reversalOf`, and T360 docs share this collection.
    {
        "name": "idx_reversal_of_unique",
        "keys": [("reversalOf", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"reversalOf": {"$type": "string"}},
    },
    # An outgoing ACH debit credits the customer once, when it settles. The settlement credit
    # carries `settlementCreditOf: <paymentId>`; this holds that to one doc per payment even if two
    # workers race past the in-transaction check. A partial index on `reversalOf` being absent
    # is not expressible (`$exists: false` is unsupported), hence the dedicated field.
    {
        "name": "idx_txn_settlement_credit_of_unique",
        "keys": [("settlementCreditOf", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"settlementCreditOf": {"$type": "string"}},
    },
]


# `routingSnapshots` is insert-only by design (Doina L500: immutable routing evidence). A
# unique index on the natural key is still right — a duplicate snapshot id would mean two
# routing decisions claiming to be the same one. (Stage 4b's commitment was folded into
# `payments.order` per Doina's Aug 27 target model, L427-429 — no `paymentOrders` index.)
ROUTING_SNAPSHOTS_INDEXES = [
    {
        "name": "idx_routing_snapshot_id_unique",
        "keys": [("routingSnapshotId", ASCENDING)],
        "unique": True,
    },
    {"name": "idx_routing_snapshots_payment_id", "keys": [("paymentId", ASCENDING)]},
]

# Stage 5's two collections (doc 19 B3, B7). Same situation as stage 4's: neither is in the
# canonical spec, so neither carries a spec-declared index list.
#
# `paymentExecutions` is append-only per *attempt*, so `(paymentId, attempt)` is the natural
# compound read key — "every attempt for this payment, in order" is the query stage 9's repair
# view will make. NOT unique: it would be correct today, but a unique constraint on an
# append-only artifact is the kind of thing that turns a future concurrent retry into a lost
# execution record rather than a duplicate one.
PAYMENT_EXECUTIONS_INDEXES = [
    {
        "name": "idx_payment_execution_id_unique",
        "keys": [("paymentExecutionId", ASCENDING)],
        "unique": True,
    },
    {
        "name": "idx_payment_executions_payment_attempt",
        "keys": [("paymentId", ASCENDING), ("attempt", ASCENDING)],
    },
    # ACH: returns and NOCs find the original entry by trace number, and one trace number is
    # one entry. Partial on a string so wire executions (no traceNumber) and queued ACH entries
    # (null until batched) stay out of the key.
    {
        "name": "idx_payment_execution_trace_number_unique",
        "keys": [("traceNumber", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"traceNumber": {"$type": "string"}},
    },
    # A return or NOC is processed once per original trace number and code (Dec 3, guardrails).
    # `inboundKey` is "<originalTraceNumber>:<R-code or C-code>", set only on nacha.return and
    # nacha.noc documents, so every other execution stays out of the key.
    {
        "name": "idx_payment_execution_inbound_key_unique",
        "keys": [("inboundKey", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"inboundKey": {"$type": "string"}},
    },
    # The ledger's FILE reconciliation sweep sums the entries a file delivered by `achFileId`
    # (every cycle, for each file whose item is not yet RECONCILED).
    {
        "name": "idx_payment_execution_ach_file",
        "keys": [("achFileId", ASCENDING)],
        "partialFilterExpression": {"achFileId": {"$type": "string"}},
    },
]

# `settlementPositions` — one position per payment per leg (PRIMARY, COVER, RETURN). Partial on
# `paymentId` being a string so a later position with no payment (ACH's net position per
# window, direction and value date) is outside this key and gets its own index. Legacy rows
# without `leg` are indexed as null: run `data.backfill_settlement_position_leg` first, or the
# build fails on the duplicates a DELAYED retry left behind.
SETTLEMENT_POSITIONS_INDEXES = [
    {
        "name": "idx_settlement_position_payment_leg_unique",
        "keys": [("paymentId", ASCENDING), ("leg", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"paymentId": {"$type": "string"}},
    },
    # ACH net positions (ACH-DR-4): one per (flow, window, direction, value date), no `paymentId`.
    # Partial on `rail` so wire positions stay outside this key. `flow` is INBOUND for the entries
    # Leafy receives as RDFI and absent (null in the key) for outbound ones, so the two never collide
    # (phase 6, decision 12). Rollout: the index first shipped without `flow`; `recreate_if_changed`
    # drops and recreates it on the next run (uniqueness is unenforced between the two calls).
    {
        "name": "idx_settlement_position_ach_net_unique",
        "keys": [("flow", ASCENDING), ("window", ASCENDING), ("direction", ASCENDING),
                 ("valueDate", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"rail": "ACH"},
        "recreate_if_changed": True,
    },
]

# `achFiles` (ACH-DR-2): one document per outbound or inbound file. `fileHash` is the
# idempotency key for an inbound file, so a re-delivered file collides instead of posting twice.
# The key is partial on `direction`, so an outbound file with the same bytes cannot collide with an
# inbound one. Rollout: the index first shipped without the direction filter; `recreate_if_changed`
# drops and recreates it on the next run (uniqueness is unenforced between the two calls).
ACH_FILES_INDEXES = [
    {"name": "idx_ach_file_id_unique", "keys": [("achFileId", ASCENDING)], "unique": True},
    {
        "name": "idx_ach_file_hash_unique",
        "keys": [("fileHash", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"direction": "INBOUND", "fileHash": {"$type": "string"}},
        "recreate_if_changed": True,
    },
    {"name": "idx_ach_files_direction_status", "keys": [("direction", ASCENDING), ("status", ASCENDING)]},
    {"name": "idx_ach_files_window_date", "keys": [("window", ASCENDING), ("settlementDate", ASCENDING)]},
]

# `achReceiverProfiles` (ACH phase 5): the corrected receiver details a notification of change
# leaves for future entries. One per originator and receiver as originally supplied.
ACH_RECEIVER_PROFILES_INDEXES = [
    {"name": "idx_ach_receiver_profile_key_unique", "keys": [("key", ASCENDING)], "unique": True},
    {"name": "idx_ach_receiver_profile_id_unique", "keys": [("receiverProfileId", ASCENDING)],
     "unique": True},
]

# `achAuthorizations` (ACH phase 5): the debit authorization records an outgoing ACH debit is checked
# against at stage 2. Seeded for the demo; consent capture is out of scope.
ACH_AUTHORIZATIONS_INDEXES = [
    {"name": "idx_ach_authorization_id_unique", "keys": [("authorizationId", ASCENDING)], "unique": True},
]

# `canonicalJsonStorage` — the one collection for both demos. Insert-only on our side:
# nothing updates a message record, because a re-mapping is a new attempt with a new message.
#
# ⚠️ fsi-payments-processing also writes here (flat `MT103_to_JSON` conversion records with
# `_id` = run UUID or SHA-256, `conversionId`, `jsonData`, `metadata`). Every unique index
# below must therefore be partial on a field only our documents carry. The spec's old
# `id` / `jsonData.transactionRef` unique indexes were never applied and must stay out.
PAYMENT_MESSAGES_INDEXES = [
    # Partial on `paymentMessageId` existing so the same collection can also hold
    # payments-processing conversion records, which carry no `paymentMessageId`: a plain
    # unique index would index each of them as null and reject the second (E11000). Every
    # leaf-bank-bian message has one, and every lookup by it is an equality, which implies
    # the filter, so the index still serves the read path (defect 2026-09-28 A6).
    # `recreate_if_changed`: the index first shipped without the filter, and `create_index`
    # cannot change options on an existing name.
    {
        "name": "idx_payment_message_id_unique",
        "keys": [("paymentMessageId", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"paymentMessageId": {"$exists": True}},
        "recreate_if_changed": True,
    },
    {"name": "idx_payment_messages_payment_id", "keys": [("paymentId", ASCENDING)]},
    # The incoming flow makes one payment carry up to three messages (the received
    # pacs.008, the pacs.002 acknowledgement, and possibly a pacs.004 return), so the
    # deep-dive panel now selects BY PURPOSE rather than taking the only row. A compound
    # index on `(paymentId, purpose)` serves that; the `paymentId`-only index above still
    # serves the "all messages for this payment" read, which is the prefix.
    #
    # ⚠️ NOT partial on `purpose`: pre-incoming documents carry no `purpose` field at all,
    # and a partial index would exclude every one of them from a query that does not
    # constrain it — defect 2026-09-28 A6, where a partial index added for a write
    # invariant could not serve the read path on the same keys.
    {
        "name": "idx_payment_messages_payment_purpose",
        "keys": [("paymentId", ASCENDING), ("purpose", ASCENDING)],
    },
    # Reconciliation plan A1 — one camt.053 statement per (nostro, window start). Two
    # concurrent generators compute the same `window.from`; this rejects the loser
    # (`statement.generate_statement` catches it and returns the winner). Partial on
    # `purpose` is safe here, unlike the index above: every statement read constrains
    # `purpose: ACCOUNT_STATEMENT`, so the filter never excludes a query's own rows.
    {
        "name": "idx_statement_window_unique",
        "keys": [("statement.accountCode", ASCENDING), ("statement.window.from", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"purpose": "ACCOUNT_STATEMENT"},
    },
    # One correcting camt.053 per escalated exception. The worker and the "Corrected
    # statement now" button can race; the window index does not stop them because the
    # loser sees the winner as `previous` and gets a fresh window.
    # (`statement.issue_corrected_statement` catches the rejection and returns the winner.)
    {
        "name": "idx_statement_correction_unique",
        "keys": [("statement.correction.exceptionId", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"statement.correction.exceptionId": {"$exists": True}},
    },
]

# Stage 9 — the `exceptions` queue. One OPEN occurrence per (paymentId, category) is the
# invariant `record_exception`'s dedupe relies on (doc 24 B3). A unique PARTIAL index on
# `(paymentId, category, status)` filtered to `status == "OPEN"` enforces it at the server:
# a concurrent writer that slips past the find_one pre-check (two reconciliation workers, or
# a duplicate-content race) hits E11000 and the catch in `record_exception` re-reads the
# winner. RESOLVED/DISMISSED rows are excluded from the partial filter, so a payment can
# accumulate resolved history (occurrence-per-doc, B2) without colliding on the unique key.
# Same partial-not-sparse lesson as `idx_idempotency_key_unique`: a `sparse` index on a
# present-nullable field would index the nulls and collide; the partialFilterExpression on
# the literal "OPEN" is the correct shape.
EXCEPTIONS_INDEXES = [
    {
        "name": "idx_exception_open_unique",
        "keys": [("paymentId", ASCENDING), ("category", ASCENDING), ("status", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"status": {"$eq": "OPEN"}},
    },
    # The read path. `_join_exceptions` resolves a whole page of Activity-list /
    # Operations-queue rows with one `{"paymentId": {"$in": [...]}}` query. The unique index
    # above cannot serve it: it is partial on `status == "OPEN"`, so a query that does not
    # constrain `status` is not eligible and the lookup collection-scans. `exceptions` only
    # grows — occurrence-per-doc (B2) never deletes, and the collection is shared — so this
    # is the 2026-08-31 shared-collection lesson applied to the read side.
    # `updatedAt` descending is part of the key because the join picks the
    # most-recently-updated row when none is OPEN.
    {
        "name": "idx_exception_payment_recent",
        "keys": [("paymentId", ASCENDING), ("updatedAt", DESCENDING)],
    },
]


# Cutoff workflow records: demo clock runs, approval requests, screening items, told apart by
# `kind` (`shared.cutoff_workflow`).
#
# TTL: only documents that carry `expireAt` expire (clock runs, synthetic screening items);
# real approval requests never do.
#
# One OPEN record per (kind, payment): the unique partial index is what makes `hold_queues`
# insert-then-catch idempotent. PARTIAL on `status == OPEN`, so closed records never block a
# later re-hold, and clock runs (no `status`) never enter it. One index serves both kinds:
# a second unique partial index on the same key would conflict before MongoDB 7.3.
_APPROVAL_ONLY = {"kind": {"$eq": "APPROVAL_REQUEST"}}
_SCREENING_ONLY = {"kind": {"$eq": "SCREENING_ITEM"}}

CUTOFF_WORKFLOW_INDEXES = [
    {"name": "idx_workflow_expire_at_ttl", "keys": [("expireAt", ASCENDING)],
     "expireAfterSeconds": 0},
    {"name": "idx_workflow_open_unique",
     "keys": [("kind", ASCENDING), ("paymentId", ASCENDING)], "unique": True,
     "partialFilterExpression": {"status": {"$eq": "OPEN"}}},
    {"name": "idx_workflow_approval_assignee_status",
     "keys": [("assignedTo", ASCENDING), ("status", ASCENDING)],
     "partialFilterExpression": _APPROVAL_ONLY},
    # Serves `hold_queues.screening_position`: run-scoped OPEN items by priority then age.
    {"name": "idx_workflow_screening_run_order",
     "keys": [("demo.clockRunId", ASCENDING), ("status", ASCENDING),
              ("priority", DESCENDING), ("queuedAt", ASCENDING)],
     "partialFilterExpression": _SCREENING_ONLY},
]

STAFF_DIRECTORY_INDEXES = [
    {"name": "idx_staff_id_unique", "keys": [("staffId", ASCENDING)], "unique": True},
]

# Cutoff plan C2: the payment_agent's case store. One ACTIVE case per (paymentId, valueDate)
# is the invariant `cutoff_cases.open_or_get` relies on — PARTIAL on `active == true`, so
# closed cases accumulate as history without colliding. Cases are demo artefacts: 7-day TTL.
CUTOFF_CASES_INDEXES = [
    {"name": "idx_cutoff_case_id_unique", "keys": [("caseId", ASCENDING)], "unique": True},
    {"name": "idx_cutoff_case_active_unique",
     "keys": [("paymentId", ASCENDING), ("valueDate", ASCENDING)], "unique": True,
     "partialFilterExpression": {"active": {"$eq": True}}},
    {"name": "idx_cutoff_case_run_status",
     "keys": [("clockRunId", ASCENDING), ("status", ASCENDING), ("updatedAt", DESCENDING)]},
    {"name": "idx_cutoff_case_ttl", "keys": [("openedAt", ASCENDING)],
     "expireAfterSeconds": 7 * 86400},
]

# Lifecycle events and checks, one document per entry, discriminated by `kind` (see
# `contexts/payment_order_initiation/domain/lifecycle_history.py`). `_id` is
# "{paymentId}:{kind}:{seq}", which already makes `(paymentId, kind, seq)` unique; the index
# serves "every event/check of one payment in order" and the dashboard's `$lookup` on paymentId.
PAYMENT_EVENTS_COLLECTION = "paymentEvents"
PAYMENT_EVENTS_INDEXES = [
    {"name": "idx_payment_events_seq",
     "keys": [("paymentId", ASCENDING), ("kind", ASCENDING), ("seq", ASCENDING)],
     "unique": True},
    # The gpi tracker: one UETR's hop reports in order (`/workflow/tracking/{uetr}`).
    {"name": "idx_payment_events_gpi_uetr",
     "keys": [("uetr", ASCENDING), ("seq", ASCENDING)],
     "partialFilterExpression": {"kind": gpi.KIND}},
]

_HISTORY_COMMON = {
    "paymentId": {"bsonType": "string"},
    "kind": {"enum": ["EVENT", "CHECK", gpi.KIND]},
    "seq": {"bsonType": "int", "minimum": 1},
    "at": {"bsonType": "date"},
}
PAYMENT_EVENTS_VALIDATOR = {"$jsonSchema": {
    "bsonType": "object",
    "required": ["paymentId", "kind", "seq", "at"],
    "properties": _HISTORY_COMMON,
    "oneOf": [
        {"properties": {"kind": {"enum": ["EVENT"]},
                        "rejection": {"bsonType": "object",
                                      "required": ["type", "reasonText"],
                                      "properties": {"type": {"enum": ["REJECT"]}}},
                        # `paymentId` (the return payment) is optional: an ACH return has none.
                        "return": {"bsonType": "object",
                                   "required": ["type", "reasonCode"],
                                   "properties": {"type": {"enum": ["RETURN"]}}}},
         "required": ["state", "actor", "actorType", "reason"]},
        {"properties": {"kind": {"enum": ["CHECK"]},
                        "result": {"enum": ["PASS", "FAIL", "SKIP", "PENDING", "WARN"]},
                        "mode": {"enum": ["SYNC", "ASYNC"]}},
         "required": ["stage", "name", "result", "mode", "actor"]},
        # Simulated SWIFT gpi hop reports (`contexts/payment_rail/domain/gpi.py`).
        {"properties": {"kind": {"enum": [gpi.KIND]},
                        "uetr": {"bsonType": "string"},
                        "direction": {"enum": list(gpi.DIRECTIONS)},
                        "hop": {"bsonType": "object",
                                "required": ["seq", "role", "bic"],
                                "properties": {"role": {"enum": list(gpi.HOP_ROLES)}}},
                        "gpiStatus": {"enum": list(gpi.GPI_STATUSES)},
                        # null on ACCC: a credit carries no reason.
                        "reasonCode": {"bsonType": ["string", "null"]},
                        "outcome": {"enum": [None, *gpi.OUTCOMES]},
                        "reportable": {"bsonType": "bool"},
                        "simulated": {"bsonType": "bool"}},
         "required": ["uetr", "direction", "hop", "gpiStatus", "reasonCode", "outcome",
                      "reportable", "simulated"]},
    ],
}}


def _ensure_payment_events(connection: MongoDBConnection, db_name: str) -> list[str]:
    """Create `paymentEvents` with its validator (or refresh the validator), then its index."""
    db = connection.get_database(db_name)
    if PAYMENT_EVENTS_COLLECTION in db.list_collection_names():
        db.command("collMod", PAYMENT_EVENTS_COLLECTION,
                   validator=PAYMENT_EVENTS_VALIDATOR, validationAction="error")
    else:
        db.create_collection(PAYMENT_EVENTS_COLLECTION,
                             validator=PAYMENT_EVENTS_VALIDATOR, validationAction="error")
    return _ensure(connection, db_name, PAYMENT_EVENTS_COLLECTION, PAYMENT_EVENTS_INDEXES)


def _drop_if_definition_changed(coll, spec: dict) -> None:
    """Drop an existing index whose partial filter or key list differs from the spec's.

    `create_index` raises IndexOptionsConflict (a changed filter) or IndexKeySpecsConflict (a
    changed key list) when a same-named index differs, so either change needs a drop first.
    Uniqueness is unenforced between the drop and the recreate, which is acceptable only for keys
    that cannot collide meanwhile.
    """
    existing = {i["name"]: i for i in coll.list_indexes()}.get(spec["name"])
    if existing is None:
        return
    key_changed = "key" in existing and list(existing["key"].items()) != list(spec["keys"])
    if existing.get("partialFilterExpression") == spec.get("partialFilterExpression") and not key_changed:
        return
    logger.warning("Recreating index %s: key or partial filter changed", spec["name"])
    coll.drop_index(spec["name"])


def _ensure(connection: MongoDBConnection, db_name: str, collection: str, specs: list[dict]) -> list[str]:
    coll = connection.get_collection(db_name, collection)
    ensured = []
    for spec in specs:
        opts = {k: v for k, v in spec.items()
                if k not in ("name", "keys", "recreate_if_changed")}
        if spec.get("recreate_if_changed"):
            _drop_if_definition_changed(coll, spec)
        coll.create_index(spec["keys"], name=spec["name"], **opts)
        ensured.append(spec["name"])
    return ensured


def ensure_transactions_indexes(connection: MongoDBConnection, db_name: str) -> dict[str, list[str]]:
    """Ensure indexes for the transactions service's collections. Returns a collection→names map."""
    return {
        "payments": _ensure(connection, db_name, "payments", PAYMENTS_INDEXES),
        PAYMENT_EVENTS_COLLECTION: _ensure_payment_events(connection, db_name),
        "transactions": _ensure(connection, db_name, "transactions", TRANSACTIONS_INDEXES),
        "routingSnapshots": _ensure(
            connection, db_name, "routingSnapshots", ROUTING_SNAPSHOTS_INDEXES
        ),
        "paymentExecutions": _ensure(
            connection, db_name, "paymentExecutions", PAYMENT_EXECUTIONS_INDEXES
        ),
        "settlementPositions": _ensure(
            connection, db_name, "settlementPositions", SETTLEMENT_POSITIONS_INDEXES
        ),
        "achFiles": _ensure(connection, db_name, "achFiles", ACH_FILES_INDEXES),
        "achAuthorizations": _ensure(
            connection, db_name, "achAuthorizations", ACH_AUTHORIZATIONS_INDEXES),
        "achReceiverProfiles": _ensure(
            connection, db_name, "achReceiverProfiles", ACH_RECEIVER_PROFILES_INDEXES),
        "canonicalJsonStorage": _ensure(
            connection, db_name, "canonicalJsonStorage", PAYMENT_MESSAGES_INDEXES
        ),
        "exceptions": _ensure(connection, db_name, "exceptions", EXCEPTIONS_INDEXES),
        "cutoffWorkflow": _ensure(
            connection, db_name, "cutoffWorkflow", CUTOFF_WORKFLOW_INDEXES
        ),
        "staffDirectory": _ensure(connection, db_name, "staffDirectory", STAFF_DIRECTORY_INDEXES),
        "cutoffCases": _ensure(connection, db_name, "cutoffCases", CUTOFF_CASES_INDEXES),
    }


def main() -> None:
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s - %(levelname)s - %(message)s")

    uri = os.getenv("MONGODB_URI")
    if not uri:
        raise SystemExit("MONGODB_URI is not set. Create backend/transactions/.env (see README).")
    db_name = os.getenv("LEAFYBANK_DB_NAME", "leafy_bank_bian")

    connection = MongoDBConnection(uri)
    results = ensure_transactions_indexes(connection, db_name)
    for coll, names in results.items():
        logger.info("%s indexes ensured on %s: %s", coll, db_name, names)


if __name__ == "__main__":
    main()
