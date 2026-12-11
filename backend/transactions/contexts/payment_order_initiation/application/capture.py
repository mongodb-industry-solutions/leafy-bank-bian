"""Stage 1 — capture the payment instruction (BIAN PaymentOrderInitiation, SD 42933).

Doina stage 1: *"The canonical payments instruction is created immediately."* This stage
resolves the instruction, **persists it at DRAFT**, and advances it to INITIATED. Every
later stage advances the state on a document that already exists, so a rejection is a
terminal state on a real payment rather than the absence of one (decision §11).

The basic-field guards below run **before** the insert. Doina's Stage 1 Key Features include
*"Perform basic fields validation"* — a malformed amount is refused before an instruction
exists. Account and funds validation is stage 3's job, on the persisted document.

An **external beneficiary** is captured here, not rejected. The spec makes
`creditor.accountId` nullable and requires only `accountNo` + `name`; Doina's flagship
`wire_domestic` scenario is exactly that shape. When no `accountId` is supplied the
creditor snapshot comes straight off the request and no account lookup runs. Settling such
a payment is stage 5's problem and is not implemented — `payment_rail/execute.py` halts at
SUBMITTED (doc 13 §2 B1).

Reads  ctx: customer_ref, debtor_account_ref, creditor_account_ref, creditor_party,
            instructed_amount, instructed_currency, instructed_currency, payment_rail,
            requested_execution_date, idempotency_key, collections
Writes ctx: now, payment_oid, payment_id, end_to_end_id, txn_code, is_internal,
            is_external_creditor, debtor_account, creditor_account, debtor_customer,
            creditor_customer, debtor_customer_id, creditor_customer_id, payment_doc,
            current_state (or halts on replay)
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from contexts.payment_order_initiation.domain import (
    checks, lifecycle, payment_document, reject_reasons, return_reasons,
)
from contexts.payment_rail.application import ach_receiver_profiles
from contexts.payment_rail.domain import execution_documents
from process.payment_context import PaymentContext
from shared import business_clock
from shared.refs import derive_ref

logger = logging.getLogger(__name__)

STAGE = "1 initiate"


def run(ctx: PaymentContext) -> None:
    c = ctx.collections

    # Intake sanity (R2, Doina "perform basic fields validation"). Kept ahead of every
    # lookup so a malformed request costs no I/O.
    if ctx.instructed_amount <= 0:
        raise ValueError("PaymentInstructedAmount must be greater than 0.")
    if ctx.instructed_amount > ctx.payment_limit_usd:
        raise ValueError(
            f"PaymentInstructedAmount exceeds the limit of {ctx.payment_limit_usd}."
        )
    _check_currency(ctx.instructed_currency)
    _check_requested_execution_date(ctx.requested_execution_date)

    # Idempotent replay. This pre-check is a courtesy, not the guarantee — the unique
    # sparse index on `idempotency.idempotencyKey` is what enforces idempotency, honoured
    # by the DuplicateKeyError branch below.
    if ctx.idempotency_key:
        existing = c.payments.find_one({"idempotency.idempotencyKey": ctx.idempotency_key})
        if existing:
            logger.info(
                "Idempotent replay for endToEndId=%s — returning existing paymentId=%s",
                ctx.idempotency_key,
                existing["paymentId"],
            )
            _stamp_replay_evidence(c, existing, ctx.idempotency_key)
            ctx.stop(existing)
            return

    # Resolve the accounts the instruction names.
    ctx.debtor_account = c.accounts.find_one({"accountId": ctx.debtor_account_ref})
    if not ctx.debtor_account:
        raise ValueError(f"Debtor account {ctx.debtor_account_ref} not found.")
    # An external beneficiary has no account to resolve — the request IS the snapshot.
    ctx.is_external_creditor = ctx.creditor_account_ref is None
    if not ctx.is_external_creditor:
        ctx.creditor_account = c.accounts.find_one({"accountId": ctx.creditor_account_ref})
        if not ctx.creditor_account:
            raise ValueError(f"Creditor account {ctx.creditor_account_ref} not found.")

    # v6: the customer FK lives at customerSnapshot.customerId (top-level customerId removed).
    ctx.debtor_customer_id = ctx.debtor_account["customerSnapshot"]["customerId"]
    ctx.debtor_customer = c.customers.find_one({"customerId": ctx.debtor_customer_id})
    if not ctx.debtor_customer:
        raise ValueError("Customer reference data missing for debtor.")

    if not ctx.is_external_creditor:
        ctx.creditor_customer_id = ctx.creditor_account["customerSnapshot"]["customerId"]
        ctx.creditor_customer = c.customers.find_one({"customerId": ctx.creditor_customer_id})
        if not ctx.creditor_customer:
            raise ValueError("Customer reference data missing for creditor.")

    # "Same customer", NOT "same bank" — an external creditor is never own-account.
    ctx.is_internal = (
        not ctx.is_external_creditor
        and ctx.debtor_customer_id == ctx.creditor_customer_id
    )

    if ctx.payment_rail == "ACH":
        _apply_receiver_correction(ctx)

    # Identifiers. One ObjectId seeds every typed ref so they correlate across collections.
    ctx.payment_oid = ObjectId()
    ctx.payment_id = derive_ref("PAY", ctx.payment_oid)
    # R7 — provenance and idempotency are two concerns. `endToEndId` is the ISO 20022
    # EndToEndIdentification and is always ours; the caller's retry key rides on
    # `idempotency.idempotencyKey` and never becomes part of the payment's public identity.
    ctx.end_to_end_id = derive_ref("E2E", ctx.payment_oid, last_n=12)
    # ISO 20022 BankTransactionCode derived from rail.
    ctx.txn_code = "PMNT-ICDT-BOOK" if ctx.payment_rail == "INTERNAL" else "PMNT-ICDT-ESCT"

    # One timestamp for the instruction. Later stages stamp their own transition times.
    # Business time: real UTC, or the demo clock run's offset for a tagged payment.
    ctx.now = business_clock.ctx_now(ctx)

    # No requested execution date, no forward-dating answer: default to the initiation
    # date so the canonical `payments` doc always carries a non-null ReqdExctnDt (pain.001
    # mandatory; Doina Stage 1 review 2026-09-15, "Sep 14 Data Model"). Same-day in the
    # demo, which is the stage-4 orchestrator's expectation (`orchestrate.py:177`). The
    # dataclass field stays Optional so a test fixture can still build a bare ctx.
    if ctx.requested_execution_date is None:
        ctx.requested_execution_date = ctx.now.date()

    # --- persist at DRAFT ----------------------------------------------------
    # Outside any ACID transaction: an order initiation is a distinct business step
    # (2026-06-18 decision), and it must survive a later validation failure so the
    # rejection is traceable.
    ctx.payment_doc = payment_document.build(ctx)
    if ctx.simulated_rejection:
        # The wire type is derived while the document is built, so this is the first point it is
        # known. A refusal here stores nothing: the lever was asked for something impossible.
        try:
            reject_reasons.validate_lever(
                ctx.simulated_rejection.get("point"), ctx.simulated_rejection.get("reasonCode"),
                (ctx.payment_doc.get("wireDetails") or {}).get("wireType"))
        except reject_reasons.RejectReasonError as exc:
            raise ValueError(f"simulatedRejection: {exc}") from exc
    if ctx.simulated_return:
        try:
            return_reasons.resolve(
                ctx.simulated_return.get("reasonCode"), return_reasons.OUTGOING,
                ctx.simulated_return.get("additionalText"))
        except return_reasons.ReturnReasonError as exc:
            raise ValueError(f"simulatedReturn: {exc}") from exc
    try:
        lifecycle.insert_payment(c.payments, ctx.payment_doc)
    except DuplicateKeyError:
        # Lost a race against a concurrent identical request. The find_one pre-check above
        # cannot serialise these — the unique index on endToEndId is what actually enforces
        # idempotency, and this is the path that honours it. Return the winner's document so
        # both callers see the same payment rather than failing the loser with a spurious 400.
        existing = (
            c.payments.find_one({"idempotency.idempotencyKey": ctx.idempotency_key})
            if ctx.idempotency_key
            else None
        )
        if existing is None:
            raise
        logger.info(
            "Concurrent idempotent replay for idempotencyKey=%s — returning existing paymentId=%s",
            ctx.idempotency_key,
            existing["paymentId"],
        )
        _stamp_replay_evidence(c, existing, ctx.idempotency_key)
        ctx.stop(existing)
        return

    ctx.current_state = lifecycle.DRAFT
    lifecycle.advance_ctx(
        ctx, lifecycle.INITIATED,
        actor="transactions-service",
        reason="Instruction captured",
    )
    if ctx.payment_rail == "ACH":
        _record_ach_entry(ctx)


def _apply_receiver_correction(ctx: PaymentContext) -> None:
    """A notification of change corrected this receiver on an earlier entry: use the corrected
    details for this one ("the corrected data reaches the stored receiver details before the next
    entry goes out", Dec 3). The details as supplied stay on `achDetails.receiverCorrection`."""
    ach = ctx.ach_details or {}
    receiver = ach.get("receiver") or {}
    if not (receiver.get("routingNumber") and receiver.get("accountNumber")):
        return
    profile = ach_receiver_profiles.find_for_instruction(
        ctx.collections.db, ctx.debtor_customer_id, receiver)
    if profile is None:
        return
    corrected = ach_receiver_profiles.corrected_receiver(profile, receiver)
    ctx.ach_details = {**ach, "receiver": corrected, "receiverCorrection": {
        "nocId": profile["nocId"], "changeCode": profile["changeCode"],
        "receiverProfileId": profile["receiverProfileId"],
        "original": {k: receiver.get(k) for k in ("routingNumber", "accountNumber", "accountType")}}}
    if ctx.creditor_party is not None:
        ctx.creditor_party = {**ctx.creditor_party, "accountNo": corrected["accountNumber"],
                              "clearingSystemMemberId": corrected["routingNumber"]}


def _record_ach_entry(ctx: PaymentContext) -> None:
    """One `paymentExecutions` document per intended ACH payment, born QUEUED (Dec 3 stage 1:
    "Create one paymentExecution per intended payment"). It advances in place as the entry is
    batched, transmitted and acknowledged; a payment rejected before it queues closes it FAILED
    (`payment_lifecycle._mark_rejected`)."""
    c = ctx.collections
    execution = execution_documents.ach_entry_execution(payment=ctx.payment_doc, now=ctx.now)
    c.db[execution_documents.PAYMENT_EXECUTIONS].insert_one(execution)
    c.payments.update_one(
        {"_id": ctx.payment_oid},
        {"$push": {"refs.paymentExecutionIds": execution["paymentExecutionId"]}},
    )
    checks.append_checks(c.payments, ctx.payment_oid, [checks.check(
        STAGE, "ach_entry_recorded", checks.PASS, mode=checks.SYNC,
        detail=f"{execution['paymentExecutionId']} records the entry, QUEUED until its window "
               "is built. Advances in place; returns and NOCs are further documents.",
        actor="transactions-service", at=ctx.now,
    )])


# --- basic field validation (R2) ---------------------------------------------

# A requested execution date far in the future is a data-entry slip, not a warehoused
# payment; Phase 1 executes same-day. The window is generous on purpose — the point is to
# catch a mistyped year, not to implement forward-dating rules (that is stage 4's).
_MAX_FORWARD_DATING_DAYS = 365


def _check_currency(currency: str) -> None:
    if not (currency and len(currency) == 3 and currency.isalpha() and currency.isupper()):
        raise ValueError(
            f"PaymentInstructedCurrency {currency!r} is not an ISO-4217 alpha-3 code."
        )


def _check_requested_execution_date(requested) -> None:
    if requested is None:
        return
    today = datetime.now(timezone.utc).date()
    if requested < today:
        raise ValueError("PaymentRequestedExecutionDate is in the past.")
    if requested > today + timedelta(days=_MAX_FORWARD_DATING_DAYS):
        raise ValueError(
            "PaymentRequestedExecutionDate is more than "
            f"{_MAX_FORWARD_DATING_DAYS} days ahead."
        )


def _stamp_replay_evidence(c, winner: dict, key: str) -> None:
    """R3 (doc 24 §0 item 1 / step 3) — leave visible evidence on the winning payment that
    an idempotent replay was absorbed. Without this a same-key second submission returns
    the winner with no trace that the duplicate was caught — the queue and the timeline
    would show nothing, and the demo beat ("idempotency prevents duplicate financial
    effects") would be invisible. Append-only `checks[]`: a correction is a new entry,
    never an edit (same contract as `lifecycle.events[]`).

    Both replay paths land here — the `find_one` pre-check (sequential replay) and the
    `DuplicateKeyError` handler (concurrent race the index caught). The plan names only
    the second; both leave the winner untouched today, so both get the stamp.
    """
    entry = checks.check(
        STAGE, "idempotent_replay_absorbed", checks.PASS,
        mode=checks.SYNC,
        detail=(
            f"Idempotency key {key} absorbed a replay — returning existing payment "
            f"{winner.get('paymentId')}. No second financial effect."
        ),
        actor="transactions-service",
        at=datetime.now(timezone.utc),
    )
    checks.append_checks(c.payments, winner["_id"], [entry])
