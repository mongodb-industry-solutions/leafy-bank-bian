"""Returns Leafy sends as the RDFI (stage 9): the operator approves sending an entry back.

Leafy received the entry (`ach_inbound_entries`); an operator decides to return it with an R-code,
either a held entry before it posts (R01 on a short debit, R02 closed account, R03 no account) or an
entry already posted (R10 and R29 from a customer's report; a credit returned after posting). The
route call IS the approval (plan 6 decision 9); nothing here runs on its own and no deadline sweep
exists (decision 15).

`send_return` checks first, writing nothing:

1. the payment exists (404), is an inbound ACH entry (422) and is not already returned (409);
2. the R-code can return this entry's direction and SEC code (`ach_return_reasons.resolve_return`, 422);
3. today (business time) is inside `ach_windows.return_deadline` for that code (409, deadline in the body);
4. for a posted credit, the customer's balance covers the clawback (409; the guarded update in the
   transaction below is the real guard, this check only stops the file leaving first).

Then it reserves a Leafy-prefixed trace number (`ach_trace_sequence`, the sequence outbound entries
use, so the global trace index cannot collide), writes the return file with Leafy as sender, transmits
it to the operator and, in ONE transaction: stores the file (`achFiles` OUTBOUND kind RETURN, raw text
and parsed JSON under purpose `ACH_RETURN_FILE_OUT`), inserts the `nacha.return` execution, advances
the payment to RETURNED with `return{}`, closes the entry's open exception, and, if the entry had
settled, reverses the posting with `compensation.reverse_posting` (decision 10: a returned credit is
clawed back from the customer under a guarded balance, a returned debit is credited back). The status
change and the reversal commit together or not at all.

The simulated gateway acknowledges deterministically, so the file is acknowledged before the
transaction. A real gateway would need the claim written first; a race lost in the transaction leaves
one transmitted file with no record (the one-per-trace unique key keeps the books single).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from contexts.payment_order_initiation.domain import checks, lifecycle
from contexts.payment_orchestration.domain import ach_windows
from contexts.payment_rail.application import ach_entry_store, ach_trace_sequence
from contexts.payment_rail.domain import (
    ach_config, ach_file_documents as files, ach_return_reasons as reasons,
    execution_documents as ex,
)
from contexts.payment_rail.ports.ach_gateway import AchReturnItem
from process.compensation import customer_credited, reverse_posting
from process.exceptions import (
    ACTION_RETURN, CATEGORY_ACH_INBOUND_HELD, CATEGORY_UTA, STATUS_OPEN, STATUS_RESOLVED,
    ExceptionConflict,
)
from shared import business_clock
from shared.refs import derive_ref

logger = logging.getLogger(__name__)

STAGE = "9 exceptions"
# States an entry can be returned from: held before posting, or posted. Mirrors the lifecycle edges.
UNPOSTED = frozenset({lifecycle.RECEIVED, lifecycle.VALIDATED, lifecycle.ENRICHED,
                      lifecycle.FINAL_VALIDATED})
POSTED = frozenset({lifecycle.SETTLED, lifecycle.RECONCILED})
RETURNABLE = UNPOSTED | POSTED
# Holds Leafy cannot return: the entry is not Leafy's to apply, so there is nothing to send back
# under an R-code (decision 6: dismiss only).
_NOT_RETURNABLE_CAUSES = frozenset({"WRONG_RDFI", "ON_US_ENTRY", "UNSUPPORTED_ENTRY"})
_CLOSED_BY_RETURN = (CATEGORY_ACH_INBOUND_HELD, CATEGORY_UTA)


class RdfiReturnError(ValueError):
    """Base of the typed refusals; the router maps on the subclass."""


class ReturnNotFound(RdfiReturnError):
    """404: no such payment."""


class ReturnNotAllowed(RdfiReturnError):
    """422: not an inbound ACH entry, a code that cannot return it, or an entry Leafy cannot return."""


class ReturnConflict(RdfiReturnError):
    """409: already returned, the state moved, the operator refused the file, or the clawback is short."""


class PastDeadline(ReturnConflict):
    """409: the code's return deadline has passed. `deadline` is an ISO date."""

    def __init__(self, message: str, deadline: str):
        super().__init__(message)
        self.deadline = deadline


