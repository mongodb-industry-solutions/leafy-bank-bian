"""Idempotent ledger index creator.

Run: ``python -m data.ensure_indexes`` (or ``make ensure-indexes``).

The chart of accounts is already populated in ``leafy_bank_bian.glAccounts``; this script
does **not** seed data. ``create_index`` is idempotent — re-running is a no-op when the
index already matches.
"""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv
from pymongo import ASCENDING, DESCENDING

from database.connection import MongoDBConnection

logger = logging.getLogger(__name__)

# Kept byte-for-byte aligned with the v4_30 spec.
# (verify: `python3 bian-data-model/bian.py indexes <coll>`)
GL_ACCOUNTS_INDEXES = [
    {"name": "idx_account_code_unique", "keys": [("accountCode", ASCENDING)], "unique": True},
    {"name": "idx_account_type", "keys": [("accountType", ASCENDING)]},
    {"name": "idx_subledger_type", "keys": [("subLedgerType", ASCENDING)], "sparse": True},
    {"name": "idx_parent_account", "keys": [("parentAccountCode", ASCENDING)], "sparse": True},
]

LEDGER_EVENTS_INDEXES = [
    {"name": "idx_event_id_unique", "keys": [("eventId", ASCENDING)], "unique": True},
    {"name": "idx_idempotency_key_unique", "keys": [("idempotencyKey", ASCENDING)], "unique": True},
    {"name": "idx_group_id", "keys": [("groupId", ASCENDING)]},
    {"name": "idx_posting_status_occurred", "keys": [("postingStatus", ASCENDING), ("occurredAt", ASCENDING)]},
    # Serves the ledger-events feed's occurredAt sort when no postingStatus filter is
    # present (idx_posting_status_occurred can only serve the sort with a status equality).
    {"name": "idx_occurred_at", "keys": [("occurredAt", ASCENDING)]},
    # periodCode lives at meta.periodCode on ledgerEvents; used by the dashboard
    # journal-status donut and the period-scoped feed match.
    {"name": "idx_meta_period_code", "keys": [("meta.periodCode", ASCENDING)]},
]

SUBLEDGER_ENTRIES_INDEXES = [
    {"name": "idx_subledger_id_unique", "keys": [("subLedgerId", ASCENDING)], "unique": True},
    {"name": "idx_idempotency_key_unique", "keys": [("idempotencyKey", ASCENDING)], "unique": True},
    # Partial index: only covers journaled rows (journalEntryId != ""); excludes the ""
    # sentinel so the index stays compact. sparse=True would not exclude "" strings.
    {"name": "idx_journal_entry_id", "keys": [("journalEntryId", ASCENDING)],
     "partialFilterExpression": {"journalEntryId": {"$gt": ""}}},
    # Covers run_batch's {status, journalEntryId} match + {periodCode, controlAccountCode} grouping.
    {"name": "idx_batch_sweep", "keys": [
        ("status", ASCENDING), ("journalEntryId", ASCENDING),
        ("periodCode", ASCENDING), ("controlAccountCode", ASCENDING),
    ]},
    {"name": "idx_control_account_status", "keys": [("controlAccountCode", ASCENDING), ("status", ASCENDING)]},
    # Reconciliation period-scoped query: controlAccountCode + status=POSTED + periodCode.
    # Superset of idx_control_account_status; also serves the all-time path via prefix scan.
    {"name": "idx_control_account_status_period", "keys": [("controlAccountCode", ASCENDING), ("status", ASCENDING), ("periodCode", ASCENDING)]},
    # trace_payment Stage 3: subLedgerEntries WHERE sourceReference.sourceId == eventId.
    {"name": "idx_source_id", "keys": [("sourceReference.sourceId", ASCENDING)]},
    # Serves the subledger feed's postingDate sort.
    {"name": "idx_posting_date", "keys": [("postingDate", ASCENDING)]},
]

