"""ACH window settlement, stage 7: the operator's advice settles a window's net position.

One call per (window, settlement date). The operator's advice says what it settled; the position
records expected vs actual and the outcome; every payment in the window that is still IN_PROGRESS
and was not rejected flips to SETTLED. The ledger's settlement worker then posts the per-payment
`Dr 1132 / Cr 1121` event by change stream (decision 5), unchanged.

The expected amount includes an entry the operator rejected after the file ack, so in A-R1 the
advice is short by exactly that entry. That gap is explained evidence for reconciliation (4.10),
not an error here.

Outcomes follow the wire's classes. MATCHED and UNMATCHED settle the payments (an unmatched
settlement still settles; reconciliation catches the shortfall). DELAYED sends no advice: the
position stays PENDING with `adviceDueAt` and a later MATCHED run completes it. EXCEPTION settles
nothing. Re-running a settled window changes nothing.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from contexts.payment_order_initiation.domain import checks, lifecycle
from contexts.payment_rail.application import ach_entry_store
from contexts.payment_rail.domain import ach_config, execution_documents as ex
from contexts.payment_settlement import ach_position

logger = logging.getLogger(__name__)

STAGE = "7 settle"
ACTOR = "ach-settlement-service"
SETTLEMENT_ACCOUNT_CODE = "1121"
CLEARING_ACCOUNT_ID = "ACC-CLEARING-ACH"
SETTLED, EXCEPTION_STATUS = "SETTLED", "EXCEPTION"
_SETTLES = {"MATCHED", "UNMATCHED"}


def run_settlement(service, *, window: str, settlement_date: date, direction: str = "CREDIT",
                   outcome: str = "MATCHED", short_by_cents: int = 0, now: Optional[datetime] = None,
                   config: ach_config.AchConfig = ach_config.DEFAULT_CONFIG) -> dict:
    db = service.db
    now = now or datetime.now(timezone.utc)
    key = {"rail": ach_position.RAIL, "window": window, "direction": direction,
           "valueDate": settlement_date.isoformat()}
    position = db["settlementPositions"].find_one(key)
    if position is None:
        raise LookupError(f"no ACH settlement position for {window} on {settlement_date}")
    summary = {"settlementPositionId": position["settlementPositionId"], "window": window,
               "settlementDate": settlement_date.isoformat(), "outcome": None,
               "expectedAmountCents": position["expectedAmountCents"], "rejectedAmountCents": 0,
               "actualAmountCents": None, "settled": [], "alreadySettled": False}

    if position["settlementStatus"] == SETTLED:
        summary.update(outcome=position["outcome"], actualAmountCents=position["actualAmountCents"],
                       rejectedAmountCents=position.get("rejectedAmountCents", 0),
                       alreadySettled=True)
        _settle_payments(service, position, summary, now)       # repairs a half-finished run
        return summary

    rejected_cents = _rejected_cents(db, position)
    summary["rejectedAmountCents"] = rejected_cents
    advice = service.ach_gateway.settlement_advice(
        window=window, direction=direction, settlement_date=settlement_date.isoformat(),
        expected_cents=position["expectedAmountCents"], rejected_cents=rejected_cents,
        outcome=outcome, short_by_cents=short_by_cents)

    if advice is None:
        due = now + timedelta(minutes=config.advice_grace_minutes)
        _set_position(db, position, {"outcome": "DELAYED", "adviceDueAt": due,
                                     "rejectedAmountCents": rejected_cents, "updatedAt": now})
        summary["outcome"] = "DELAYED"
        return summary

    status = SETTLED if advice.outcome in _SETTLES else EXCEPTION_STATUS
    _set_position(db, position, {
        "outcome": advice.outcome, "actualAmountCents": advice.actual_cents,
        "settlementStatus": status, "adviceRef": advice.advice_ref, "adviceDueAt": None,
        "rejectedAmountCents": rejected_cents, "settledAt": now, "updatedAt": now})
    summary.update(outcome=advice.outcome, actualAmountCents=advice.actual_cents)
    if advice.outcome in _SETTLES:
        position = db["settlementPositions"].find_one({"_id": position["_id"]})
        _settle_payments(service, position, summary, now, advice_ref=advice.advice_ref)
    return summary


def _rejected_cents(db, position: dict) -> int:
    total = 0
    for payment_id in position["paymentIds"]:
        entry = ach_entry_store.find(db, payment_id)
        if entry is not None and entry["status"] == ex.REJECTED:
            total += int(entry.get("amountCents") or 0)
    return total


def _set_position(db, position: dict, fields: dict) -> None:
    db["settlementPositions"].update_one({"_id": position["_id"]}, {"$set": fields})


def _settle_payments(service, position: dict, summary: dict, now: datetime,
                     advice_ref: Optional[str] = None) -> None:
    if position["outcome"] not in _SETTLES:
        return
    payments = service.payments
    for payment_id in position["paymentIds"]:
        entry = ach_entry_store.find(service.db, payment_id)
        if entry is None or entry["status"] != ex.ACKNOWLEDGED:
            continue                                  # rejected or failed: nothing to settle
        payment = payments.find_one({"paymentId": payment_id})
        if payment is None or (payment.get("lifecycle") or {}).get("currentState") != lifecycle.IN_PROGRESS:
            continue
        if position["direction"] == "DEBIT":
            _credit_customer(service, payment, now)
        try:
            lifecycle.advance(
                payments, payment["_id"], lifecycle.SETTLED, actor=ACTOR,
                reason=f"SIMULATED ACH settlement advice {advice_ref or position.get('adviceRef')}",
                from_state=lifecycle.IN_PROGRESS,
                extra={"lifecycle.settlementStatus": "SETTLED",
                       "clearing.settlementAccountCode": SETTLEMENT_ACCOUNT_CODE,
                       "clearing.settledAt": now.isoformat(),
                       "clearing.settlementDate": position["valueDate"]})
        except lifecycle.IllegalTransition:
            logger.info("ach settlement: %s no longer IN_PROGRESS; skipping", payment_id)
            continue
        checks.append_checks(payments, payment["_id"], [checks.check(
            STAGE, "ach_settlement_completed", checks.PASS, mode=checks.SYNC,
            detail=(f"Window {position['window']} settled {position['valueDate']} "
                    f"(position {position['settlementPositionId']}, outcome {position['outcome']}). "
                    f"Clearing 1132 released to settlement account {SETTLEMENT_ACCOUNT_CODE} by "
                    "the ledger service via CDC."),
            actor=ACTOR, at=now)])
        summary["settled"].append(payment_id)


def _credit_customer(service, payment: dict, now: datetime) -> None:
    """An outgoing debit's money: when settlement is confirmed, `Dr ACH clearing / Cr customer`
    (Dec 3 stage 6, demo simplification). One ACID transaction: the clearing account debited, the
    customer credited and the `transactions` doc written, which the ledger turns into the principal
    event by change stream; the settlement event (`Dr 1121 / Cr 1132`) follows from the SETTLED
    transition. A repeat finds the `transactions` doc and moves nothing (a half-finished run)."""
    from contexts.payment_rail import documents
    db = service.db
    if db["transactions"].find_one({"paymentId": payment["paymentId"]}) is not None:
        return
    amount = float(payment["amount"])
    clearing = db["accounts"].find_one({"accountId": CLEARING_ACCOUNT_ID})
    customer_account = db["accounts"].find_one({"accountId": payment["debtor"]["accountId"]})
    if clearing is None or customer_account is None:
        raise ValueError("The ACH clearing account or the originator's account is missing; "
                         "cannot credit a settled debit.")
    customer = db["customers"].find_one(
        {"customerId": customer_account["customerSnapshot"]["customerId"]}) or {}

    def callback(session):
        db["accounts"].update_one(
            {"accountId": clearing["accountId"]},
            {"$inc": {"balance.current": -amount, "balance.available": -amount,
                      "balance.ledger": -amount},
             "$set": {"balance.updatedAt": now, "updatedAt": now}}, session=session)
        after = db["accounts"].find_one_and_update(
            {"accountId": customer_account["accountId"]},
            {"$inc": {"balance.current": amount, "balance.available": amount,
                      "balance.ledger": amount},
             "$set": {"balance.updatedAt": now, "updatedAt": now}},
            session=session, return_document=True)
        if after is None:
            raise ValueError("The originator's account did not match; the credit was rolled back.")
        doc = documents.transaction_doc(
            payment_oid=payment["_id"], payment_id=payment["paymentId"], debtor_account=clearing,
            debtor_customer={}, creditor_account=customer_account, creditor_customer=customer,
            debtor_after=clearing, amount=amount, currency=payment["currency"], payment_rail="ACH",
            txn_code="PMNT-RCDT-ESCT", is_internal=False, payment_execution_id=None, now=now,
            direction="INBOUND")
        doc["description"] = f"ACH debit collected: {payment['paymentId']}"
        db["transactions"].insert_one(doc, session=session)
        db["payments"].update_one({"paymentId": payment["paymentId"]},
                                  {"$set": {"refs.transactionId": doc["txnId"]}}, session=session)

    client = getattr(db, "client", None)
    if client is None:
        callback(None)
    else:
        with client.start_session() as session:
            session.with_transaction(callback)
