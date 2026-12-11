"""Returns of entries Leafy originated (ODFI side, stage 9).

The operator delivers a return file (`ach_inbound_files` stores it once). Each return entry names
the original entry by trace number, in its addenda 99. Per return, in this order:

1. the original entry is found by trace number; none found is an ORPHAN;
2. the R-code must be one that can return this entry's direction and SEC code, and the amount must
   equal the original's (a return is whole);
3. a second return of the same entry is a DUPLICATE, and an entry that has not settled cannot be
   returned (NOT_SETTLED);
4. a return after `ach_windows.return_deadline` is OUTSIDE_WINDOW;
5. a valid return is recorded in ONE transaction: a new `paymentExecutions` document
   (`nacha.return`, unique per original trace number and R-code) and the payment moving to
   RETURNED with a structured `return{}` record. The original entry execution is not touched.

Nothing is posted here. A valid return opens `ACH_ENTRY_RETURNED`, which an operator approves as
`REVERSE_POSTING` (Dec 3 Q4 and A-R2: auto-record the status, approve the correction; ACH-AI-4: the
ledger changes only on human approval). A return Leafy cannot apply opens `ACH_RETURN_EXCEPTION`
with its `cause`, posts nothing, and can only be dismissed. An orphan has no payment, so its
exception carries a `subjectRef` of kind ACH_RETURN_ITEM.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Optional

from pymongo.errors import DuplicateKeyError

from contexts.payment_order_initiation.domain import checks, lifecycle
from contexts.payment_orchestration.domain import ach_windows
from contexts.payment_rail.application import ach_entry_store
from contexts.payment_rail.domain import (
    ach_return_reasons as reasons, execution_documents as ex, nacha_records as rec,
)
from contexts.payment_rail.domain.nacha_format import NachaFormatError, parse_yymmdd

from process.exceptions import (
    CATEGORY_ACH_ENTRY_RETURNED, CATEGORY_ACH_RETURN_EXCEPTION, SERVICE_TRANSACTIONS,
    SOURCE_STAGE_EXECUTE, SUBJECT_ACH_RETURN_ITEM, record_exception, record_or_append_item,
)

logger = logging.getLogger(__name__)

ACTOR = "ach-operator"
STAGE = "9 exceptions"
RETURNABLE = frozenset({lifecycle.SETTLED, lifecycle.RECONCILED})

ORPHAN, DUPLICATE, OUTSIDE_WINDOW = "ORPHAN", "DUPLICATE", "OUTSIDE_WINDOW"
NOT_SETTLED, INVALID_REASON, AMOUNT_MISMATCH = "NOT_SETTLED", "INVALID_REASON", "AMOUNT_MISMATCH"


def process_returns(service, file_doc: dict, parsed: dict, *,
                    now: Optional[datetime] = None) -> dict:
    """Apply every return in a stored inbound file. Safe to run twice on the same file: a return
    this file already recorded is reported under `alreadyApplied` and nothing else happens."""
    now = now or datetime.now(timezone.utc)
    summary = {"achFileId": file_doc["achFileId"], "returns": 0, "applied": [], "held": [],
               "failed": []}
    arrival = _arrival_date(file_doc)
    for batch in parsed["batches"]:
        for record in batch["entries"]:
            addenda = next((a for a in record["addenda"]
                            if a.get("addendaTypeCode") == rec.ADDENDA_TYPE_RETURN), None)
            if addenda is None:
                continue
            summary["returns"] += 1
            try:
                outcome, ref = _apply(service, file_doc, record, addenda, arrival, now)
            except Exception:
                # One bad item must not abort the file; it stays RECEIVED and a re-delivery retries.
                ref = addenda["originalTraceNumber"]
                logger.exception("ach return for trace %s failed", ref)
                summary["failed"].append({"cause": "ERROR", "ref": ref})
                continue
            if outcome == "applied":
                summary["applied"].append(ref)
            elif outcome == "alreadyApplied":
                summary.setdefault("alreadyApplied", []).append(ref)
            else:
                summary["held"].append({"cause": outcome, "ref": ref})
    return summary


def _arrival_date(file_doc: dict) -> date:
    try:
        return parse_yymmdd(file_doc["fileCreationDate"])
    except NachaFormatError:
        return datetime.now(timezone.utc).date()


def _apply(service, file_doc, record, addenda, arrival: date, now) -> tuple[str, str]:
    db = service.db
    trace, code = addenda["originalTraceNumber"], addenda["returnReasonCode"]
    original = ach_entry_store.find_by_trace(db, trace)
    if original is None:
        return _hold_orphan(service, file_doc, addenda, record, now)
    payment = service.payments.find_one({"paymentId": original["paymentId"]})
    if payment is None:
        return _hold_orphan(service, file_doc, addenda, record, now,
                            why=f"Return {code} names trace number {trace}, whose payment "
                                f"{original['paymentId']} no longer exists. Nothing was posted.")
    held = lambda cause, why: _hold(service, file_doc, payment, addenda, cause, why, record, now)  # noqa: E731

    direction = reasons.CREDIT if rec.is_credit(original["transactionCode"]) else reasons.DEBIT
    try:
        reason = reasons.resolve_return(code, direction, original.get("secCode"))
    except reasons.ReturnReasonError as exc:
        return held(INVALID_REASON, str(exc))
    if record["amountCents"] != original.get("amountCents"):
        return held(AMOUNT_MISMATCH,
                    f"Return amount {record['amountCents']} differs from the entry's "
                    f"{original.get('amountCents')}; a return is whole.")
    state = (payment.get("lifecycle") or {}).get("currentState")
    recorded = _recorded_return(db, trace)
    if recorded is not None and recorded["achFileId"] == file_doc["achFileId"]:
        return "alreadyApplied", payment["paymentId"]       # this same file, run again
    if recorded is not None or state == lifecycle.RETURNED:
        return held(DUPLICATE, f"Entry {trace} has already been returned.")
    if state not in RETURNABLE:
        return held(NOT_SETTLED, f"Entry {trace} is {state}; only a settled entry can be returned.")
    deadline = _deadline(payment, code)
    if deadline is not None and arrival > deadline:
        return held(OUTSIDE_WINDOW, f"{code} arrived {arrival.isoformat()}, after its deadline "
                                    f"{deadline.isoformat()}.")

    exec_doc = ex.ach_return_execution(
        payment=payment, entry=original, ach_file_id=file_doc["achFileId"], entry_record=record,
        addenda=addenda, reason_text=reason.text, return_date=arrival.isoformat(), now=now)
    return_record = lifecycle.build_return_record(
        reason_code=reason.code, reason_text=reason.text, initiator=reason.initiator,
        originating_stage=SOURCE_STAGE_EXECUTE, message_ref=exec_doc["paymentExecutionId"])

    def callback(session):
        db[ex.PAYMENT_EXECUTIONS].insert_one(exec_doc, session=session)
        lifecycle.advance(
            service.payments, payment["_id"], lifecycle.RETURNED, actor=ACTOR,
            reason=f"Returned by the receiving bank, {reason.code} {reason.text}",
            allowed_from=RETURNABLE, session=session, returned=return_record, at=now)
        # The exception and checks join the transaction: no RETURNED payment without them.
        _open_returned(service, file_doc, payment, addenda, reason, record, now, session)

    try:
        with db.client.start_session() as session:
            session.with_transaction(callback)
    except DuplicateKeyError:
        return held(DUPLICATE, f"{code} for entry {trace} was already recorded.")
    except lifecycle.IllegalTransition:
        return held(NOT_SETTLED, f"Entry {trace} left a returnable state before the return applied.")

    return "applied", payment["paymentId"]


def _recorded_return(db, trace: str) -> Optional[dict]:
    return db[ex.PAYMENT_EXECUTIONS].find_one(
        {"messageType": ex.ACH_RETURN, "originalTraceNumber": trace})


def _deadline(payment: dict, code: str) -> Optional[date]:
    settled = (payment.get("clearing") or {}).get("settlementDate")
    if not settled:
        return None
    window = (payment.get("achDetails") or {}).get("window") or ""
    same_day = any(w.same_day and w.id == window for w in ach_windows.DEFAULT_CONFIG.windows)
    return ach_windows.return_deadline(date.fromisoformat(str(settled)[:10]), code, same_day)


def _open_returned(service, file_doc, payment, addenda, reason, record, now, session) -> None:
    amount = payment.get("amount")
    record_exception(
        service._collections(), payment, CATEGORY_ACH_ENTRY_RETURNED,
        detail={"achFileId": file_doc["achFileId"], "originalTraceNumber": addenda["originalTraceNumber"],
                "discrepancyReason": f"{reason.code} {reason.text}", "discrepancyAmount": amount,
                "returnCode": reason.code, "duplicateOf": None, "expectedAmount": None,
                "actualAmount": None},
        source={"stage": SOURCE_STAGE_EXECUTE, "service": SERVICE_TRANSACTIONS}, session=session)
    checks.append_checks(service.payments, payment["_id"], [
        checks.check(STAGE, "ach_return_recorded", checks.PASS, mode=checks.SYNC, actor=ACTOR, at=now,
                     detail=f"Entry {addenda['originalTraceNumber']} returned by the receiving bank: "
                            f"{reason.code} {reason.text}. Status recorded; the customer posting stays "
                            "until an operator approves REVERSE_POSTING."),
        checks.check(STAGE, "customer_notified", checks.PASS, mode=checks.SYNC, actor=ACTOR, at=now,
                     detail=f"Informational customer notice recorded for return {reason.code} "
                            "(no funds move, so no approval)."),
    ], session=session)


def _hold(service, file_doc, payment, addenda, cause: str, why: str, record, now) -> tuple[str, str]:
    code = addenda["returnReasonCode"]
    record_or_append_item(
        service._collections(), payment, CATEGORY_ACH_RETURN_EXCEPTION,
        detail=_held_detail(file_doc, addenda, cause, why, record),
        source={"stage": SOURCE_STAGE_EXECUTE, "service": SERVICE_TRANSACTIONS})
    checks.append_checks(service.payments, payment["_id"], [checks.check(
        STAGE, "ach_return_held", checks.WARN, mode=checks.SYNC, actor=ACTOR, at=now,
        detail=f"Return {code} for entry {addenda['originalTraceNumber']} held ({cause}): {why}")])
    logger.info("ach return %s for %s held: %s", code, payment["paymentId"], cause)
    return cause, payment["paymentId"]


def _hold_orphan(service, file_doc, addenda, record, now, why: Optional[str] = None) -> tuple[str, str]:
    trace, code = addenda["originalTraceNumber"], addenda["returnReasonCode"]
    pseudo_id = f"ACHRET-{trace}-{code}"
    record_exception(
        service._collections(), {"paymentId": pseudo_id}, CATEGORY_ACH_RETURN_EXCEPTION,
        detail=_held_detail(file_doc, addenda, ORPHAN,
                            why or f"Return {code} names trace number {trace}, which matches no entry "
                                   "Leafy originated. Nothing was posted.", record),
        source={"stage": SOURCE_STAGE_EXECUTE, "service": SERVICE_TRANSACTIONS},
        subject_ref={"kind": SUBJECT_ACH_RETURN_ITEM, "achFileId": file_doc["achFileId"],
                     "traceNumber": trace, "returnCode": code})
    return ORPHAN, pseudo_id


def _held_detail(file_doc, addenda, cause: str, why: str, record) -> dict:
    amount = record.get("amountCents")
    return {"achFileId": file_doc["achFileId"], "originalTraceNumber": addenda["originalTraceNumber"],
            "cause": cause, "discrepancyReason": why,
            "discrepancyAmount": None if amount is None else amount / 100,
            "returnCode": addenda["returnReasonCode"], "duplicateOf": None,
            "expectedAmount": None, "actualAmount": None}
