"""Suspense: incoming wire funds the bank holds because they cannot be applied (wire returns plan D5).

An incoming payment that cannot be applied (Unable to Apply, `resolve._fail`) has arrived at our
nostro, but no customer can be credited. The books must show it: `Dr 1111 Nostro / Cr 2411 Unapplied
Incoming Funds` at arrival, and the reverse when the funds leave, either back to the sender (the
return) or into the normal flow (a Repair, which books the credit afresh).

Each movement is a memo `transactions` document the ledger's ingest worker already turns into a
balanced event (it reads each account's own `gl.accountCode`). The hold and the repair release live
under `<paymentId>-SUSP` / `<paymentId>-SUSP-REL`, never the payment's own id: several readers assume
ONE transaction per real paymentId (settlement worker, `reverse_posting`, posting write-back), and a
repaired payment later books its own. The return's release is the RETURN payment's own movement
(see `returns.return_incoming`).

A deployment without the two seeded accounts (`ACC-NOSTRO-WIRE`, `ACC-SUSPENSE-WIRE`, GL 2411) skips
the hold with a WARN check and keeps today's behaviour; its unable-to-apply Return then falls back to
the legacy close.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from bson import ObjectId

from contexts.payment_order_initiation.domain import checks
from contexts.payment_rail import documents

logger = logging.getLogger(__name__)

NOSTRO_ACCOUNT_ID = "ACC-NOSTRO-WIRE"
SUSPENSE_ACCOUNT_ID = "ACC-SUSPENSE-WIRE"

HELD = "HELD"
RELEASED = "RELEASED"
HOLD = "HOLD"
RELEASE = "RELEASE"

STAGE = "9 exceptions"
ACTOR = "financial-gateway"


def hold_ref(payment_id: str) -> str:
    return f"{payment_id}-SUSP"


def release_ref(payment_id: str) -> str:
    return f"{payment_id}-SUSP-REL"


def accounts_of(c: Any) -> Optional[tuple[dict, dict]]:
    """`(nostro, suspense)` account documents, or None when the deployment is not seeded."""
    nostro = c.accounts.find_one({"accountId": NOSTRO_ACCOUNT_ID})
    suspense = c.accounts.find_one({"accountId": SUSPENSE_ACCOUNT_ID})
    return (nostro, suspense) if nostro and suspense else None


def is_held(payment: dict) -> bool:
    return ((payment.get("suspense") or {}).get("status")) == HELD


def move(c: Any, *, payer: dict, payee: dict, amount: float, currency: str, payment_oid: ObjectId,
         payment_id: str, kind: str, description: str, now: datetime, session) -> dict:
    """One memo movement: balances moved (`+` on a hold, `-` on a release) and the `transactions`
    document written, inside the caller's transaction. `payer` is debited in the GL, `payee`
    credited (`ingest_worker` reads their `gl.accountCode`)."""
    sign = 1 if kind == HOLD else -1
    for account in (payer, payee):
        c.accounts.find_one_and_update(
            {"accountId": account["accountId"]},
            {"$inc": {"balance.current": sign * amount, "balance.available": sign * amount,
                      "balance.ledger": sign * amount},
             "$set": {"balance.updatedAt": now, "updatedAt": now}},
            session=session,
        )
    txn = documents.transaction_doc(
        payment_oid=payment_oid, payment_id=payment_id,
        debtor_account=payer, debtor_customer={}, creditor_account=payee, creditor_customer={},
        debtor_after=payer, amount=amount, currency=currency, payment_rail="WIRE",
        txn_code="PMNT-RCDT-ESCT", is_internal=False, now=now,
        direction="INBOUND" if kind == HOLD else "OUTBOUND",
    )
    txn["description"] = description
    txn["suspense"] = kind
    c.transactions.insert_one(txn, session=session)
    return txn


def hold(ctx) -> Optional[dict]:
    """Hold an unapplied incoming payment's funds in suspense. Idempotent; None when skipped."""
    c = ctx.collections
    payment = ctx.payment_doc or c.payments.find_one({"_id": ctx.payment_oid}) or {}
    if payment.get("suspense"):
        return payment["suspense"]
    pair = accounts_of(c)
    now = datetime.now(timezone.utc)
    if pair is None:
        checks.append_checks(c.payments, ctx.payment_oid, [checks.check(
            STAGE, "suspense_hold_skipped", checks.WARN, mode=checks.SYNC,
            detail=(f"{NOSTRO_ACCOUNT_ID} / {SUSPENSE_ACCOUNT_ID} are not seeded, so the unapplied "
                    "funds are not held in suspense. Run the sample-seed loader."),
            actor=ACTOR, at=now,
        )])
        return None
    nostro, suspense = pair
    amount, currency = ctx.instructed_amount, ctx.instructed_currency
    ref = hold_ref(ctx.payment_id)

    record = {"status": HELD, "amount": amount, "currency": currency, "heldAt": now, "holdRef": ref}

    def work(session):
        # The marker is the claim and commits with the movement: a crash leaves neither, so a
        # retry cannot move the funds twice. Matching nothing means another caller already held.
        claimed = c.payments.update_one(
            {"_id": ctx.payment_oid, "suspense": {"$exists": False}},
            {"$set": {"suspense": record}}, session=session)
        if claimed.matched_count == 0:
            raise _AlreadyMoved()
        move(c, payer=nostro, payee=suspense, amount=amount, currency=currency,
             payment_oid=ObjectId(), payment_id=ref, kind=HOLD,
             description=f"Unapplied incoming funds held in suspense — {ctx.payment_id}",
             now=now, session=session)

    try:
        _in_transaction(c, work)
    except _AlreadyMoved:
        stored = c.payments.find_one({"_id": ctx.payment_oid}) or {}
        return stored.get("suspense")
    checks.append_checks(c.payments, ctx.payment_oid, [checks.check(
        STAGE, "funds_held_in_suspense", checks.PASS, mode=checks.SYNC,
        detail=(f"{currency} {amount:,.2f} could not be applied and is held in suspense "
                f"(Dr 1111 / Cr 2411, {ref}) until it is repaired or returned."),
        actor=ACTOR, at=now,
    )])
    return record


def release_for_repair(c: Any, payment: dict) -> bool:
    """Release a held payment's funds before a Repair resumes the normal flow. False if none held."""
    if not is_held(payment):
        return False
    pair = accounts_of(c)
    if pair is None:
        raise ValueError("Suspense accounts are not seeded; cannot release the held funds.")
    nostro, suspense = pair
    held = payment["suspense"]
    now = datetime.now(timezone.utc)
    ref = release_ref(payment["paymentId"])

    def work(session):
        claimed = c.payments.update_one(
            {"_id": payment["_id"], "suspense.status": HELD},
            {"$set": {"suspense.status": RELEASED, "suspense.releasedAt": now,
                      "suspense.releaseRef": ref}}, session=session)
        if claimed.matched_count == 0:
            raise _AlreadyMoved()
        move(c, payer=suspense, payee=nostro, amount=held["amount"], currency=held["currency"],
             payment_oid=ObjectId(), payment_id=ref, kind=RELEASE,
             description=f"Suspense released for repair — {payment['paymentId']}",
             now=now, session=session)

    try:
        _in_transaction(c, work)
    except _AlreadyMoved:
        return False
    return True


class _AlreadyMoved(Exception):
    """The suspense marker was already claimed by another caller; nothing was moved."""


def _in_transaction(c: Any, work) -> None:
    client = getattr(getattr(c, "db", None), "client", None)
    if client is None:
        work(None)
        return
    with client.start_session() as session:
        session.with_transaction(work)
