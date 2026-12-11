"""The ACH window job: queued entries in, a transmitted NACHA file and originated payments out.

Per (window, settlement date), the job:

1. selects the window's queued payments (APPROVED, `achDetails.window`, `achDetails.settlementDate`);
2. reserves a block of trace numbers and builds the file (pure: `ach_batching`, `nacha_writer`);
3. in ONE transaction, claims every entry (QUEUED -> BATCHED, conditional on QUEUED, so a second
   run cannot double-batch it) and inserts the raw file message and the `achFiles` document;
4. transmits the file to the simulated operator and records its acknowledgement;
5. per entry, posts the origination through `execute.originate_ach_entry` (customer debit, ACH
   clearing credit) and marks the entry ACKNOWLEDGED;
6. opens the window's net `settlementPositions` document (expected amount, no actual yet).

The operator rejecting an entry is a later notice (`ach_rejects`), and the position settles on the
operator's advice (`ach_settlement`); neither is decided here. Re-running a window with nothing
queued does nothing. A file the operator rejects leaves its entries BATCHED and the payments
APPROVED with a file-level exception: the demo resolves it, nothing is retried automatically.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from contexts.party_authentication.domain import ach_authorization
from contexts.payment_order_initiation.domain import checks, lifecycle
from contexts.payment_rail import execute
from contexts.payment_rail.application import ach_entry_store, ach_trace_sequence
from contexts.payment_rail.domain import (
    ach_batching, ach_config, ach_file_documents as files, execution_documents as ex,
)
from contexts.payment_rail.domain.nacha_writer import write
from contexts.payment_settlement import ach_position
from process.exceptions import (
    CATEGORY_ACH_FILE_REJECTED, SERVICE_TRANSACTIONS, SOURCE_STAGE_EXECUTE, record_exception,
)
from shared import business_clock
from shared.refs import derive_ref

logger = logging.getLogger(__name__)

MAX_CLAIM_ATTEMPTS = 3
ORIGINATION_ACTOR = "ach-origination-service"
CANONICAL_STORAGE = "canonicalJsonStorage"


class _ClaimLost(Exception):
    """Another run took an entry between selection and claim; the transaction rolls back."""


def queued_payments(db, window: str, settlement_date: str) -> list[dict]:
    return db["payments"].find({
        "rail": "ACH", "status": "APPROVED", "achDetails.window": window,
        "achDetails.settlementDate": settlement_date,
    })


def run_window(service, *, window: str, settlement_date: date,
               now: Optional[datetime] = None, file_reject: Optional[str] = None,
               config: ach_config.AchConfig = ach_config.DEFAULT_CONFIG) -> dict:
    """Run one window. Returns a summary: file id, entry counts, rejected file reason."""
    db = service.db
    now = now or datetime.now(timezone.utc)
    now_et = business_clock.to_et(now)
    withdrawn = _withdraw_unauthorized_debits(service, window, settlement_date.isoformat(), now)
    for attempt in range(MAX_CLAIM_ATTEMPTS):
        payments = _eligible(db, window, settlement_date.isoformat())
        if not payments:
            return {"window": window, "settlementDate": settlement_date.isoformat(),
                    "achFileId": None, "entries": 0, "originated": 0, "failed": [],
                    "withdrawn": withdrawn, "fileAccepted": None, "reason": "no queued entries"}
        try:
            built = _claim_and_store(service, payments, window, settlement_date, now, now_et, config)
            break
        except _ClaimLost:
            logger.info("ach window %s: an entry was claimed by another run; retrying", window)
    else:
        raise RuntimeError(f"could not claim the {window} window after {MAX_CLAIM_ATTEMPTS} attempts")

    summary = _transmit_and_originate(service, built, window, settlement_date, now, file_reject, config)
    summary["withdrawn"] = withdrawn
    return summary


def _withdraw_unauthorized_debits(service, window: str, settlement_date: str, now: datetime) -> list[dict]:
    """"Block origination" (Dec 3, Q2): a debit whose authorization was revoked, expired or no longer
    covers it between queueing and the window run is taken out of the queue and rejected, so it
    never reaches the file. Credits are untouched."""
    db, withdrawn = service.db, []
    for payment in _eligible(db, window, settlement_date):
        ach = payment.get("achDetails") or {}
        if ach.get("direction") != "DEBIT":
            continue
        ref = ach.get("authorizationRef")
        record = db["achAuthorizations"].find_one({"authorizationId": ref}) if ref else None
        issue = ach_authorization.check(
            record, ref=ref, customer_id=payment["customerId"], receiver=ach.get("receiver") or {},
            sec_code=ach.get("secCode"), amount_cents=int(round(float(payment["amount"]) * 100)),
            today=ach_authorization.entry_date(ach, now.date()),
            original_receiver=(ach.get("receiverCorrection") or {}).get("original"))
        if issue is None:
            continue
        if not ach_entry_store.advance(db, payment["paymentId"], ex.QUEUED, ex.FAILED, now=now,
                                       rail_status={"code": issue.code, "reason": issue.message}):
            continue
        lifecycle.reject(service.payments, payment["_id"], reason=issue.message, actor=ORIGINATION_ACTOR,
                         reason_code=issue.code, initiator="BANK", originating_stage=SOURCE_STAGE_EXECUTE)
        checks.append_checks(service.payments, payment["_id"], [checks.check(
            "5 execute", "ach_debit_authorized", checks.FAIL, mode=checks.SYNC, detail=issue.message,
            actor=ORIGINATION_ACTOR, at=now, code=issue.code, field="achDetails.authorizationRef")])
        logger.info("ach window %s: debit %s withdrawn (%s)", window, payment["paymentId"], issue.code)
        withdrawn.append({"paymentId": payment["paymentId"], "code": issue.code, "reason": issue.message})
    return withdrawn


def _eligible(db, window: str, settlement_date: str) -> list[dict]:
    """Queued payments whose entry execution is still QUEUED (the claim's own precondition)."""
    out = []
    for payment in queued_payments(db, window, settlement_date):
        entry = ach_entry_store.find(db, payment["paymentId"])
        if entry is not None and entry["status"] == ex.QUEUED:
            out.append(payment)
    return out


def _claim_and_store(service, payments, window, settlement_date, now, now_et, config) -> dict:
    db = service.db
    entries = [ach_batching.queue_entry(p) for p in payments]
    first = ach_trace_sequence.reserve(
        db, odfi_id=config.odfi_id, business_date=now_et.date(), count=len(entries))
    full = ach_batching.build_file(entries, now_et=now_et, first_sequence=first, config=config)
    file_oid, message_oid = ObjectId(), ObjectId()
    ach_file_id, message_id = derive_ref("ACHF", file_oid), derive_ref("PM", message_oid)
    claimed: list[str] = []

    def callback(session):
        claimed.clear()
        for entry in entries:
            where = full["placement"][entry["paymentId"]]
            won = ach_entry_store.advance(
                db, entry["paymentId"], ex.QUEUED, ex.BATCHED, now=now, session=session,
                trace_number=where["traceNumber"], ach_file_id=ach_file_id,
                batch_number=where["batchNumber"], approval_state=ex.APPROVAL_APPROVED)
            if won:
                claimed.append(entry["paymentId"])
        if not claimed:
            raise _ClaimLost()
        if len(claimed) != len(entries):
            raise _ClaimLost()                  # all or nothing: re-select and try again
        written = write(full["file"])
        file_doc = files.ach_file(
            parsed=written["parsed"], text=written["text"], direction=files.OUTBOUND,
            window=window, settlement_date=settlement_date, payment_ids_by_trace=full["byTrace"],
            raw_file_ref=message_id, now=now, oid=file_oid)
        db[CANONICAL_STORAGE].insert_one(files.raw_file_message(
            text=written["text"], ach_file_id=ach_file_id, direction=files.OUTBOUND, now=now,
            parsed=written["parsed"], oid=message_oid), session=session)
        db[files.ACH_FILES].insert_one(file_doc, session=session)
        return {"text": written["text"], "file": file_doc}

    with db.client.start_session() as session:
        stored = session.with_transaction(callback)
    return {**stored, "entries": entries, "placement": full["placement"], "achFileId": ach_file_id,
            "messageId": message_id}


def _transmit_and_originate(service, built, window, settlement_date, now, file_reject, config) -> dict:
    db, gateway = service.db, service.ach_gateway
    ach_file_id, file_doc = built["achFileId"], built["file"]
    summary = {"window": window, "settlementDate": settlement_date.isoformat(),
               "achFileId": ach_file_id, "entries": len(built["entries"]), "originated": 0,
               "failed": [], "fileAccepted": None, "reason": None}

    ack = gateway.transmit(built["text"], ach_file_id=ach_file_id, reject_reason=file_reject)
    for entry in built["entries"]:
        ach_entry_store.advance(db, entry["paymentId"], ex.BATCHED, ex.TRANSMITTED, now=now)
    _advance_file(db, ach_file_id, files.BUILT, files.TRANSMITTED, now)
    summary["fileAccepted"] = ack.accepted
    if not ack.accepted:
        _advance_file(db, ach_file_id, files.TRANSMITTED, files.REJECTED, now)
        summary["reason"] = ack.reason
        for entry in built["entries"]:
            ach_entry_store.advance(db, entry["paymentId"], ex.TRANSMITTED, ex.REJECTED, now=now,
                                    rail_status={"code": "FILE_REJECTED", "reason": ack.reason})
        _file_exception(service, built, ack.reason)
        return summary
    _advance_file(db, ach_file_id, files.TRANSMITTED, files.ACKNOWLEDGED, now)

    for entry in built["entries"]:
        payment_id = entry["paymentId"]
        where = built["placement"][payment_id]
        try:
            _originate(service, payment_id, ack, built, where, settlement_date)
            ach_entry_store.advance(db, payment_id, ex.TRANSMITTED, ex.ACKNOWLEDGED, now=now,
                                    rail_status={"code": "ACK", "fileRef": ack.file_ref,
                                                 "message": "File acknowledged by the operator."})
            summary["originated"] += 1
        except ValueError as exc:
            logger.exception("ach origination failed for %s", payment_id)
            ach_entry_store.advance(db, payment_id, ex.TRANSMITTED, ex.FAILED, now=now,
                                    rail_status={"code": "ORIGINATION_FAILED", "reason": str(exc)})
            summary["failed"].append({"paymentId": payment_id, "reason": str(exc)})
    _open_position(db, built, window, settlement_date, now)
    return summary


def _originate(service, payment_id, ack, built, where, settlement_date) -> None:
    payment = service.payments.find_one({"paymentId": payment_id})
    entry = ach_entry_store.find(service.db, payment_id)
    ctx = service.ach_origination_context(payment)
    execute.originate_ach_entry(
        ctx, file_ref=ack.file_ref, execution_id=entry["paymentExecutionId"],
        raw_message_id=built["messageId"], trace_number=where["traceNumber"],
        ach_file_id=built["achFileId"], settlement_date=settlement_date.isoformat())


def _advance_file(db, ach_file_id: str, current: str, new: str, now: datetime) -> None:
    db[files.ACH_FILES].update_one(
        {"achFileId": ach_file_id, "status": current},
        {"$set": files.advance_file(current, new, now=now)})


def _open_position(db, built, window, settlement_date, now) -> None:
    """The window's net position: insert, or add this file to an existing one (a second file in
    the same window and direction extends the net rather than creating a rival position)."""
    positions = db["settlementPositions"]
    rows = [{"paymentId": e["paymentId"], "direction": e.get("direction") or "CREDIT",
             "amountCents": e["amountCents"],
             "achFileId": built["achFileId"]} for e in built["entries"]]
    for doc in ach_position.net_positions(rows, window=window, value_date=settlement_date, now=now):
        try:
            positions.insert_one(doc)
        except DuplicateKeyError:
            positions.update_one(
                ach_position.position_key(window=window, direction=doc["direction"],
                                          value_date=doc["valueDate"]),
                {"$addToSet": {"achFileIds": {"$each": doc["achFileIds"]},
                               "paymentIds": {"$each": doc["paymentIds"]}},
                 "$inc": {"entryCount": doc["entryCount"],
                          "expectedAmountCents": doc["expectedAmountCents"]}})


def _file_exception(service, built, reason: str) -> None:
    first = service.payments.find_one({"paymentId": built["entries"][0]["paymentId"]}) or {}
    record_exception(
        service._collections(), first, CATEGORY_ACH_FILE_REJECTED,
        detail={"achFileId": built["achFileId"], "discrepancyReason": reason,
                "discrepancyAmount": None, "returnCode": None, "duplicateOf": None,
                "expectedAmount": None, "actualAmount": None},
        source={"stage": SOURCE_STAGE_EXECUTE, "service": SERVICE_TRANSACTIONS},
    )
