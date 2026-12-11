"""Incoming ACH entries, stages 6 and 7: the operator's settlement posts what Leafy queued.

Arrival (`ach_inbound_entries`) validated each entry and queued it; nothing moved. One call here is
one (window, settlement date, direction): the operator's advice says what it settled, the inbound
position records expected vs actual and the outcome, and every QUEUED entry of the position is
re-checked and posted. It mirrors `ach_settlement.run_settlement` (the outgoing side): MATCHED and
UNMATCHED settle, DELAYED sends no advice and leaves the position PENDING with `adviceDueAt`,
EXCEPTION settles nothing, and re-running a settled window changes nothing (a straggler still QUEUED is
posted, as the outgoing repair does).

## One entry, one transaction (decision 4, 5)

The funds and restriction rows are re-run first (`ach_rdfi_decision.decide` again, against the
account as it is now): funds and restrictions can change between arrival and settlement. A failed
re-check turns the entry into a HOLD in the same run: the execution goes HELD, the exception opens
(stage `6 post`), nothing moves. Otherwise, in ONE transaction: FINAL_VALIDATED -> ACCEPTED (the
posting decision; "posted and not returned", no message is sent) -> IN_PROGRESS -> the money move ->
SETTLED, and the execution QUEUED -> SETTLED. The ACCEPTED claim is guarded on FINAL_VALIDATED, so the
loser of two simultaneous runs aborts before any money moves.

## The money move

The same shape the outgoing-debit settlement credit writes (`ach_settlement._apply_debit_credit`)
and the incoming wire credit (`apply._credit`): guarded `$inc` of the ACH clearing account and the
customer's account, and one `transactions` document `direction INBOUND` whose payer and payee the
ledger turns into the principal event. An incoming CREDIT is `Dr clearing / Cr customer`
(payer clearing, payee customer). An incoming DEBIT is the reverse (payer customer, payee clearing),
and the customer's decrement is guarded by `balance.available >= amount`, so the balance cannot go
negative even when two writers race. `settlementCreditOf = <paymentId>` rides the same unique partial
index as the outgoing credit (`idx_txn_settlement_credit_of_unique`): one settlement move per payment,
whichever direction the customer's money goes (the name is the outgoing side's; no new field or
index). The payment's `SETTLED` update, stamped with `clearing.settlementAccountCode`, is what the
ledger's settlement worker consumes; the ledger is not touched.

An entry that decided APPLY_WITH_NOC posts like any other; once the posting transaction has
committed, `ach_rdfi_noc.send_noc` sends the C05 (its own transaction, so a NOC failure never undoes or
blocks the posting; it is recorded and a re-run of the settlement retries it, see that module).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from pymongo.errors import DuplicateKeyError

from contexts.payment_order_initiation.domain import checks, lifecycle
from contexts.payment_rail import documents
from contexts.payment_rail.application import (
    ach_entry_store, ach_inbound_entries as entries, ach_rdfi_decision as rdfi, ach_rdfi_noc as noc,
)
from contexts.payment_rail.application.ach_inbound_accounts import resolve_receiver
from contexts.payment_rail.domain import (
    ach_config, ach_inbound_mapping as mapping, execution_documents as ex,
)
from contexts.payment_settlement import ach_position
from contexts.payment_settlement.ach_settlement import CLEARING_ACCOUNT_ID, SETTLEMENT_ACCOUNT_CODE
from process.exceptions import SOURCE_STAGE_ACH_POST

logger = logging.getLogger(__name__)

ACTOR = "ach-settlement-service"
SETTLED, EXCEPTION_STATUS = "SETTLED", "EXCEPTION"
_SETTLES = {"MATCHED", "UNMATCHED"}
_TXN_CODE = {mapping.CREDIT: "PMNT-RCDT-ESCT", mapping.DEBIT: "PMNT-RDDT-PMDD"}


class FundsGone(RuntimeError):
    """The customer's available balance no longer covers a debit at the moment of the move."""