def send_return(service, payment_id: str, code: str, *, actor: str,
                now: Optional[datetime] = None, reason: Optional[str] = None,
                config: ach_config.AchConfig = ach_config.DEFAULT_CONFIG) -> dict:
    """Return the entry `payment_id` with R-code `code`. Returns a summary: the return's trace
    number, file id, whether the posting was reversed, and the payment's new state."""
    db = service.db
    now = now or datetime.now(timezone.utc)
    now_et = business_clock.to_et(now)
    payment = _load(service, payment_id)
    ach = payment["achDetails"]
    state = payment["lifecycle"]["currentState"]

    resolved = _check_returnable(db, payment, state, code, now_et.date())
    posted = state in POSTED
    if posted and customer_credited(payment):
        _check_clawback_funds(db, payment)

    entry_execution = ach_entry_store.find(db, payment_id)
    first = ach_trace_sequence.reserve(
        db, odfi_id=config.odfi_id, business_date=now_et.date(), count=1)
    written = service.ach_gateway.rdfi_return_file(
        [_return_item(payment, code)], now_et=now_et, first_sequence=first)
    ack = service.ach_gateway.transmit(written["text"], ach_file_id=f"RETURN-{ach['traceNumber']}")
    if not ack.accepted:
        raise ReturnConflict(f"The operator refused the return file: {ack.reason}")

    trace = written["parsed"]["batches"][0]["entries"][0]["traceNumber"]
    file_oid, message_oid = ObjectId(), ObjectId()
    ach_file_id = derive_ref("ACHF", file_oid)
    file_doc = files.ach_file(
        parsed=written["parsed"], text=written["text"], direction=files.OUTBOUND, window=None,
        settlement_date=None, payment_ids_by_trace={trace: payment_id},
        raw_file_ref=derive_ref("PM", message_oid), now=now, oid=file_oid, kind=files.KIND_RETURN)
    file_doc.update(status=files.ACKNOWLEDGED, transmittedAt=now, acknowledgedAt=now)
    execution = ex.ach_rdfi_return_execution(
        payment=payment, entry_execution=entry_execution, ach_file_id=ach_file_id,
        trace_number=trace, code=code, reason_text=resolved.text,
        return_date=now_et.date().isoformat(), file_ref=ack.file_ref, now=now)
    return_record = lifecycle.build_return_record(
        reason_code=code, reason_text=resolved.text, initiator=resolved.initiator,
        additional_text=reason, originating_stage=STAGE,
        message_ref=execution["paymentExecutionId"])

    def callback(session):
        db["canonicalJsonStorage"].insert_one(files.raw_file_message(
            text=written["text"], ach_file_id=ach_file_id, direction=files.OUTBOUND, now=now,
            parsed=written["parsed"], oid=message_oid, purpose=files.ACH_RETURN_FILE_OUT_PURPOSE),
            session=session)
        db[files.ACH_FILES].insert_one(file_doc, session=session)
        ach_entry_store.insert(db, execution, session=session)
        lifecycle.advance(
            service.payments, payment["_id"], lifecycle.RETURNED, actor=actor,
            actor_type="USER", from_state=state, session=session, at=now, returned=return_record,
            reason=f"Returned to the originator's bank, {code} {resolved.text}"
                   + (f": {reason}" if reason else ""))
        reversal = (reverse_posting(service._collections(), payment, session=session, now=now)
                    if posted else None)
        closed = _close_exceptions(db, payment_id, actor, now, reason, session)
        checks.append_checks(service.payments, payment["_id"], _evidence(
            code, resolved.text, trace, ach_file_id, reversal, closed, actor, now), session=session)
        return reversal

    try:
        with db.client.start_session() as session:
            reversal = session.with_transaction(callback)
    except DuplicateKeyError as exc:
        raise ReturnConflict(f"Entry {ach['traceNumber']} has already been returned.") from exc
    except ExceptionConflict as exc:
        raise ReturnConflict(str(exc)) from exc
    except lifecycle.IllegalTransition as exc:
        current = (service.payments.find_one({"paymentId": payment_id}) or {}).get(
            "lifecycle", {}).get("currentState")
        if current == lifecycle.RETURNED:
            raise ReturnConflict(f"Entry {ach['traceNumber']} has already been returned.") from exc
        raise ReturnConflict(f"Payment {payment_id} moved to {current} while the return was "
                             "being recorded; nothing was recorded. Read it again and retry.") from exc

    logger.info("ach rdfi return %s sent for %s (trace %s, reversed %s)", code, payment_id, trace,
                reversal is not None)
    return {"paymentId": payment_id, "state": lifecycle.RETURNED, "returnCode": code,
            "returnReason": resolved.text, "achFileId": ach_file_id, "returnTraceNumber": trace,
            "originalTraceNumber": ach["traceNumber"], "postingReversed": reversal is not None,
            "reversalTxnId": reversal.reversal["txnId"] if reversal else None}