JOURNAL_ENTRIES_INDEXES = [
    {"name": "idx_journal_id_unique", "keys": [("journalId", ASCENDING)], "unique": True},
    {"name": "idx_idempotency_key_unique", "keys": [("idempotencyKey", ASCENDING)], "unique": True},
    {"name": "idx_period_code", "keys": [("periodCode", ASCENDING)]},
    # Multikey index for reconciliation: Σ entries[].amount WHERE entries.accountCode = X.
    # Period-scoped queries hit idx_period_code first (document level), then this index on
    # the unwound entries — keeps the reconciliation aggregation bounded to monthly volume.
    {"name": "idx_entries_account_code", "keys": [("entries.accountCode", ASCENDING)]},
    # Serves the journals feed's postingDate sort.
    {"name": "idx_posting_date", "keys": [("postingDate", ASCENDING)]},
    # Serves get_pipeline_health's lastBatchAt lookup: find_one sort createdAt DESC.
    {"name": "idx_created_at", "keys": [("createdAt", ASCENDING)]},
]

STREAM_TOKENS_INDEXES = [
    {"name": "idx_worker_id_unique", "keys": [("workerId", ASCENDING)], "unique": True},
]

# Stage 9 — `exceptions` is written from BOTH services (transactions + ledger site 4). The
# ledger writes RECONCILIATION_DISCREPANCY from `_stamp_discrepant` every batch pass, so the
# one-OPEN-occurrence-per-(paymentId, category) invariant must be enforced at the server, not
# just in the writer's find_one pre-check (defects.md: check-then-insert cannot serialise
# concurrent writers). This unique partial index mirrors the transactions service's
# `idx_exception_open_unique`; `create_index` is idempotent, so both services declaring it is
# harmless and keeps each service self-sufficient. Partial on `status == "OPEN"` so resolved
# history (occurrence-per-doc, B2) accumulates without colliding.
EXCEPTIONS_INDEXES = [
    {
        "name": "idx_exception_open_unique",
        "keys": [("paymentId", ASCENDING), ("category", ASCENDING), ("status", ASCENDING)],
        "unique": True,
        "partialFilterExpression": {"status": {"$eq": "OPEN"}},
    },
    # The read path — declared here too so each service stays self-sufficient (`create_index`
    # is idempotent). The transactions service's `_join_exception` does one
    # `{"paymentId": …}` lookup per list row; the unique index above is partial on
    # `status == "OPEN"` and cannot serve an unconstrained-status query, so without this
    # every lookup collection-scans a collection that only grows.
    {
        "name": "idx_exception_payment_recent",
        "keys": [("paymentId", ASCENDING), ("updatedAt", DESCENDING)],
    },
]

_LEG_SCHEMA = {
    "bsonType": "object",
    "required": ["glAccountCode", "controlAccountCode", "amount", "currency", "entityReference"],
    "properties": {
        "glAccountCode": {"bsonType": "string"},
        "controlAccountCode": {"bsonType": "string"},
        "amount": {"bsonType": ["long", "int"]},
        "currency": {"bsonType": "string"},
        "entityReference": {
            "bsonType": "object",
            "required": ["entityType", "entityId"],
            "properties": {
                "entityType": {"bsonType": "string"},
                "entityId": {"bsonType": "string"},
            },
        },
    },
}

_SOURCE_REF_SCHEMA = {
    "bsonType": "object",
    "required": ["sourceCollection", "sourceId", "sourceSystem"],
    "properties": {
        "sourceCollection": {"bsonType": "string"},
        "sourceId": {"bsonType": "string"},
        "sourceSystem": {"bsonType": "string"},
    },
}