def run_settlement(service, *, window: str, settlement_date: date, direction: str = "CREDIT",
                   outcome: str = "MATCHED", short_by_cents: int = 0,
                   now: Optional[datetime] = None,
                   config: ach_config.AchConfig = ach_config.DEFAULT_CONFIG) -> dict:
    db = service.db
    now = now or datetime.now(timezone.utc)
    key = ach_position.position_key(window=window, direction=direction,
                                    value_date=settlement_date.isoformat(),
                                    flow=ach_position.INBOUND)
    position = db["settlementPositions"].find_one(key)
    if position is None:
        raise LookupError(f"no inbound ACH settlement position for {window} on {settlement_date}")
    summary = {"settlementPositionId": position["settlementPositionId"], "window": window,
               "settlementDate": settlement_date.isoformat(), "direction": direction,
               "outcome": None, "expectedAmountCents": position["expectedAmountCents"],
               "actualAmountCents": None, "settled": [], "held": [], "failed": [],
               "incomplete": False, "alreadySettled": False}

    if position["settlementStatus"] == SETTLED:
        summary.update(outcome=position["outcome"], actualAmountCents=position["actualAmountCents"],
                       alreadySettled=True)
        _settle_entries(service, position, summary, now)         # repairs a half-finished run
        return summary

    advice = service.ach_gateway.inbound_advice(
        window=window, direction=direction, settlement_date=settlement_date.isoformat(),
        expected_cents=position["expectedAmountCents"], outcome=outcome,
        short_by_cents=short_by_cents)

    if advice is None:
        due = now + timedelta(minutes=config.advice_grace_minutes)
        _set_position(db, position, {"outcome": "DELAYED", "adviceDueAt": due, "updatedAt": now})
        summary["outcome"] = "DELAYED"
        return summary

    status = SETTLED if advice.outcome in _SETTLES else EXCEPTION_STATUS
    _set_position(db, position, {
        "outcome": advice.outcome, "actualAmountCents": advice.actual_cents,
        "settlementStatus": status, "adviceRef": advice.advice_ref, "adviceDueAt": None,
        "settledAt": now, "updatedAt": now,
        **({"paymentsPending": True} if advice.outcome in _SETTLES else {})})
    summary.update(outcome=advice.outcome, actualAmountCents=advice.actual_cents)
    if advice.outcome in _SETTLES:
        position = db["settlementPositions"].find_one({"_id": position["_id"]})
        _settle_entries(service, position, summary, now, advice_ref=advice.advice_ref)
    return summary


def _set_position(db, position: dict, fields: dict) -> None:
    db["settlementPositions"].update_one({"_id": position["_id"]}, {"$set": fields})


def _settle_entries(service, position: dict, summary: dict, now: datetime,
                    advice_ref: Optional[str] = None) -> None:
    if position["outcome"] not in _SETTLES:
        return
    db = service.db
    for payment_id in position["paymentIds"]:
        execution = ach_entry_store.find(db, payment_id)
        if execution is not None and execution["status"] == ex.SETTLED:
            _send_pending_noc(service, payment_id, execution, now)   # retries a NOC that failed
            continue
        if execution is None or execution["status"] != ex.QUEUED:
            continue                                  # held or never queued
        payment = service.payments.find_one({"paymentId": payment_id})
        if payment is None or payment["lifecycle"]["currentState"] != lifecycle.FINAL_VALIDATED:
            continue
        try:
            result = _settle_one(service, position, payment, now, advice_ref)
        except Exception as error:
            # One bad entry must not strand the rest of the window; the position keeps
            # `paymentsPending` so the worker (or a re-run) retries it.
            logger.exception("ach inbound settlement: %s failed", payment_id)
            summary["failed"].append({"paymentId": payment_id, "error": str(error)})
            continue
        if result == "settled":
            summary["settled"].append(payment_id)
        elif result:
            summary["held"].append({"paymentId": payment_id, "cause": result})
    summary["incomplete"] = bool(summary["failed"])
    _set_position(db, position, {"paymentsPending": summary["incomplete"],
                                 "heldAmountCents": _held_cents(db, position)})


def _send_pending_noc(service, payment_id: str, execution: dict, now: datetime) -> None:
    if not noc.pending_noc(service.db, execution):
        return
    payment = service.payments.find_one({"paymentId": payment_id})
    if payment is not None and payment["lifecycle"]["currentState"] in (
            lifecycle.SETTLED, lifecycle.RECONCILED):
        noc.send_noc(service, payment, execution, now=now)


def _held_cents(db, position: dict) -> int:
    total = 0
    for payment_id in position["paymentIds"]:
        execution = ach_entry_store.find(db, payment_id)
        if execution is not None and execution["status"] == ex.HELD:
            total += int(execution["amountCents"])
    return total


def _settle_one(service, position: dict, payment: dict, now: datetime,
                advice_ref: Optional[str]) -> Optional[str]:
    """Re-check, then post or hold one queued entry. Returns "settled", the hold's cause, or None
    when another run got there first."""
    decision = _recheck(service, position, payment, now)
    if decision["outcome"] not in rdfi.POSTS:
        return _hold(service, position, payment, decision, now)
    try:
        result = _post(service, position, payment, now, advice_ref)
        _send_pending_noc(service, payment["paymentId"],
                          ach_entry_store.find(service.db, payment["paymentId"]), now)
        return result
    except FundsGone:
        decision = _recheck(service, position, payment, now)
        if decision["outcome"] in rdfi.POSTS:
            raise
        return _hold(service, position, payment, decision, now)
    except (lifecycle.IllegalTransition, DuplicateKeyError):
        logger.info("ach inbound settlement: %s already settled or no longer queued; skipping",
                    payment["paymentId"])
        return None


