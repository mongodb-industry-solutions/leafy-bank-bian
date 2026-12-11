"""Builds the canonical `payments` document. Pure — no I/O, no clock.

BIAN PaymentOrderInitiation (SD 42933). The envelope shape is
`doinas-research/propose_payments.json`; field-level gaps against pain.001 are catalogued
in `07-schema-coverage-gaps.md`.

Pure by design: `persist.py` does the insert, this decides the shape. That split is what
lets the document shape be tested without a database, which matters because the envelope
migration (deferred, plan §9) will rewrite most of this.

Stage 1 writes the document at its full spec shape — every `required` key present, the
blocks later stages own present-but-null. A document born malformed is inherited malformed
by all nine stages, so the all-null block is not padding; it is the slot a later stage
fills without an `$exists`-branching read.

Known, deliberate deviations from the spec's `$jsonSchema` (doc 13 §2 B4):
  * `instructedAmount` / `amount` are Python floats, not `Decimal128`.
  * timestamps are `datetime` objects, not ISO-8601 strings.
Both are genuine conformance gaps and both are repo-wide type migrations reaching the
frontend. They are tracked separately; do NOT fix them here. The collection validator
stays unapplied until they are (and until `fraud` becomes nullable — Doina Q9).
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from contexts.payment_order_initiation.domain import initiation_envelope, lifecycle
from contexts.payment_order_initiation.domain.bank_identity import (
    OUR_BANK_COUNTRY,
    OUR_BANK_NAME,
    OUR_BIC,
)
from shared import settlement_method as settlement_method_codes
from shared.refs import derive_ref

# The bank's own agent identity lives in `bank_identity.py` — one definition, because
# stage 3 needs OUR_BANK_COUNTRY for the domestic/cross-border comparison and OUR_ABA for
# the debtor's clearing member id (doc 17 B6). Re-exported here: this module's callers and
# tests already import these names from it.
__all__ = ["OUR_BIC", "OUR_BANK_NAME", "OUR_BANK_COUNTRY"]

SCHEMA_VERSION = 1

# v6: payments.debtor.accountType / creditor.accountType share the same enum (title-case).
_ACCOUNT_TYPE_DISPLAY = {
    "CURRENT": "Current",
    "SAVINGS": "Savings",
    "CHECKING": "Checking",
    "FIXED_DEPOSIT": "FixedDeposit",
}


def display_account_type(account_type: Optional[str]) -> Optional[str]:
    if not account_type:
        return None
    return _ACCOUNT_TYPE_DISPLAY.get(account_type)


def _address_text(customer: dict) -> Optional[str]:
    """The spec types `address` as a string; the customer record holds a list of address
    objects. Take the first and flatten it — a party snapshot is a point-in-time label,
    not a queryable address record."""
    addresses = (customer.get("contact", {}) or {}).get("addresses", []) or []
    if not addresses:
        return None
    first = addresses[0]
    if isinstance(first, str):
        return first
    parts = [
        first.get(k)
        for k in ("line1", "line2", "city", "state", "postalCode", "country")
        if first.get(k)
    ]
    return ", ".join(parts) or None


def party_snapshot(customer: dict, account: dict) -> dict:
    """Debtor / creditor agent block for a party the bank holds, denormalised onto the
    payment at initiation time. Immutable afterwards (R6, FATF R.16): later changes to the
    customer record must not rewrite what the instruction said when it was given."""
    identification = customer.get("identification", {}) or {}
    return {
        "accountId": account["accountId"],
        "accountNo": account.get("accountNumber"),
        "iban": account.get("iban"),
        "name": identification.get("legalName"),
        "bic": OUR_BIC,
        "bankName": OUR_BANK_NAME,
        "bankCountry": OUR_BANK_COUNTRY,
        "address": _address_text(customer),
        "accountType": display_account_type(account.get("type")),
        # D10 — a domestic wire is unsendable without these. Null at initiation; stage 3
        # enrichment resolves them from the creditor's bank.
        "clearingSystemMemberId": None,
        "clearingSystemCode": None,
    }


def external_party_snapshot(party: dict) -> dict:
    """Creditor snapshot for a beneficiary the bank does NOT hold. Built straight from the
    request — there is no account to resolve. The spec makes `accountId` nullable and
    requires only `accountNo` + `name` on a creditor precisely for this case; the request
    contract enforces both (`PaymentOrderInitiateRequest`)."""
    return {
        "accountId": None,
        "accountNo": party.get("accountNo"),
        "iban": party.get("iban"),
        "name": party.get("name"),
        "bic": party.get("bic"),
        "bankName": party.get("bankName"),
        "bankCountry": party.get("bankCountry"),
        "address": party.get("address"),
        "accountType": party.get("accountType"),
        "clearingSystemMemberId": party.get("clearingSystemMemberId"),
        "clearingSystemCode": party.get("clearingSystemCode"),
    }


def creditor_snapshot(ctx) -> dict:
    if ctx.is_external_creditor:
        return external_party_snapshot(ctx.creditor_party or {})
    return party_snapshot(ctx.creditor_customer, ctx.creditor_account)


def _iso_date(value: Optional[date]) -> Optional[str]:
    """`requestedExecutionDate` is an ISO-8601 date string (YYYY-MM-DD) in the spec, not a
    datetime — it is a calendar intent, not an instant."""
    return value.isoformat() if value else None


def inbound_party_snapshots(ctx) -> tuple[dict, dict]:
    """`(debtor, creditor)` for a payment parsed from a received pacs.008.

    The mirror of the outbound pair, and the asymmetry is the point:

    * the **debtor** is external — an originator at another bank — so its snapshot comes
      straight off the message, exactly as an outbound external *creditor*'s does;
    * the **creditor** is *claimed*, not resolved. Her L387: at stage 1 it is "an account
      number and name asserted by the sending bank". So `accountId` stays **None** here even
      though the account probably exists — filling it in would assert a confirmation that
      stage 2 has not made yet (FR-2.IN3). `resolve.run` sets it once the match succeeds.

    That null `accountId` is load-bearing, not an omission: it is what makes the claimed /
    confirmed distinction visible in the stored document rather than only in prose.
    """
    parsed = ctx.inbound_parsed or {}
    debtor = dict(parsed.get("debtor") or {})
    claimed = dict(ctx.claimed_creditor or {})
    creditor = {
        "accountId": None,  # ⚠️ claimed, not confirmed — stage 2 fills this
        "accountNo": claimed.get("accountNo"),
        "iban": claimed.get("iban"),
        "name": claimed.get("name"),
        "bic": claimed.get("bic") or OUR_BIC,
        "bankName": claimed.get("bankName") or OUR_BANK_NAME,
        "bankCountry": claimed.get("bankCountry") or OUR_BANK_COUNTRY,
        "address": claimed.get("address"),
        "accountType": None,
        "clearingSystemMemberId": claimed.get("clearingSystemMemberId"),
        "clearingSystemCode": claimed.get("clearingSystemCode"),
    }
    debtor.setdefault("bankCountry", None)
    return debtor, creditor


def build_inbound(ctx) -> dict:
    """The canonical `payments` document for a received pacs.008 (FR-1.IN2).

    Delegates to `build` so the canonical shape has exactly ONE definition. Inbound differs
    in three ways and no more, which is the whole argument of her L1036 (*"only the direction
    ... driven entirely by the `direction` field"*):

      1. `direction: INBOUND` — already carried on the context, so `build` writes it;
      2. the party snapshots are built from the message, not from account lookups;
      3. no `customerId` at the top level, because the originator is not our customer. The
         beneficiary's customer id is attached by stage 2, once the account is confirmed.

    Everything else — every required key, every present-but-null block a later stage fills —
    is identical, so an inbound payment is readable by every existing consumer.
    """
    debtor, creditor = inbound_party_snapshots(ctx)
    doc = build(ctx, debtor=debtor, creditor=creditor)
    # The originator is external; there is no Leafy Bank customer on the debtor side. Stage
    # 2 sets this to the BENEFICIARY's customer id once the claimed account is confirmed —
    # the one customer this payment actually has.
    doc["customerId"] = None
    doc["initiation"]["initiatedBy"] = "FINANCIAL-GATEWAY"
    doc["initiation"]["channel"] = "GATEWAY"
    # The sender's own references, preserved. Ours are minted locally (see `receive.run`);
    # these are what the counterparty will quote in any enquiry, so they must survive.
    doc["senderReferences"] = {
        "msgId": (ctx.inbound_parsed or {}).get("senderMsgId"),
        "endToEndId": (ctx.inbound_parsed or {}).get("senderEndToEndId"),
        "txId": (ctx.inbound_parsed or {}).get("senderTxId"),
        "instructionId": (ctx.inbound_parsed or {}).get("senderInstructionId"),
    }
    # The UETR travels with the payment across every hop — keep the sender's rather than
    # the one `build` minted from our ObjectId. This is the ISO tracking identifier and
    # re-minting it would break the end-to-end trace the whole story hangs on.
    if (ctx.inbound_parsed or {}).get("uetr"):
        doc["uetr"] = ctx.inbound_parsed["uetr"]
    doc["remittance"]["purposeCode"] = (ctx.inbound_parsed or {}).get("purposeCode")
    return doc


def build_inbound_ach(ctx, *, debtor: dict, creditor: dict, ach_details: dict,
                      customer_id: Optional[str] = None) -> dict:
    """The canonical `payments` document for one entry of a received NACHA file.

    The sibling of `build_inbound`, which reads a pacs.008 snapshot off the context and so cannot
    serve ACH. Same rule: `build` owns the canonical shape, and this changes only what an inbound
    entry differs in. The caller (`ach_inbound_mapping`) builds the two party snapshots and the
    `achDetails` block; the document is born at DRAFT like every payment and `lifecycle.advance`
    moves it to RECEIVED.

    * `customerId` is the receiver's customer (None until the account is resolved), not the
      originator, who is not a customer;
    * `channel` is BATCH, a legal value of the spec enum: the entry arrived in a file.
    """
    doc = build(ctx, debtor=debtor, creditor=creditor)
    doc["customerId"] = customer_id
    doc["achDetails"] = ach_details
    doc["initiation"]["initiatedBy"] = "ACH-OPERATOR"
    doc["initiation"]["channel"] = "BATCH"
    return doc


def build(ctx, *, debtor: Optional[dict] = None, creditor: Optional[dict] = None) -> dict:
    """Assemble the payment order document from a captured, validated context.

    `debtor` / `creditor` let the inbound path supply snapshots built from a received
    message instead of from account lookups (`build_inbound`). Defaulted rather than
    required so every existing caller is unchanged.
    """
    now = ctx.now
    oid = ctx.payment_oid

    creditor = creditor if creditor is not None else creditor_snapshot(ctx)
    debtor = (
        debtor if debtor is not None
        else party_snapshot(ctx.debtor_customer, ctx.debtor_account)
    )

    envelopes = initiation_envelope.build_envelopes(
        rail=ctx.payment_rail,
        payment_oid=oid,
        is_own_account=ctx.is_internal,
        debtor_bank_country=debtor.get("bankCountry"),
        creditor_bank_country=creditor.get("bankCountry"),
        wire_details=ctx.wire_details,
        ach_details=ctx.ach_details,
        internal_details=ctx.internal_details,
        requested_execution_date=_iso_date(ctx.requested_execution_date),
    )

    doc = {
        "_id": oid,
        "paymentId": ctx.payment_id,
        # Pure ISO 20022 EndToEndIdentification. Idempotency is `idempotencyKey`'s job —
        # conflating the two (R7) made a caller's retry key part of the payment's public
        # identity.
        "endToEndId": ctx.end_to_end_id,
        # Request-level dedupe metadata (Doina's proposed `idempotency{}` object, distinct
        # from the content-based `duplicate_detection` WARN). `idempotencyKey` is the caller's
        # retry key (header or body); `duplicateOf` is stamped by stage 3 when a content
        # duplicate is detected. Enforcement (the unique sparse index) is still deferred to
        # the end of the stage sequence — see `_state.md` standing precondition.
        "idempotency": {
            "idempotencyKey": ctx.idempotency_key,
            "duplicateOf": None,
        },
        # DR-1.1: customer's own internal tracking reference, distinct from endToEndId.
        # Not in the canonical `payments` spec — see `test_payment_document_spec._KNOWN_EXTRAS`.
        "clientReference": ctx.client_reference,
        # 2026-09-09 (Kiran): the step-up hold. False at build; the saga sets true (plus a
        # reason) when stage 2 holds the payment for a second factor — and the channel then
        # resumes the SAME document. Not in the canonical spec (see `_KNOWN_EXTRAS`).
        "stepUpRequired": False,
        "stepUpReason": None,
        "instructionId": derive_ref("INSTR", oid),
        "txnId": derive_ref("TXN", oid),
        # ISO 20022 UETR: a bare lowercase UUIDv4 (SWIFT gpi format), never prefixed.
        "uetr": str(uuid.uuid4()),
        # GPI plan §1b: cached tracking summary for the UETR. Null until the first GPI event
        # (stage 5); `paymentEvents` stays the source of truth. Not in the canonical spec —
        # see `test_payment_document_spec._KNOWN_EXTRAS`.
        "tracking": None,
        "msgId": derive_ref("MSG", oid),
        "customerId": ctx.debtor_customer_id,
        "initiatedAt": now,
        # DR-1.IN1 — which way the money is flowing. OUTBOUND for a customer-initiated
        # payment (every payment before the incoming flow existed), INBOUND for one parsed
        # from a received pacs.008. Stages 6, 7 and 8 read this and nothing else to decide
        # which way to post: her L1036 is explicit that the inbound difference is "only the
        # direction of the debit/credit legs ... driven entirely by the `direction` field".
        #
        # ⚠️ Not the same axis as `canonicalJsonStorage.direction`, which describes a MESSAGE's
        # travel. An INBOUND payment emits an OUTBOUND pacs.002 (FR-5.IN2) — the two fields
        # disagree on purpose and neither may be derived from the other.
        # Not in the canonical spec — see `test_payment_document_spec._KNOWN_EXTRAS`.
        "direction": ctx.direction,
        # R3: the customer's selection, set once at initiation and never inferred later.
        "type": ctx.payment_type,
        "rail": ctx.payment_rail,
        "status": lifecycle.DRAFT,
        "priority": ctx.priority,
        "instructedAmount": ctx.instructed_amount,
        "instructedCurrency": ctx.instructed_currency,
        "amount": ctx.instructed_amount,
        "currency": ctx.instructed_currency,
        # Spec-declared scalar (`propose_payments.json` ~642, not required). Opened at
        # build so enrichment can `$set` it without an `$exists` branch — same pattern as
        # `fraud`/`enrichment`/`authentication`. Enrichment writes the simulated rate
        # and diverges `amount` when the instructed currency differs (FR-3.14).
        "fxRate": None,
        # FR-3.14 — the full FX provenance object (Doina's proposed `fx{}`: sourceCurrency,
        # targetCurrency, fxRate, rateTimestamp, rateSource, quoteId). A single scalar can't
        # carry which leg it applies to or that the rate is SIMULATED, so enrichment writes
        # this object alongside the scalar (which stays as a denormalised mirror of
        # `fx.fxRate` for existing readers). Null at build; enrichment `$set`s it.
        "fx": None,
        "chargeBearer": ctx.charge_bearer,
        "categoryPurpose": ctx.category_purpose,
        # Stage 7 simulation lever (FR-7.3). Persisted at initiation so it survives any saga
        # interruption — a wire initiated UNMATCHED that hits a step-up hold (stage 2) or
        # MANUAL_FRAUD_REVIEW (stage 4b) and is then resumed must NOT reset to MATCHED, or the
        # controlled-failure demo silently becomes a happy path (defect B4). `_context_from_doc`
        # restores it onto the rebuilt context; `settle.run` reads `ctx.settlement_outcome`.
        # None for non-wire rails (settlement is atomic in stage 5, the lever is inert). Not in
        # the canonical `payments` spec — see `test_payment_document_spec._KNOWN_EXTRAS`.
        "simulatedSettlementOutcome": ctx.settlement_outcome,
        # Reconciliation plan A1: how the correspondent's camt.053 books this wire. Read by
        # the statement generator. Same persistence rule and `_KNOWN_EXTRAS` entry as above.
        "simulatedStatementOutcome": ctx.statement_outcome,
        # Wire rejects D3: where and why this wire is to be refused. Persisted like the levers
        # above so a hold and resume keeps it. None = no simulated rejection.
        "simulatedRejection": ctx.simulated_rejection,
        # Wire returns D7: the return lever, persisted for the same hold-and-resume reason.
        "simulatedReturn": ctx.simulated_return,
        # How a wire's funds reach the beneficiary bank (PDF "SettlementMethod"). Stored on
        # every WIRE so a reader never has to guess the default; None for any other rail.
        "settlementMethod": (
            (ctx.settlement_method or settlement_method_codes.SERIAL)
            if ctx.payment_rail == "WIRE" else None),
        # R8 — captured at the entry screen for EVERY rail. Single source of truth: the
        # rail mappers project it outward (pain.001 ReqdExctnDt, NACHA effectiveEntryDate)
        # rather than each envelope holding its own copy.
        "requestedExecutionDate": _iso_date(ctx.requested_execution_date),
        "fees": [],
        "debtor": debtor,
        "creditor": creditor,
        "remittance": {
            "unstructured": ctx.remittance_unstructured,
            "reference": ctx.remittance_reference,
            "invoiceNo": ctx.remittance_invoice_no,
            # TODO (stage 3 enrichment): resolve against the purpose-code reference table.
            "purposeCode": None,
        },
        "correspondent": {
            "correspondentBic": None,
            "intermediaryBic": None,
            # GPI plan §1b: the first hop out of Leafy Bank (the currency's sender
            # correspondent). Stage 4 stamps it; `correspondentBic` keeps its meaning.
            # Not in the canonical spec yet (follow-up `/bump-data-model`).
            "instructedAgentBic": None,
            # Spec-required array. Empty at initiation; stage 3 enrichment appends
            # (`enrichment_plan._plan_regulatory_reports`) when the wire is cross-border
            # or above the reporting threshold. Shape is temporary pending Doina (Q24).
            "regulatoryReports": [],
            # PENDING, because at initiation no screening has run — and PENDING is a legal
            # value of the spec's own enum (`CLEAR | HIT | PENDING | BLOCKED`). This used to
            # be a hardcoded `CLEAR`, so every payment asserted a screening result from the
            # moment it was created; stage 4b now produces the real outcome (doc 18 B6).
            # The TODO here previously blamed stage 3, which never owned it — her L512 puts
            # screening in stage 4.
            "sanctionsCheck": {
                "status": "PENDING",
                "checkedAt": now,
                "provider": "PENDING-SCREENING",
            },
        },
        # Required objects, not nullable. All-null bodies until a CARD / RTP rail
        # populates them. `rtp.isRFP` is a required non-nullable bool -> false.
        "cardTxn": {
            "cardId": None,
            "maskedPan": None,
            "network": None,
            "txnType": None,
            "merchantId": None,
            "merchantName": None,
            "mcc": None,
            "terminalId": None,
            "authCode": None,
            "isCardPresent": None,
            "isEcommerce": None,
        },
        "rtp": {
            "network": None,
            "rfpId": None,
            "proxyType": None,
            "proxyValue": None,
            "isRFP": False,
        },
        # The stage timeline, and the demo renders it. Only the two timestamps stage 1
        # has actually earned are stamped: `authorisedAt` belongs to stage 4 and
        # `submittedAt` to stage 5. Stamping all four at creation made the timeline a
        # fiction — the spec's own `wire_domestic` sample has them null at VALIDATED.
        "clearing": {
            "receivedAt": now,
            "validatedAt": now,
            "authorisedAt": None,
            "submittedAt": None,
            "settlementDate": None,
            "settledAt": None,
            "batchRef": None,
            "networkRef": None,
            "networkCode": None,
            "statusCode": None,
            "rejectionCode": None,
            "returnCode": None,
            # FR-7.3 (Doina Sep 17/18) — stamped at stage 7 on an UNMATCHED settlement; present
            # here as None so the `clearing` block declares them from the start.
            "discrepancyAmount": None,
            "discrepancyReason": None,
        },
        # Written by stage 4b, after the instruction exists (decision §11).
        "fraud": None,
        # DR-2.IN1 — inbound stage 2's beneficiary resolution: does the account the sending
        # bank named actually exist, is it open, and does the name on record match the one
        # the message claims? Null on an outbound payment, which has no claimed beneficiary
        # to confirm (her L502: outgoing "has no equivalent concept"). Also the slot an
        # operator's Repair writes (FR-9.IN2) — persisted here, not carried on the context,
        # so a resume after a UTA hold restores the correction (defect 2026-09-28
        # `control-not-persisted-across-reentry`).
        "beneficiaryResolution": None,
        # DR-4.IN1 — inbound stage 4's binary accept/reject, rolling up the beneficiary
        # match (stage 2) and the sanctions outcome (stage 3). The inbound-only counterpart
        # of `fraud`; null outbound.
        "acceptanceDecision": None,
        # Stage 2's slots, present-but-empty for the same reason as every other block here:
        # a later stage fills them without an `$exists`-branching read. The per-check trail is
        # not stored here: it lives in `paymentEvents` (`domain/lifecycle_history.py`).
        "authentication": None,
        "entitlement": None,
        # Stage 3's as-captured/diff record (doc 17 B1, Doina Q21). The SIXTH field written
        # that the spec does not declare — argued for in B5 rather than slipped in, because
        # `test_no_field_is_written_that_the_spec_does_not_declare` pins the set.
        "enrichment": None,
        # Stage 3 corridor audit snapshot (doc L404: "computed outcome snapshot,
        # not new instruction data"). The EIGHTH field written that the spec does not
        # declare — argued for the same way as the sixth, and pinned by the same test.
        # An object (not None): stage 3 writes `validation.determinedCategory` via a
        # dotted `$set`, and a dotted set into a null parent is rejected by MongoDB (and
        # by FakeCollection's `setdefault`, which won't replace a present None). Keeping
        # it `{}` also means a later field (FR-3.9 `overallStatus`/`failureReasons[]`) can
        # land without clobbering `determinedCategory` — the whole-object `$set` an
        # earlier version used would have overwritten siblings. The other blocks stay None:
        # each is a whole-object write owned by one stage, so the clobber risk doesn't arise.
        "validation": {},
        # Stage 4b's commitment, folded into `payments` per Doina's Aug 27 target model
        # (L427-429 strikes `paymentOrders` through and asks to "add these fields directly
        # in the payments collection"). Null at initiation; stage 4b writes the whole
        # object at the APPROVED transition. `refs.paymentOrderId` (a spec-declared FK,
        # retained) now points within the same document to `order.paymentOrderId`. The
        # ELEVENTH field written that the spec does not declare — argued for here, not
        # slipped in, and pinned by `test_no_field_is_written_that_the_spec_does_not_declare`.
        "order": None,
        # FR-4.4 — the originator confirmation (BIAN PaymentConfirmation, SD 47766).
        # Null at initiation; stage 4b writes the whole object at the APPROVED transition,
        # in the same write as `order`. The TWELFTH non-spec field; argued for in
        # `documents.confirmation`'s docstring the same way `order`'s is.
        "confirmation": None,
        "initiation": {
            "initiatedAt": now,
            "initiatedBy": ctx.debtor_customer_id,
            "channel": ctx.channel,
            "ipAddress": None,
            "deviceId": None,
        },
        # D3 — forward pointers into the documents later stages produce. Written all-null
        # here so a consumer can project `refs.journalEntryId` without an $exists branch.
        "refs": {
            "paymentOrderId": None,
            "routingSnapshotId": None,
            "paymentExecutionIds": [],
            "transactionId": None,
            "ledgerEventId": None,
            "journalEntryId": None,
            "canonicalJsonId": None,
            # Stage 8 (doc 22 B4) — settlementPositionId (Q50, finally written by the post-batch
            # pass) and reconciliationItemId (Q57). Additive nullable, like the seven above.
            "settlementPositionId": None,
            "reconciliationItemId": None,
        },
        # Not in the spec, and legal (it declares no `additionalProperties: false`).
        # Written today, left alone deliberately — removing them is unrelated to stage 1.
        "isInternal": ctx.is_internal,
        "createdBy": "SERVICE-PAYMENTS",
        "createdAt": now,
        "updatedAt": now,
        "version": 1,
        "sourceSystem": "leafy-bank-payments-service",
        "schemaVersion": SCHEMA_VERSION,
        # The instruction is created at DRAFT and advanced from there (§11). Only
        # `lifecycle.advance` may change this block afterwards.
        "lifecycle": lifecycle.initial_block(now=now),
    }
    doc.update(envelopes)
    # Only a demo-clock payment carries `demo`, so an untagged document is byte-for-byte
    # what it was. `_context_from_doc` restores the tag on resume.
    if ctx.clock_run_id:
        doc["demo"] = {"clockRunId": ctx.clock_run_id}
    return doc