# Enforces required business fields on ledgerEvents and rejects writes with
# invalid postingStatus values. postingResult is intentionally unrestricted
# (written in two stages: subledger IDs at Step 2, journalEntryId at Step 3).
_LEDGER_EVENTS_VALIDATOR = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": [
            "eventId", "idempotencyKey", "groupId",
            "occurredAt", "valueDate",
            "eventType", "debitLeg", "creditLeg",
            "postingStatus", "sourceReference", "mappingVersion",
        ],
        "properties": {
            "eventId": {"bsonType": "string"},
            "idempotencyKey": {"bsonType": "string"},
            "groupId": {"bsonType": "string"},
            "occurredAt": {"bsonType": "date"},
            "valueDate": {"bsonType": "date"},
            "eventType": {"bsonType": "string"},
            "postingStatus": {"bsonType": "string", "enum": ["PENDING", "POSTED", "FAILED"]},
            "mappingVersion": {"bsonType": "string"},
            "debitLeg": _LEG_SCHEMA,
            "creditLeg": _LEG_SCHEMA,
            "sourceReference": _SOURCE_REF_SCHEMA,
        },
    }
}

# Enforces required business fields on subLedgerEntries and locks side/status
# to their allowed enum values. journalEntryId is required (the "" sentinel
# fulfills this until gl_batch stamps the real ID).
_SUBLEDGER_ENTRIES_VALIDATOR = {
    "$jsonSchema": {
        "bsonType": "object",
        "required": [
            "subLedgerId", "idempotencyKey",
            "controlAccountCode", "side", "amount", "currency",
            "periodCode", "status", "sourceReference",
            "entityReference", "journalEntryId",
        ],
        "properties": {
            "subLedgerId": {"bsonType": "string"},
            "idempotencyKey": {"bsonType": "string"},
            "controlAccountCode": {"bsonType": "string"},
            "side": {"bsonType": "string", "enum": ["DEBIT", "CREDIT"]},
            "amount": {"bsonType": ["long", "int"]},
            "currency": {"bsonType": "string"},
            "periodCode": {"bsonType": "string"},
            "status": {"bsonType": "string", "enum": ["POSTED", "FAILED"]},
            "journalEntryId": {"bsonType": "string"},
            "entityReference": {
                "bsonType": "object",
                "required": ["entityType", "entityId"],
                "properties": {
                    "entityType": {"bsonType": "string"},
                    "entityId": {"bsonType": "string"},
                },
            },
            "sourceReference": _SOURCE_REF_SCHEMA,
        },
    }
}

# Pacioli balance invariant: debitLeg.amount == creditLeg.amount per document.
# Enforced at the DB level so any write that bypasses the service layer is rejected.
# ledgerEvents carries a single debit/credit leg pair (not an array like journalEntries.entries).
_LEDGER_EVENTS_BALANCE_VALIDATOR = {
    "$expr": {"$eq": ["$debitLeg.amount", "$creditLeg.amount"]}
}

# Pacioli balance invariant: Σ DEBIT amount == Σ CREDIT amount per document.
# Enforced at the DB level so any write that bypasses the service layer is rejected.
# $map extracts the `amount` field from each filtered leg before $sum aggregates.
_JOURNAL_BALANCE_VALIDATOR = {
    "$expr": {
        "$eq": [
            {
                "$sum": {
                    "$map": {
                        "input": {
                            "$filter": {
                                "input": "$entries",
                                "as": "e",
                                "cond": {"$eq": ["$$e.side", "DEBIT"]},
                            }
                        },
                        "as": "e",
                        "in": "$$e.amount",
                    }
                }
            },
            {
                "$sum": {
                    "$map": {
                        "input": {
                            "$filter": {
                                "input": "$entries",
                                "as": "e",
                                "cond": {"$eq": ["$$e.side", "CREDIT"]},
                            }
                        },
                        "as": "e",
                        "in": "$$e.amount",
                    }
                }
            },
        ]
    }
}


# Reconciliation plan A2 — the statement matcher's read path (`purpose` + any UNMATCHED
# line). Declared here because the ledger issues the query; the transactions service owns
# the collection's write-side indexes. Partial on `purpose` is safe: the query constrains it.
PAYMENT_MESSAGES_INDEXES = [
    {
        "name": "idx_statement_unmatched_lines",
        "keys": [("purpose", ASCENDING), ("entries.recon.status", ASCENDING)],
        "partialFilterExpression": {"purpose": "ACCOUNT_STATEMENT"},
    },
]