def _recheck(service, position: dict, payment: dict, now: datetime) -> dict:
    ach = payment["achDetails"]
    entry = {"receivingDfiId": ach["receiver"]["routingNumber"][:8], "traceNumber": ach["traceNumber"],
             "transactionCode": ach["transactionCode"], "amountCents": _cents(payment["amount"]),
             "dfiAccountNumber": ach["receiver"]["accountNumber"]}
    receiver = resolve_receiver(service.db, entry)
    pending = (entries.pending_credits(service.db, receiver["account"]["accountId"])
               if receiver and ach["direction"] == mapping.DEBIT else [])
    originator = ach["originator"]
    return rdfi.decide(
        entry=entry, sec_code=ach["secCode"], receiver=receiver,
        screening=rdfi.screen_originator(originator["companyName"], originator.get("individualName")),
        settlement_date=date.fromisoformat(position["valueDate"]),
        same_day=mapping.same_day(position["window"]), pending_credits=pending, now=now)


def _hold(service, position: dict, payment: dict, decision: dict, now: datetime) -> Optional[str]:
    """A failed re-check: the execution goes QUEUED -> HELD and the exception opens, in one
    transaction; the payment stays at FINAL_VALIDATED and nothing moves."""
    db = service.db
    ach = payment["achDetails"]

    def callback(session):
        moved = ach_entry_store.advance(
            db, payment["paymentId"], ex.QUEUED, ex.HELD, now=now, session=session, inbound=True,
            details={"decision": {key: decision[key] for key in (
                "outcome", "cause", "proposedReturnCode", "returnDeadline")},
                "heldCause": decision["cause"]})
        if not moved:
            raise lifecycle.IllegalTransition(f"{payment['paymentId']} is no longer queued")
        checks.append_checks(service.payments, payment["_id"], [checks.check(
            SOURCE_STAGE_ACH_POST, "ach_settlement_recheck", checks.FAIL, mode=checks.SYNC,
            actor=ACTOR, at=now,
            detail=f"Held at settlement of {position['window']} {position['valueDate']}: "
                   f"{decision['reason']}")], session=session)
        entries.open_hold(service, payment, decision, ach["achFileId"], ach["traceNumber"],
                          SOURCE_STAGE_ACH_POST, session)

    try:
        with db.client.start_session() as session:
            session.with_transaction(callback)
    except (lifecycle.IllegalTransition, DuplicateKeyError):
        return None
    return decision["cause"]


def _post(service, position: dict, payment: dict, now: datetime, advice_ref: Optional[str]) -> str:
    def callback(session):
        post_in_transaction(service, position, payment, now, advice_ref, session)

    with service.db.client.start_session() as session:
        session.with_transaction(callback)
    return "settled"


def post_in_transaction(service, position: dict, payment: dict, now: datetime,
                        advice_ref: Optional[str], session) -> None:
    """Post one queued entry inside the caller's transaction. Also what `ach_inbound_resolution` runs
    for a held entry an operator re-queues after its window settled."""
    db, payments, oid = service.db, service.payments, payment["_id"]
    reason = f"SIMULATED ACH settlement advice {advice_ref or position.get('adviceRef')}"
    lifecycle.advance(payments, oid, lifecycle.ACCEPTED, actor=ACTOR, session=session, at=now,
                      reason=f"Posting decision: apply ({reason})",
                      from_state=lifecycle.FINAL_VALIDATED)
    lifecycle.advance(payments, oid, lifecycle.IN_PROGRESS, actor=ACTOR, session=session,
                      at=now, reason="Posting to the customer's account",
                      from_state=lifecycle.ACCEPTED)
    txn = _move_money(db, payment, now, session)
    lifecycle.advance(
        payments, oid, lifecycle.SETTLED, actor=ACTOR, session=session, at=now, reason=reason,
        from_state=lifecycle.IN_PROGRESS,
        extra={"lifecycle.settlementStatus": "SETTLED",
               "clearing.settlementAccountCode": SETTLEMENT_ACCOUNT_CODE,
               "clearing.settledAt": now.isoformat(),
               "clearing.settlementDate": position["valueDate"],
               "refs.transactionId": txn["txnId"]})
    if not ach_entry_store.advance(db, payment["paymentId"], ex.QUEUED, ex.SETTLED, now=now,
                                   session=session, inbound=True):
        raise lifecycle.IllegalTransition(f"{payment['paymentId']} is no longer queued")
    checks.append_checks(payments, oid, [checks.check(
        SOURCE_STAGE_ACH_POST, "ach_inbound_posted", checks.PASS, mode=checks.SYNC, actor=ACTOR,
        at=now, detail=(
            f"Window {position['window']} settled {position['valueDate']} (position "
            f"{position['settlementPositionId']}, outcome {position['outcome']}): "
            f"{'credited to' if payment['achDetails']['direction'] == mapping.CREDIT else 'debited from'} "
            f"the customer's account, transaction {txn['txnId']}. Clearing 1132 released to "
            f"settlement account {SETTLEMENT_ACCOUNT_CODE} by the ledger service via CDC."))],
        session=session)