def _load(service, payment_id: str) -> dict:
    payment = service.payments.find_one({"paymentId": payment_id})
    if payment is None:
        raise ReturnNotFound(f"Payment {payment_id} not found.")
    if (payment.get("rail") != "ACH" or payment.get("direction") != "INBOUND"
            or not payment.get("achDetails")):
        raise ReturnNotAllowed(f"Payment {payment_id} is not an ACH entry Leafy received as RDFI.")
    return payment


def _check_returnable(db, payment: dict, state: str, code: str, today: date):
    ach, payment_id = payment["achDetails"], payment["paymentId"]
    key = ex.rdfi_return_key(ach["traceNumber"])
    if state == lifecycle.RETURNED or ach_entry_store.find_by_inbound_key(db, key):
        raise ReturnConflict(f"Entry {ach['traceNumber']} has already been returned.")
    if state not in RETURNABLE:
        raise ReturnNotAllowed(f"Payment {payment_id} is {state}; only a received, held or "
                               "settled entry can be returned.")
    held = (ach_entry_store.find(db, payment_id) or {}).get("heldCause")
    if held in _NOT_RETURNABLE_CAUSES or str(ach["traceNumber"]).startswith(
            ach_config.DEFAULT_CONFIG.odfi_id):
        raise ReturnNotAllowed(f"Entry {ach['traceNumber']} is not Leafy's to apply ({held or 'ON_US_ENTRY'}); "
                               "dismiss it instead of returning it.")
    try:
        resolved = reasons.resolve_return(code, ach["direction"], ach["secCode"])
    except reasons.ReturnReasonError as exc:
        raise ReturnNotAllowed(str(exc)) from exc
    deadline = ach_windows.return_deadline(
        date.fromisoformat(ach["settlementDate"]), code, bool(ach.get("sameDay")))
    if today > deadline:
        raise PastDeadline(
            f"{code} for entry {ach['traceNumber']} is past its deadline {deadline.isoformat()} "
            f"(today is {today.isoformat()}).", deadline.isoformat())
    return resolved


def _check_clawback_funds(db, payment: dict) -> None:
    account_id = payment["creditor"]["accountId"]
    account = db["accounts"].find_one({"accountId": account_id}) or {}
    available = float((account.get("balance") or {}).get("available") or 0)
    if available < float(payment["amount"]):
        raise ReturnConflict(
            f"Account {account_id} cannot cover taking back {float(payment['amount']):,.2f} "
            f"(available {available:,.2f}); the entry stays posted until the balance can.")


def _return_item(payment: dict, code: str) -> AchReturnItem:
    ach = payment["achDetails"]
    return AchReturnItem(
        original_trace_number=ach["traceNumber"], return_code=code,
        amount_cents=int(round(float(payment["amount"]) * 100)),
        original_transaction_code=ach["transactionCode"], sec_code=ach["secCode"],
        receiving_routing_number=ach["receiver"]["routingNumber"],
        account_number=ach["receiver"]["accountNumber"],
        individual_name=(ach["originator"].get("individualName") or ""),
        company_name=ach.get("companyName") or "", company_id=ach["companyId"])


def _close_exceptions(db, payment_id: str, actor: str, now: datetime, note: Optional[str],
                      session) -> list[str]:
    """Close the entry's open hold or UTA as RETURN. Returns the closed category names."""
    closed = []
    for category in _CLOSED_BY_RETURN:
        result = db["exceptions"].update_one(
            {"paymentId": payment_id, "category": category, "status": STATUS_OPEN},
            {"$set": {"status": STATUS_RESOLVED, "updatedAt": now, "resolution": {
                "action": ACTION_RETURN, "by": actor, "at": now, "note": note}}},
            session=session)
        if result.modified_count:
            closed.append(category)
    return closed


def _evidence(code, text, trace, ach_file_id, reversal, closed, actor, now) -> list[dict]:
    rows = [checks.check(
        STAGE, "ach_rdfi_return_sent", checks.PASS, mode=checks.SYNC, actor=actor, at=now,
        detail=f"Returned with {code} {text}: return entry {trace} in file {ach_file_id}."
               + (f" Closed {', '.join(closed)}." if closed else ""))]
    if reversal is not None:
        posted = reversal.reversal
        rows.append(checks.check(
            STAGE, "compensation_posted", checks.PASS, mode=checks.SYNC, actor=actor, at=now,
            detail=f"The posted entry was reversed with the return: account {posted['payee']['accountId']} "
                   f"/ {posted['payer']['accountId']}, {reversal.amount:,.2f}, reversal "
                   f"{posted['txnId']} (reversalOf {reversal.original_txn_id}). The ledger posts the "
                   "swapped legs via CDC."))
    return rows
