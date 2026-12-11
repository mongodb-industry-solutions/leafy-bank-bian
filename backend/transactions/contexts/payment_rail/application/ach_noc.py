"""Notifications of change (NOC) for entries Leafy originated (ODFI side, stage 9).

The operator delivers a NOC in a stored inbound file (zero-dollar entry, addenda 98). A NOC is
informational: the entry settled and nothing is returned or re-sent. Per NOC:

1. the original entry is found by trace number (none: ORPHAN, held like an orphan return);
2. the change code must be known and its corrected data readable, and the entry must have settled;
3. it is recorded once per original trace number and change code (a new `nacha.noc` execution,
   unique on `inboundKey`);
4. the corrected values are laid into the stored receiver details (`ach_receiver_profiles`), which
   stage 1 applies to the NEXT entry to that receiver. The original entry and the payment are not
   touched.

No funds move and the customer is told as a notice, so there is no approval (Dec 3: no approval when
no funds move). The notice and update deadlines are recorded from `ach_windows.noc_deadlines`;
a NOC arriving after the pass-to-originator deadline records a WARN, nothing more.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Optional

from pymongo.errors import DuplicateKeyError

from contexts.payment_order_initiation.domain import checks, lifecycle
from contexts.payment_orchestration.domain import ach_windows
from contexts.payment_rail.application import ach_entry_store, ach_receiver_profiles
from contexts.payment_rail.application.ach_returns import (
    ACTOR, DUPLICATE, INVALID_REASON, NOT_SETTLED, ORPHAN, RETURNABLE, STAGE, _arrival_date,
)
from contexts.payment_rail.domain import ach_return_reasons as reasons, execution_documents as ex
from contexts.payment_rail.domain import nacha_records as rec
from process.exceptions import (
    CATEGORY_ACH_RETURN_EXCEPTION, SERVICE_TRANSACTIONS, SOURCE_STAGE_EXECUTE,
    SUBJECT_ACH_RETURN_ITEM, record_exception, record_or_append_item,
)

logger = logging.getLogger(__name__)


def process_nocs(service, file_doc: dict, parsed: dict, *, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    summary = {"achFileId": file_doc["achFileId"], "nocs": 0, "applied": [], "held": [], "failed": []}
    arrival = _arrival_date(file_doc)
    for batch in parsed["batches"]:
        for record in batch["entries"]:
            addenda = next((a for a in record["addenda"]
                            if a.get("addendaTypeCode") == rec.ADDENDA_TYPE_NOC), None)
            if addenda is None:
                continue
            summary["nocs"] += 1
            try:
                outcome, ref = _apply(service, file_doc, addenda, arrival, now)
            except Exception:
                # One bad item must not abort the file; it stays RECEIVED and a re-delivery retries.
                ref = addenda["originalTraceNumber"]
                logger.exception("ach noc for trace %s failed", ref)
                summary["failed"].append({"cause": "ERROR", "ref": ref})
                continue
            if outcome == "applied":
                summary["applied"].append(ref)
            elif outcome == "alreadyApplied":
                summary.setdefault("alreadyApplied", []).append(ref)
            else:
                summary["held"].append({"cause": outcome, "ref": ref})
    return summary


class _AlreadyRecorded(Exception):
    """The NOC execution's unique key was taken: another delivery recorded it first."""


