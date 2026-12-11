"""An operator resolves a held incoming ACH entry (phase 6.10): re-run the decision and post.

`RETRY_POSTING` on an `ACH_INBOUND_HELD` exception, and `REPAIR` on an ACH `UTA`, both mean "run the
decision table again and, if the entry can now be applied, apply it". The wire UTA path is untouched
(`uta.repair` resumes the wire saga); this is its ACH counterpart.

The re-run is `ach_inbound_settlement._recheck`, the same call the settlement makes, against the
account as it is now. A REPAIR first points the entry at the account the operator confirmed (the
account's number replaces the claimed one on `achDetails.receiver`, so the settlement's own re-check
resolves the same account). An entry that still cannot be applied changes nothing: the exception stays
OPEN and the caller gets a 409 with the reason.

When the entry can be applied, ONE transaction does all of it: a payment held at RECEIVED walks to
FINAL_VALIDATED, the execution goes HELD -> QUEUED, and the exception closes. If the window has
already settled (the usual case: the hold came from the settlement's own re-check), the entry is posted in
the same transaction through the settlement's posting code, so there is no state where the exception is
closed and nothing posted. If the window has not settled yet the entry waits QUEUED for it. A failure
anywhere rolls the lot back and the exception stays OPEN.

A posted entry flagged `nocPending` (row 8, a C05) sends its NOC after the transaction commits, the way
the settlement does (`ach_rdfi_noc`: never raises, one NOC per trace).

There is no deadline check: only a RETURN has a deadline (decision 15). Posting a held entry late is
allowed.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from contexts.payment_order_initiation.domain import checks, lifecycle
from contexts.payment_order_initiation.domain.payment_document import party_snapshot
from contexts.payment_rail.application import (
    ach_entry_store, ach_inbound_settlement as settlement, ach_rdfi_decision as rdfi,
)
from contexts.payment_rail.application.ach_inbound_accounts import resolve_receiver
from contexts.payment_rail.domain import ach_inbound_mapping as mapping, execution_documents as ex
from contexts.payment_settlement import ach_position
from process.exceptions import ExceptionConflict, STATUS_OPEN, STATUS_RESOLVED

STAGE = "9 exceptions"


def retry(service, exc: dict, payment: dict, *, action: str, actor: str, now: datetime,
          matched_account_id: Optional[str] = None, note: Optional[str] = None) -> None:
    """Apply the held entry `payment` if the decision table now allows it, closing `exc` with
    `action`. Raises `ExceptionConflict` (exception untouched) when it does not."""
    db, payment_id = service.db, payment["paymentId"]
    stays_open = f"Exception {exc['exceptionId']} stays open."
    execution = ach_entry_store.find(db, payment_id)
    state = payment["lifecycle"]["currentState"]
    if (execution or {}).get("status") != ex.HELD or state not in (
            lifecycle.RECEIVED, lifecycle.FINAL_VALIDATED):
        raise ExceptionConflict(f"Payment {payment_id} is not a held entry (execution "
                                f"{(execution or {}).get('status')}, payment {state}). {stays_open}")
    position = db["settlementPositions"].find_one({
        "rail": ach_position.RAIL, "flow": ach_position.INBOUND, "paymentIds": payment_id})
    if position is None:
        raise ExceptionConflict(f"No inbound settlement position holds {payment_id}. {stays_open}")

    receiver = _receiver(db, payment, matched_account_id)
    if receiver is None:
        raise ExceptionConflict(f"No customer account matches the entry. {stays_open}")
    corrected = _with_receiver(payment, receiver)
    decision = settlement._recheck(service, position, corrected, now)
    if decision["outcome"] not in rdfi.POSTS:
        raise ExceptionConflict(f"The entry still cannot be applied: {decision['reason']} "
                                f"{stays_open}")

    settled = (position["settlementStatus"] == settlement.SETTLED
               and position["outcome"] in settlement._SETTLES)
    summary = {key: decision[key] for key in ("outcome", "cause", "proposedReturnCode",
                                              "returnDeadline")}

    def callback(session):
        payments, oid = service.payments, corrected["_id"]
        if state == lifecycle.RECEIVED:
            _confirm_receiver(payments, corrected, now, session)
            for to_state, reason in ((lifecycle.VALIDATED, "Receiver account resolved"),
                                     (lifecycle.ENRICHED, "Account restrictions and originator screened"),
                                     (lifecycle.FINAL_VALIDATED, "Posting decision recorded")):
                lifecycle.advance(payments, oid, to_state, actor=actor, actor_type="USER",
                                  reason=f"{reason} ({action})", session=session, at=now)
        if not ach_entry_store.advance(
                db, payment_id, ex.HELD, ex.QUEUED, now=now, session=session, inbound=True,
                details={"decision": summary, "heldCause": None,
                         **({"nocPending": decision["nocPending"]} if decision["nocPending"] else {})}):
            raise ExceptionConflict(f"Payment {payment_id} is no longer held. {stays_open}")
        db["settlementPositions"].update_one(
            {"_id": position["_id"]},
            {"$inc": {"heldAmountCents": -int(execution["amountCents"])}}, session=session)
        if settled:
            settlement.post_in_transaction(service, position, corrected, now, None, session)
        checks.append_checks(payments, oid, [checks.check(
            STAGE, "ach_posting_retried", checks.PASS, mode=checks.SYNC, actor=actor, at=now,
            detail=(f"{action}: the decision was run again and the entry can be applied"
                    + (", and was posted" if settled else f"; it waits for the {position['window']} "
                       "window's settlement")
                    + (f" ({note})" if note else "") + "."))], session=session)
        closed = db["exceptions"].update_one(
            {"_id": exc["_id"], "status": STATUS_OPEN},
            {"$set": {"status": STATUS_RESOLVED, "updatedAt": now,
                      "resolution": {"action": action, "by": actor, "at": now, "note": note}}},
            session=session)
        if closed.matched_count == 0:
            raise ExceptionConflict(f"Exception {exc['exceptionId']} is no longer OPEN.")

    try:
        with db.client.start_session() as session:
            session.with_transaction(callback)
    except settlement.FundsGone as error:
        raise ExceptionConflict(f"{error}. {stays_open}") from error
    except lifecycle.IllegalTransition as error:
        raise ExceptionConflict(f"Payment {payment_id} moved while the entry was being applied; "
                                f"nothing was recorded. {stays_open}") from error
    if settled:
        settlement._send_pending_noc(service, payment_id, ach_entry_store.find(db, payment_id), now)


def _receiver(db, payment: dict, matched_account_id: Optional[str]) -> Optional[dict]:
    ach = payment["achDetails"]
    if matched_account_id is None:
        return resolve_receiver(db, {"dfiAccountNumber": ach["receiver"]["accountNumber"]})
    account = db["accounts"].find_one({"accountId": matched_account_id})
    if account is None:
        return None
    return resolve_receiver(db, {"dfiAccountNumber": account["accountNumber"]})


def _with_receiver(payment: dict, receiver: dict) -> dict:
    """`payment` with the customer slot, the receiver's account number and type and the customer id
    set to the account the entry is (now) addressed to. A copy: nothing is written."""
    account, ach = receiver["account"], payment["achDetails"]
    slot = party_snapshot(receiver["customer"] or {}, account)
    key = "creditor" if ach["direction"] == mapping.CREDIT else "debtor"
    customer_id = (receiver["customer"] or {}).get("customerId")
    return {**payment, key: slot,
            **({"customerId": customer_id} if customer_id else {}),
            "achDetails": {**ach, "receiver": {
                **ach["receiver"], "accountNumber": account["accountNumber"],
                "accountType": receiver["accountType"]}}}


def _confirm_receiver(payments, corrected: dict, now: datetime, session) -> None:
    ach = corrected["achDetails"]
    key = "creditor" if ach["direction"] == mapping.CREDIT else "debtor"
    payments.update_one({"_id": corrected["_id"]}, {"$set": {
        key: corrected[key], "customerId": corrected.get("customerId"),
        "achDetails.receiver": ach["receiver"], "updatedAt": now}}, session=session)