def _move_money(db, payment: dict, now: datetime, session) -> dict:
    """The entry's money, inside the caller's transaction (see the module docstring)."""
    credit = payment["achDetails"]["direction"] == mapping.CREDIT
    customer_id = (payment["creditor"] if credit else payment["debtor"])["accountId"]
    amount = float(payment["amount"])
    clearing = db["accounts"].find_one({"accountId": CLEARING_ACCOUNT_ID}, session=session)
    customer_account = db["accounts"].find_one({"accountId": customer_id}, session=session)
    if clearing is None or customer_account is None:
        raise ValueError("The ACH clearing account or the receiver's account is missing; cannot post.")
    customer = db["customers"].find_one(
        {"customerId": customer_account["customerSnapshot"]["customerId"]}, session=session) or {}

    def move(sign: int) -> dict:
        return {"$inc": {"balance.current": sign * amount, "balance.available": sign * amount,
                         "balance.ledger": sign * amount},
                "$set": {"balance.updatedAt": now, "updatedAt": now}}

    if credit:
        db["accounts"].update_one({"accountId": CLEARING_ACCOUNT_ID}, move(-1), session=session)
        after = db["accounts"].find_one_and_update(
            {"accountId": customer_id}, move(1), session=session, return_document=True)
        payer, payer_customer, payee, payee_customer, payer_after = (
            clearing, {}, after, customer, clearing)
    else:
        after = db["accounts"].find_one_and_update(
            {"accountId": customer_id, "balance.available": {"$gte": amount}}, move(-1),
            session=session, return_document=True)
        if after is None:
            raise FundsGone(f"available balance on {customer_id} no longer covers {amount}")
        db["accounts"].update_one({"accountId": CLEARING_ACCOUNT_ID}, move(1), session=session)
        payer, payer_customer, payee, payee_customer, payer_after = (
            after, customer, clearing, {}, after)
    if after is None:
        raise ValueError("The receiver's account did not match; the move was rolled back.")

    txn = documents.transaction_doc(
        payment_oid=payment["_id"], payment_id=payment["paymentId"], debtor_account=payer,
        debtor_customer=payer_customer, creditor_account=payee, creditor_customer=payee_customer,
        debtor_after=payer_after, amount=amount, currency=payment["currency"], payment_rail="ACH",
        txn_code=_TXN_CODE[payment["achDetails"]["direction"]], is_internal=False,
        payment_execution_id=None, now=now, direction="INBOUND")
    txn["description"] = (f"ACH {'credit' if credit else 'debit'} received: {payment['paymentId']}")
    txn["settlementCreditOf"] = payment["paymentId"]
    db["transactions"].insert_one(txn, session=session)
    db["notifications"].insert_many(_notifications(payment, txn, credit, clearing, after,
                                                   customer, now), session=session)
    return txn


def _notifications(payment, txn, credit, clearing, after, customer, now) -> list[dict]:
    if credit:
        return documents.build_notifications(
            payment_oid=payment["_id"], payment_id=payment["paymentId"], txn_id=txn["txnId"],
            debtor_account=clearing, creditor_account=after, debtor_customer={}, debtor_after=clearing,
            amount=float(payment["amount"]), currency=payment["currency"], payment_rail="ACH",
            is_internal=False, now=now, direction="INBOUND",
            originator_name=payment["debtor"].get("name"))
    # The customer is the payer: the outgoing wording, naming the originator instead of the clearing account.
    return documents.build_notifications(
        payment_oid=payment["_id"], payment_id=payment["paymentId"], txn_id=txn["txnId"],
        debtor_account=after, creditor_account={**clearing, "accountNumber": payment["creditor"].get("name")},
        debtor_customer=customer, debtor_after=after, amount=float(payment["amount"]),
        currency=payment["currency"], payment_rail="ACH", is_internal=False, now=now)


def _cents(major) -> int:
    return int(round(float(major) * 100))
