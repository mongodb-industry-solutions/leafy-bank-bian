"""Stage 9 — exceptions, repairs, and returns.

**No BIAN Service Domain**, verified against the v14 landscape: no rows for Exception,
Repair, or Return. That is the answer, not a gap in the search — and it confirms doc 09 §4.
Compensation is a *saga* concern, not a domain one, which is why this file sits in
`process/` beside `payment_lifecycle.py` rather than under `contexts/`.

Put it in a context and every context grows its own retry mechanism.

Doina's rule is the whole design: *"repairs, recalls, returns, and retries should create
additional execution artifacts rather than overwrite the original."* Get `paymentExecutions`
append-only (plan §8 item 4) and most of this stage falls out for free — a return is a new
execution artifact, not a mutation of the old one.

## return_of_funds (doc 24 B5)

The return-of-funds path for a FAILED/RETURNED external wire — the stage's meat. A
RETURNED/UNMATCHED wire leaves the debtor debited and the clearing account `1131` holding;
this restores both in one ACID transaction (the stage-5 `_money_move` pattern inverted):

  1. `$inc` the debtor account **back** up by the held amount; `$inc` `1131` down.
  2. Insert a **compensating `transactions` doc** (`reversalOf` set) — the ledger's
     `ingest_worker` detects `reversalOf` and posts swapped legs (Dr 1131 / Cr customer
     deposit), so 1131 nets back to zero via the same CDC pipeline as the original.
  3. Append a `checks[]` evidence entry on the payment.

Never a balance rewrite; always a compensating movement. The original transaction doc is
byte-unchanged (R7) — the reversal is a new doc, the link lives on it.

`compensate()` (saga partial-failure) stays stubbed: today the only multi-write step is
stage 5's ACID block, which rolls back on its own, so there is nothing to compensate yet.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, NamedTuple, Optional

from pymongo.errors import DuplicateKeyError

from contexts.payment_order_initiation.domain import checks, lifecycle
from contexts.payment_rail import documents
from process.exceptions import STATUS_OPEN, STATUS_RESOLVED, ExceptionConflict
from process.payment_context import PaymentContext

logger = logging.getLogger(__name__)

STAGE = "9 exceptions"


def compensate(ctx: PaymentContext, failed_stage: str, error: Exception) -> None:
    """Saga partial-failure compensation — NOT wired into `payment_lifecycle.run` yet.

    Today the only multi-write step is stage 5's ACID block, which rolls back on its own, so
    there is nothing to compensate. That changes the moment a stage writes durable artifacts
    before the money move and fails after. Kept as the documented home for that path.
    """
    raise NotImplementedError("stage 9 saga compensation — plan §8, after paymentExecutions")


class ReversalExists(ExceptionConflict):
    """A compensating transaction already reverses this payment's boundary transaction."""


class PostedReversal(NamedTuple):
    reversal: dict
    original_txn_id: str
    debtor_id: str
    clearing_id: str
    amount: float


def customer_credited(payment: dict) -> bool:
    """True when the payment's original posting credited the customer: an incoming wire or ACH
    credit, or an outgoing ACH debit. `direction INBOUND` xor (`rail ACH` and `achDetails.direction
    DEBIT`). Mirrors `customer_credited` in ledger `workers/settlement_worker.py` (the services do
    not import each other; `test_compensation_parity` pins the two copies)."""
    inbound = payment.get("direction") == "INBOUND"
    ach_debit = payment.get("rail") == "ACH" and (payment.get("achDetails") or {}).get("direction") == "DEBIT"
    return inbound != ach_debit


