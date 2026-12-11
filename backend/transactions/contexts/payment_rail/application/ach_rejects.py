"""Entry reject notices: the operator refuses an entry after it acknowledged the file (A-R1).

Per notice, in this order:

1. the entry execution moves ACKNOWLEDGED -> REJECTED (conditional, so a notice delivered twice
   changes nothing the second time);
2. the operator's notice is stored as an INBOUND message;
3. the payment goes REJECTED (legal from IN_PROGRESS) with a structured rejection record;
4. an `ACH_ENTRY_REJECTED` exception opens, deduped on the open (payment, category) pair.

Nothing is reversed here. The customer was debited at origination and stays debited until an
operator approves `REVERSE_POSTING` (Dec 3, A-R1; ACH-AI-4: corrections go through human
approval). The window's expected amount still includes the entry, so the operator's settlement
advice comes up short by exactly this amount (`ach_settlement`).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from contexts.payment_order_initiation.domain import lifecycle
from contexts.payment_rail.application import ach_entry_store
from contexts.payment_rail.domain import ach_file_documents as files, execution_documents as ex
from process.exceptions import (
    CATEGORY_ACH_ENTRY_REJECTED, SERVICE_TRANSACTIONS, SOURCE_STAGE_EXECUTE, record_exception,
)

logger = logging.getLogger(__name__)

ACTOR = "ach-operator"
INITIATOR = "ACH_OPERATOR"


def deliver_reject_notices(service, ach_file_id: str, *, now: Optional[datetime] = None) -> dict:
    """Ask the operator for the file's reject notices and apply each. Safe to run twice."""
    db = service.db
    now = now or datetime.now(timezone.utc)
    file_doc = db[files.ACH_FILES].find_one({"achFileId": ach_file_id, "direction": files.OUTBOUND})
    if file_doc is None:
        raise LookupError(f"ACH file {ach_file_id} not found")
    summary = {"achFileId": ach_file_id, "notices": 0, "rejected": [], "alreadyRejected": [],
               "unmatched": []}
    if file_doc["status"] != files.ACKNOWLEDGED:
        summary["reason"] = f"file is {file_doc['status']}, not ACKNOWLEDGED"
        return summary
    raw = db["canonicalJsonStorage"].find_one(
        {"achFileId": ach_file_id, "purpose": files.ACH_FILE_PURPOSE})
    notices = service.ach_gateway.reject_notices(raw["rawText"])
    summary["notices"] = len(notices)
    for notice in notices:
        outcome = _apply(service, file_doc, notice, now)
        summary[outcome[0]].append(outcome[1])
    return summary


def _apply(service, file_doc: dict, notice, now: datetime) -> tuple[str, str]:
    db = service.db
    entry = ach_entry_store.find_by_trace(db, notice.trace_number, file_doc["achFileId"])
    if entry is None:
        return "unmatched", notice.trace_number
    payment_id = entry["paymentId"]
    won = ach_entry_store.advance(
        db, payment_id, ex.ACKNOWLEDGED, ex.REJECTED, now=now,
        rail_status={"code": notice.reason_code, "reason": notice.reason_text,
                     "simulated": notice.simulated})
    if not won:
        return "alreadyRejected", payment_id

    db["canonicalJsonStorage"].insert_one(files.reject_notice_message(
        ach_file_id=file_doc["achFileId"], payment_id=payment_id, trace_number=notice.trace_number,
        reason_code=notice.reason_code, reason_text=notice.reason_text, now=now))
    payment = service.payments.find_one({"paymentId": payment_id})
    rejected = lifecycle.reject(
        service.payments, payment["_id"], reason=notice.reason_text, actor=ACTOR,
        reason_code=notice.reason_code, initiator=INITIATOR, originating_stage=SOURCE_STAGE_EXECUTE)
    if rejected is None:
        logger.warning("ach reject notice for %s: payment could not move to REJECTED", payment_id)
    record_exception(
        service._collections(), payment, CATEGORY_ACH_ENTRY_REJECTED,
        detail={"achFileId": file_doc["achFileId"], "traceNumber": notice.trace_number,
                "discrepancyReason": notice.reason_text, "discrepancyAmount": payment.get("amount"),
                "returnCode": notice.reason_code, "duplicateOf": None,
                "expectedAmount": None, "actualAmount": None},
        source={"stage": SOURCE_STAGE_EXECUTE, "service": SERVICE_TRANSACTIONS},
    )
    return "rejected", payment_id