def _apply(service, file_doc, addenda, arrival: date, now, retry: bool = True) -> tuple[str, str]:
    db = service.db
    trace, code = addenda["originalTraceNumber"], addenda["changeCode"]
    original = ach_entry_store.find_by_trace(db, trace)
    if original is None:
        return _hold(service, file_doc, None, addenda, ORPHAN,
                     f"NOC {code} names trace number {trace}, which matches no entry Leafy "
                     "originated. Nothing was changed.")
    payment = service.payments.find_one({"paymentId": original["paymentId"]})
    if payment is None:
        return _hold(service, file_doc, None, addenda, ORPHAN,
                     f"NOC {code} names trace number {trace}, whose payment {original['paymentId']} "
                     "no longer exists. Nothing was changed.")
    try:
        corrected = reasons.parse_corrected_data(code, addenda["correctedData"])
    except reasons.ChangeCodeError as exc:
        return _hold(service, file_doc, payment, addenda, INVALID_REASON, str(exc))
    recorded = db[ex.PAYMENT_EXECUTIONS].find_one(
        {"inboundKey": ex.inbound_key(trace, code), "messageType": ex.ACH_NOC})
    if recorded is not None:
        if recorded["achFileId"] == file_doc["achFileId"]:
            return "alreadyApplied", payment["paymentId"]
        return _hold(service, file_doc, payment, addenda, DUPLICATE,
                     f"NOC {code} for entry {trace} was already recorded.")
    state = (payment.get("lifecycle") or {}).get("currentState")
    if state not in RETURNABLE:
        return _hold(service, file_doc, payment, addenda, NOT_SETTLED,
                     f"Entry {trace} is {state}; a NOC follows a settled entry.")

    settled = (payment.get("clearing") or {}).get("settlementDate")
    deadlines = (ach_windows.noc_deadlines(date.fromisoformat(str(settled)[:10]))
                 if settled else {"passToOriginatorBy": None, "originatorUpdateBy": None})
    doc = ex.ach_noc_execution(
        payment=payment, entry=original, ach_file_id=file_doc["achFileId"], addenda=addenda,
        corrected=corrected, change_text=reasons.change_text(code),
        notice_by=_iso(deadlines["passToOriginatorBy"]), update_by=_iso(deadlines["originatorUpdateBy"]),
        now=now)
    receiver = (payment.get("achDetails") or {}).get("receiver") or {}
    late = deadlines["passToOriginatorBy"] is not None and arrival > deadlines["passToOriginatorBy"]

    def callback(session):
        try:
            db[ex.PAYMENT_EXECUTIONS].insert_one(doc, session=session)
        except DuplicateKeyError as exc:
            raise _AlreadyRecorded from exc
        ach_receiver_profiles.record_change(
            db, payment=payment, receiver=receiver, change_code=code, corrected=corrected,
            noc_id=doc["paymentExecutionId"], original_trace_number=trace, now=now, session=session)
        checks.append_checks(service.payments, payment["_id"], [
            checks.check(STAGE, "ach_noc_received", checks.WARN if late else checks.PASS,
                         mode=checks.SYNC, actor=ACTOR, at=now,
                         detail=f"Notification of change {code} ({reasons.change_text(code)}) for entry "
                                f"{trace}. Stored receiver details updated for future entries; the "
                                "original entry is unchanged."
                                + (f" Received {arrival.isoformat()}, after the pass-to-originator "
                                   f"deadline {deadlines['passToOriginatorBy'].isoformat()}." if late else "")),
            checks.check(STAGE, "customer_notified", checks.PASS, mode=checks.SYNC, actor=ACTOR, at=now,
                         detail=f"Informational customer notice recorded for NOC {code} (no funds move, "
                                "so no approval). The originator updates by "
                                f"{_iso(deadlines['originatorUpdateBy'])}."),
        ], session=session)

    # The NOC document, the profile update and the checks land together or not at all.
    try:
        with db.client.start_session() as session:
            session.with_transaction(callback)
    except _AlreadyRecorded:
        return _hold(service, file_doc, payment, addenda, DUPLICATE,
                     f"NOC {code} for entry {trace} was already recorded.")
    except DuplicateKeyError:
        # A concurrent NOC created the receiver profile first. One more pass finds it and updates.
        if not retry:
            raise
        return _apply(service, file_doc, addenda, arrival, now, retry=False)
    return "applied", payment["paymentId"]


def _iso(day) -> Optional[str]:
    return day.isoformat() if day else None


def _hold(service, file_doc, payment, addenda, cause: str, why: str) -> tuple[str, str]:
    trace, code = addenda["originalTraceNumber"], addenda["changeCode"]
    payment_id = payment["paymentId"] if payment else f"ACHRET-{trace}-{code}"
    hold = record_or_append_item if payment else record_exception
    hold(
        service._collections(), payment or {"paymentId": payment_id}, CATEGORY_ACH_RETURN_EXCEPTION,
        detail={"achFileId": file_doc["achFileId"], "originalTraceNumber": trace, "cause": cause,
                "discrepancyReason": why, "discrepancyAmount": None, "returnCode": code,
                "duplicateOf": None, "expectedAmount": None, "actualAmount": None},
        source={"stage": SOURCE_STAGE_EXECUTE, "service": SERVICE_TRANSACTIONS},
        subject_ref=None if payment else {
            "kind": SUBJECT_ACH_RETURN_ITEM, "achFileId": file_doc["achFileId"],
            "traceNumber": trace, "returnCode": code})
    if payment:
        checks.append_checks(service.payments, payment["_id"], [checks.check(
            STAGE, "ach_noc_held", checks.WARN, mode=checks.SYNC, actor=ACTOR, at=datetime.now(timezone.utc),
            detail=f"NOC {code} for entry {trace} held ({cause}): {why}")])
    return cause, payment_id