def reverse_posting(collections: Any, payment: dict, *, session, now: datetime) -> PostedReversal:
    """Move a payment's principal back: debtor up, clearing `1131` down, plus the compensating
    `transactions` doc (`reversalOf` set) the ledger posts as swapped legs via CDC.

    Joins the caller's `session`, so the caller owns the transaction and the idempotency
    claim that precedes it (`return_of_funds` claims its exception; `reject_and_reverse`
    claims the REJECTED transition). Raises `ReversalExists` when the payment was already
    reversed, before any balance changes. Principal only: the fee is not reversed (the PDF is
    silent on a fee refund; `compensating_transaction_doc` zeroes it).
    """
    c = collections
    payment_id = payment["paymentId"]
    original = c.transactions.find_one({"paymentId": payment_id})
    if original is None:
        raise ValueError(
            f"reverse_posting: no transactions doc for {payment_id} — cannot reverse a "
            "payment with no boundary document."
        )

    amount = original["amount"]
    debtor_id = (original.get("payer") or {}).get("accountId")
    clearing_id = (original.get("payee") or {}).get("accountId")
    if not debtor_id or not clearing_id:
        raise ValueError(f"reverse_posting: original txn {original.get('txnId')} missing payer/payee")
    original_txn_id = original.get("txnId")

    already = (
        f"reverse_posting: a compensating transaction reversing {original_txn_id} "
        "already exists — aborting to avoid double compensation."
    )
    if c.transactions.find_one({"reversalOf": original_txn_id}, {"_id": 1}, session=session):
        raise ReversalExists(already)

    # A payment whose original posting credited the customer (an outgoing ACH DEBIT, an incoming
    # ACH credit) is the mirror: the customer is the payee and clearing the payer, so the reversal
    # takes the customer's credit back and refills clearing. The customer's balance is guarded:
    # a short balance refuses (no overdraft).
    returned_debit = customer_credited(payment)
    if returned_debit:
        customer_id, clearing_id = clearing_id, debtor_id
        debtor_id = customer_id
        debtor_after = c.accounts.find_one_and_update(
            {"accountId": customer_id, "balance.available": {"$gte": amount}},
            {"$inc": {"balance.current": -amount, "balance.available": -amount,
                      "balance.ledger": -amount},
             "$set": {"balance.updatedAt": now, "updatedAt": now}},
            session=session, return_document=True)
        if debtor_after is None:
            raise ExceptionConflict(
                f"reverse_posting: account {customer_id} cannot cover taking back {amount:,.2f}; "
                "the returned debit stays open until the balance can.")
        clearing_after = c.accounts.find_one_and_update(
            {"accountId": clearing_id},
            {"$inc": {"balance.current": amount, "balance.available": amount,
                      "balance.ledger": amount},
             "$set": {"balance.updatedAt": now, "updatedAt": now}},
            session=session, return_document=True)
    else:
        # 1. Restore the debtor (+amount) and reduce the clearing account (-amount). Same
        #    two `accounts` docs the original `_money_move` touched, inverted.
        debtor_after = c.accounts.find_one_and_update(
            {"accountId": debtor_id},
            {
                "$inc": {
                    "balance.current": amount,
                    "balance.available": amount,
                    "balance.ledger": amount,
                },
                "$set": {"balance.updatedAt": now, "updatedAt": now},
            },
            session=session,
            return_document=True,
        )
        if debtor_after is None:
            raise ValueError(f"reverse_posting: debtor account {debtor_id} not found")
        clearing_after = c.accounts.find_one_and_update(
            {"accountId": clearing_id},
            {
                "$inc": {
                    "balance.current": -amount,
                    "balance.available": -amount,
                    "balance.ledger": -amount,
                },
                "$set": {"balance.updatedAt": now, "updatedAt": now},
            },
            session=session,
            return_document=True,
        )
    # The clearing account is the load-bearing counterparty of an external wire
    # (execute.py seeds ACC-CLEARING-WIRE before the money move). A no-match means the
    # debit committed and the credit did not — money destroyed. Abort, never silently
    # succeed (the same invariant _money_move enforces).
    if clearing_after is None:
        raise ValueError(
            f"reverse_posting: clearing account {clearing_id} not found — rolled back."
        )

    # 2. The compensating transactions doc — reversalOf set, same payer/payee/rail/amount.
    # An ACH entry reversed after it settled (a return) is reversed against the settlement
    # account; one reversed before settlement (a reject) still reverses against clearing.
    settled_code = ((payment.get("clearing") or {}).get("settlementAccountCode")
                    if payment.get("rail") == "ACH" else None)
    rev_doc = documents.compensating_transaction_doc(
        original_txn=original, debtor_after=debtor_after, now=now,
        settlement_account_code=settled_code, returned_debit=returned_debit,
    )
    # The find_one guard above cannot stop two concurrent callers; idx_reversal_of_unique
    # can. Raising here aborts the ACID txn, so the balance $incs above roll back too.
    try:
        c.transactions.insert_one(rev_doc, session=session)
    except DuplicateKeyError as exc:
        raise ReversalExists(already) from exc
    return PostedReversal(rev_doc, original_txn_id, debtor_id, clearing_id, amount)


def reject_and_reverse(
    collections: Any,
    payment: dict,
    *,
    reason: str,
    reason_code: Optional[str] = None,
    initiator: Optional[str] = None,
    originating_stage: Optional[str] = None,
    actor: str = "payment-settlement-service",
) -> Optional[dict]:
    """Reject a payment that is already posted and reverse its principal, atomically.

    One ACID transaction: the REJECTED transition (with its structured reject record), the
    reversing money move, and a `compensation_posted` check. Unlike `lifecycle.reject`, this
    does not swallow errors: a reject recorded without its reversal, or the reverse, would
    leave the books wrong.

    Returns the updated payment, or None when the payment is not rejectable now (already
    REJECTED, or SETTLED), in which case nothing is written. The second call is therefore a
    no-op, and the funds hold, consumed at the debit, is not touched.
    """
    c = collections
    now = datetime.now(timezone.utc)
    rejection = lifecycle.build_rejection(
        reason=reason, reason_code=reason_code, initiator=initiator,
        originating_stage=originating_stage,
    )

    def callback(session) -> dict:
        updated = lifecycle.advance(
            c.payments, payment["_id"], lifecycle.REJECTED,
            actor=actor, reason=reason, session=session, at=now,
            allowed_from=lifecycle.rejectable_states(), rejection=rejection,
        )
        posted = reverse_posting(c, payment, session=session, now=now)
        entry = checks.check(
            STAGE, "compensation_posted", checks.PASS,
            mode=checks.SYNC,
            detail=(
                f"Rejected after posting — debtor {posted.debtor_id} restored by "
                f"{posted.amount}, clearing {posted.clearing_id} reduced by {posted.amount}. "
                f"Reversal txn {posted.reversal['txnId']} (reversalOf {posted.original_txn_id}); "
                "ledger posts Dr 1131 / Cr customer deposit via CDC."
            ),
            actor=actor, at=now,
        )
        checks.append_checks(c.payments, payment["_id"], [entry], session=session)
        return updated

    try:
        with c.db.client.start_session() as session:
            return session.with_transaction(callback)
    except (lifecycle.IllegalTransition, ReversalExists):
        return None