# Plan A3 — the reconciliation sweep upserts one open item per payment
# (`{paymentId, overallResult: {$ne: RECONCILED}}`) and the trace reads the latest item
# by payment. Not unique: a `$ne` filter cannot be a unique key (lesson A6 — index the
# read path, not just the write invariant).
RECONCILIATION_ITEMS_INDEXES = [
    {
        "name": "idx_recon_item_payment_recent",
        "keys": [("paymentId", ASCENDING), ("checkedAt", DESCENDING)],
    },
    # ACH-DR-5: file and window items are read by (level, subjectKey). Not unique.
    {
        "name": "idx_recon_item_level_subject",
        "keys": [("level", ASCENDING), ("subjectKey", ASCENDING)],
    },
]


def _ensure(connection: MongoDBConnection, db_name: str, collection: str, specs: list[dict]) -> list[str]:
    coll = connection.get_collection(db_name, collection)
    ensured = []
    for spec in specs:
        opts = {k: v for k, v in spec.items() if k not in ("name", "keys")}
        coll.create_index(spec["keys"], name=spec["name"], **opts)
        ensured.append(spec["name"])
    return ensured


def ensure_gl_accounts_indexes(connection: MongoDBConnection, db_name: str) -> list[str]:
    return _ensure(connection, db_name, "glAccounts", GL_ACCOUNTS_INDEXES)


def ensure_validators(connection: MongoDBConnection, db_name: str) -> list[str]:
    """Apply collection-level validators. Idempotent — re-running replaces the validator in place."""
    db = connection.client[db_name]
    specs = [
        ("ledgerEvents", {"$and": [_LEDGER_EVENTS_VALIDATOR, _LEDGER_EVENTS_BALANCE_VALIDATOR]}),
        ("subLedgerEntries", _SUBLEDGER_ENTRIES_VALIDATOR),
        ("journalEntries", _JOURNAL_BALANCE_VALIDATOR),
    ]
    applied = []
    for coll_name, validator in specs:
        db.command("collMod", coll_name, validator=validator, validationAction="error")
        applied.append(coll_name)
    return applied


def ensure_ledger_indexes(connection: MongoDBConnection, db_name: str) -> dict[str, list[str]]:
    """Ensure indexes and validators for all ledger collections. Returns a collection→names map."""
    return {
        "glAccounts": _ensure(connection, db_name, "glAccounts", GL_ACCOUNTS_INDEXES),
        "ledgerEvents": _ensure(connection, db_name, "ledgerEvents", LEDGER_EVENTS_INDEXES),
        "subLedgerEntries": _ensure(connection, db_name, "subLedgerEntries", SUBLEDGER_ENTRIES_INDEXES),
        "journalEntries": _ensure(connection, db_name, "journalEntries", JOURNAL_ENTRIES_INDEXES),
        "changeStreamTokens": _ensure(connection, db_name, "changeStreamTokens", STREAM_TOKENS_INDEXES),
        "exceptions": _ensure(connection, db_name, "exceptions", EXCEPTIONS_INDEXES),
        "canonicalJsonStorage": _ensure(connection, db_name, "canonicalJsonStorage", PAYMENT_MESSAGES_INDEXES),
        "reconciliationItems": _ensure(connection, db_name, "reconciliationItems", RECONCILIATION_ITEMS_INDEXES),
        "validators": ensure_validators(connection, db_name),
    }


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s - %(levelname)s - %(message)s")

    uri = os.getenv("MONGODB_URI")
    if not uri:
        raise SystemExit("MONGODB_URI is not set. Create backend/.env (see README).")
    db_name = os.getenv("LEAFYBANK_DB_NAME", "leafy_bank_bian")

    connection = MongoDBConnection(uri)
    results = ensure_ledger_indexes(connection, db_name)
    for coll, names in results.items():
        logger.info("%s indexes ensured on %s: %s", coll, db_name, names)


if __name__ == "__main__":
    main()