def return_of_funds(
    collections: Any, payment: dict, exception: dict, *, note: Optional[str] = None,
    action: str = "RETURN_FUNDS",
) -> dict:
    """Reverse a FAILED/RETURNED external wire: restore the debtor, clear `1131`, and write
    a compensating `transactions` doc (``reversalOf`` set) for the ledger to pick up via CDC.

    ``collections`` is the saga's `PaymentCollections` (reached via the resolve endpoint's
    service, like `settle_payment`/`resolve_review`). ``payment`` is the stored payment doc;
    ``exception`` is the `exceptions` occurrence being resolved (its id rides the evidence
    trail for traceability). One ACID transaction, the `_money_move` pattern inverted.

    Idempotent under concurrency (defect B2): the exception's ``OPEN → RESOLVED`` flip is the
    *first* write inside the ACID transaction and is conditional on ``status == OPEN``
    (document-level lock on the exception doc). The first resolver to commit wins the claim
    and moves the money; a racing resolver's conditional matches 0 (status already RESOLVED),
    raises, and the whole transaction aborts before any balance changes. A prior reversal doc
    (``reversalOf`` already present) is a second guard — it catches a replay that somehow
    bypassed the status check. Together they make double-compensation impossible: the money
    moves exactly once for any exception, regardless of double-clicks, concurrent operators,
    or a crash between the money move and a separate status write.

    Returns the compensating `transactions` doc. The payment's own terminal state is
    **unchanged** — FAILED stays FAILED (B4); resolution is evidence alongside the terminal
    state, never a state change.
    """
    c = collections
    now = datetime.now(timezone.utc)
    exc_id = exception.get("exceptionId", "unknown")
    if c.transactions.find_one({"paymentId": payment["paymentId"]}, {"_id": 1}) is None:
        raise ValueError(
            f"return_of_funds: no transactions doc for {payment['paymentId']} — cannot "
            "reverse a payment with no boundary document."
        )
    def callback(session) -> dict:
        # 0. Win the OPEN claim — conditional on status == OPEN, inside the ACID txn. This is
        #    the idempotency guard (B2): a concurrent resolver's conditional matches 0 once
        #    this commit flips the status, so its whole txn aborts before any money moves.
        #    `reverse_posting`'s own reversal-existence check is the second guard: a replay
        #    that somehow bypassed the status check still cannot move the money twice.
        claim = c.db["exceptions"].find_one_and_update(
            {"_id": exception["_id"], "status": STATUS_OPEN},
            {"$set": {
                "status": STATUS_RESOLVED,
                "resolution": {
                    "action": action,
                    "by": "payments-operations",
                    "at": now,
                    "note": note,
                },
                "updatedAt": now,
            }},
            session=session,
        )
        if claim is None:
            raise ExceptionConflict(
                f"return_of_funds: exception {exc_id} is no longer OPEN — another resolver "
                "already acted. Aborting before any balance change."
            )

        posted = reverse_posting(c, payment, session=session, now=now)
        rev_doc = posted.reversal

        # 3. Evidence on the payment (append-only checks[]). The terminal state is NOT
        #    touched — FAILED stays FAILED (B4).
        entry = checks.check(
            STAGE, "compensation_posted", checks.PASS,
            mode=checks.SYNC,
            detail=(
                f"Return of funds posted for exception {exc_id} — debtor {posted.debtor_id} "
                f"restored by {posted.amount}, clearing {posted.clearing_id} reduced by "
                f"{posted.amount}. Reversal txn {rev_doc['txnId']} (reversalOf "
                f"{posted.original_txn_id}); ledger posts Dr 1131 / Cr customer deposit via CDC."
            ),
            actor="exceptions-service",
            at=now,
        )
        checks.append_checks(c.payments, payment["_id"], [entry], session=session)
        return rev_doc

    with c.db.client.start_session() as session:
        return session.with_transaction(callback)
