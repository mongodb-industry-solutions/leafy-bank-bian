"""Incoming payment files, Leafy as RDFI: receive and validate each entry (stages 1 to 4).

`process_entries` is the third branch of `ach_inbound_processing.receive`, after returns and NOCs.
Per entry (one payment per entry, decision 2), in ONE transaction:

1. an entry already received is absorbed (decision 3: payment key `ACH-IN-<trace>`): the same trace
   with the same amount changes nothing, with another amount it opens an `ACH_INBOUND_HELD`
   (DUPLICATE_CONFLICT) on the first payment and nothing else;
2. otherwise the payment is inserted at DRAFT and advanced to RECEIVED, its `nacha.entry` execution
   (direction INBOUND, status RECEIVED) is inserted, `ach_rdfi_decision.decide` runs the table, and
   the outcome is written: a hold leaves the payment at RECEIVED (rows 1 to 4) or FINAL_VALIDATED
   (rows 5 to 9), opens the exception and moves the execution to HELD; anything else walks the payment
   to FINAL_VALIDATED and queues the execution (QUEUED), to be posted by the window's settlement.

Nothing is posted here. A UTA (no account) reuses `uta.record`, which holds nothing in suspense.

The window's inbound net position is written AFTER the entry's transaction commits and is idempotent
(membership of `paymentIds`), because a unique-key conflict inside a transaction aborts it and the
upsert has to retry as an update. A crash between the two is repaired by a re-delivery: the entry is
absorbed and its position membership is ensured again.

One entry's failure never blocks the file: it is reported under `failed` and the caller leaves the
file RECEIVED, so a re-delivery resumes (every step above is idempotent).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from contexts.financial_gateway.application import uta
from contexts.payment_order_initiation.domain import checks, lifecycle
from contexts.payment_rail.application import ach_entry_store, ach_rdfi_decision as rdfi
from contexts.payment_rail.domain import (
    ach_file_documents as files, ach_inbound_mapping as mapping, execution_documents as ex,
    nacha_records as rec,
)
from contexts.payment_rail.application.ach_inbound_accounts import resolve_receiver
from contexts.payment_settlement import ach_position
from process.exceptions import (
    ACTION_RETRANSMISSION_RECEIVED, CATEGORY_ACH_FILE_INCOMPLETE, CATEGORY_ACH_INBOUND_HELD,
    SERVICE_TRANSACTIONS, SOURCE_STAGE_ACH_DECIDE, SOURCE_STAGE_ACH_RECEIVE,
    SOURCE_STAGE_ACH_VALIDATE, STATUS_OPEN, STATUS_RESOLVED, record_exception, record_or_append_item,
)

logger = logging.getLogger(__name__)

ACTOR = "ach-rdfi-service"
DUPLICATE_CONFLICT = "DUPLICATE_CONFLICT"
# Causes decided before an account is looked at: the payment stays at RECEIVED, never validated.
_UNVALIDATED = frozenset({rdfi.WRONG_RDFI, rdfi.ON_US_ENTRY, rdfi.UNSUPPORTED_ENTRY, rdfi.NO_ACCOUNT})


def process_entries(service, parsed: dict, file_doc: dict, delivery: Optional[dict] = None,
                    now: Optional[datetime] = None) -> dict:
    """Receive every plain entry (neither a return nor a NOC) of a stored inbound payment file.

    `delivery` is `{window, settlementDate}`; None reads them from the stored `achFiles` document
    (a re-delivery). Returns `{achFileId, entries, queued: [paymentId], held: [{cause, ref}],
    alreadyReceived: [paymentId], failed: [{cause, ref}]}`; `queued` and `held` cover every entry of
    the file, absorbed ones included, so a resumed file reports what it holds."""
    now = now or datetime.now(timezone.utc)
    summary = {"achFileId": file_doc["achFileId"], "entries": 0, "queued": [], "held": [],
               "alreadyReceived": [], "failed": []}
    work = [(batch, record) for batch in parsed["batches"] for record in batch["entries"]
            if _is_plain(record)]
    if not work:
        return summary
    delivery = _delivery(file_doc, delivery)
    for batch, record in work:
        summary["entries"] += 1
        trace = record["traceNumber"]
        try:
            outcome, ref, cause, absorbed = _process_entry(
                service, file_doc, batch, record, delivery, now)
        except Exception:
            # One bad entry must not abort the file; it stays RECEIVED and a re-delivery retries.
            logger.exception("ach inbound entry %s failed", trace)
            summary["failed"].append({"cause": "ERROR", "ref": trace})
            continue
        if absorbed:
            summary["alreadyReceived"].append(ref)
        if outcome == "queued":
            summary["queued"].append(ref)
        else:
            summary["held"].append({"cause": cause, "ref": ref})
    service.db[files.ACH_FILES].update_one(
        {"achFileId": file_doc["achFileId"]},
        {"$set": {"contents.entries": len(summary["queued"]), "contents.held": len(summary["held"])}})
    if not summary["failed"]:
        _close_retransmitted(service, file_doc, summary, now)
    return summary


def _is_plain(record: dict) -> bool:
    kinds = {a.get("addendaTypeCode") for a in record["addenda"]}
    return rec.ADDENDA_TYPE_RETURN not in kinds and rec.ADDENDA_TYPE_NOC not in kinds


def _delivery(file_doc: dict, delivery: Optional[dict]) -> dict:
    delivery = delivery or {"window": file_doc.get("window"),
                            "settlementDate": file_doc.get("settlementDate")}
    if not delivery.get("window") or not delivery.get("settlementDate"):
        raise ValueError("A payment file needs the operator's window and settlement date.")
    mapping.same_day(delivery["window"])                      # ValueError for an unknown window
    date.fromisoformat(delivery["settlementDate"])
    return delivery


# --- one entry -------------------------------------------------------------------------------

def _process_entry(service, file_doc, batch, record, delivery, now) -> tuple[str, str, Optional[str], bool]:
    """`(queued | held, paymentId, cause, absorbed)`."""
    key = mapping.idempotency_key(record["traceNumber"])
    existing = service.payments.find_one({"idempotency.idempotencyKey": key})
    if existing is None:
        try:
            return _receive(service, file_doc, batch, record, delivery, now)
        except DuplicateKeyError:
            # A concurrent delivery stored the entry first (the unique key decided); absorb it.
            existing = service.payments.find_one({"idempotency.idempotencyKey": key})
            if existing is None:
                raise
    return _absorb(service, file_doc, existing, record, now)


def _absorb(service, file_doc, existing, record, now) -> tuple[str, str, Optional[str], bool]:
    db, payment_id = service.db, existing["paymentId"]
    cents = _cents(existing["amount"])
    if cents != record["amountCents"]:
        _open_conflict(service, file_doc, existing, record, cents)
        return "held", payment_id, DUPLICATE_CONFLICT, False
    execution = ach_entry_store.find(db, payment_id) or {}
    held = execution.get("status") == ex.HELD
    if existing["achDetails"]["achFileId"] != file_doc["achFileId"]:
        checks.append_checks(service.payments, existing["_id"], [checks.check(
            "1 receive", "inbound_duplicate_absorbed", checks.PASS, mode=checks.SYNC, actor=ACTOR,
            at=now, detail=f"Trace {record['traceNumber']} was already received in file "
                           f"{existing['achDetails']['achFileId']}; file {file_doc['achFileId']} "
                           "repeats it and nothing was applied twice.")])
    _ensure_position(service.db, existing, cents, held, now, file_doc["achFileId"])
    cause = ((execution.get("decision") or {}).get("cause")) if held else None
    return ("held" if held else "queued"), payment_id, cause, True


def _open_conflict(service, file_doc, existing, record, first_cents) -> None:
    trace = record["traceNumber"]
    record_or_append_item(
        service._collections(), existing, CATEGORY_ACH_INBOUND_HELD,
        detail={"achFileId": file_doc["achFileId"], "originalTraceNumber": trace,
                "traceNumber": trace, "cause": DUPLICATE_CONFLICT,
                "discrepancyReason": (
                    f"Trace {trace} was received for ${first_cents / 100:,.2f} and file "
                    f"{file_doc['achFileId']} repeats it for ${record['amountCents'] / 100:,.2f}. "
                    "The first entry is untouched and nothing was applied for this one."),
                "discrepancyAmount": record["amountCents"] / 100, "returnCode": None,
                "duplicateOf": existing["paymentId"], "expectedAmount": first_cents / 100,
                "actualAmount": record["amountCents"] / 100, "currency": "USD",
                "returnDeadline": None, "proposedReturnCode": None,
                "evidence": {"firstAmountCents": first_cents,
                             "repeatedAmountCents": record["amountCents"]}},
        source={"stage": SOURCE_STAGE_ACH_RECEIVE, "service": SERVICE_TRANSACTIONS})


def _receive(service, file_doc, batch, record, delivery, now) -> tuple[str, str, Optional[str], bool]:
    db = service.db
    sec_code = batch["header"]["standardEntryClass"]
    settlement_date = date.fromisoformat(delivery["settlementDate"])
    same_day = mapping.same_day(delivery["window"])
    direction = mapping.entry_direction(record["transactionCode"])

    receiver = None
    if rdfi.entry_issue(record, sec_code) is None:
        receiver = resolve_receiver(db, record)
    pending = (pending_credits(db, receiver["account"]["accountId"])
               if receiver and direction == mapping.DEBIT else [])
    decision = rdfi.decide(
        entry=record, sec_code=sec_code, receiver=receiver,
        screening=rdfi.screen_originator(batch["header"]["companyName"], record.get("individualName")),
        settlement_date=settlement_date, same_day=same_day, pending_credits=pending, now=now)

    oid = ObjectId()
    payment = mapping.build_inbound_payment(
        record, batch, file_doc, delivery, payment_oid=oid, now=now, receiver=receiver)
    trace = None if decision["cause"] == rdfi.ON_US_ENTRY else record["traceNumber"]
    execution = ex.ach_inbound_entry_execution(payment=payment, now=now, trace_number=trace)

    def callback(session):
        lifecycle.insert_payment(service.payments, payment, session=session)
        lifecycle.advance(
            service.payments, oid, lifecycle.RECEIVED, actor=ACTOR, from_state=lifecycle.DRAFT,
            reason=f"ACH entry {record['traceNumber']} received in file {file_doc['achFileId']}",
            session=session, at=now)
        ach_entry_store.insert(db, execution, session=session)
        _apply(service, payment, decision, file_doc, record, now, session)

    with db.client.start_session() as session:
        session.with_transaction(callback)
    posts = decision["outcome"] in rdfi.POSTS
    _ensure_position(db, payment, record["amountCents"], not posts, now, file_doc["achFileId"])
    return ("queued" if posts else "held"), payment["paymentId"], decision["cause"], False


def _apply(service, payment, decision, file_doc, record, now, session) -> None:
    """Write the decision: checks, lifecycle, execution status and, for a hold, the exception."""
    db, payments, oid = service.db, service.payments, payment["_id"]
    posts = decision["outcome"] in rdfi.POSTS
    stage = (SOURCE_STAGE_ACH_RECEIVE if decision["cause"] in _UNVALIDATED - {rdfi.NO_ACCOUNT}
             else SOURCE_STAGE_ACH_VALIDATE if decision["cause"] == rdfi.NO_ACCOUNT
             else SOURCE_STAGE_ACH_DECIDE)
    if decision["checks"]:
        checks.append_checks(payments, oid, [
            checks.check(stage, row["name"], row["result"], mode=checks.SYNC, detail=row["detail"],
                         actor=ACTOR, at=now) for row in decision["checks"]], session=session)
    if decision["cause"] not in _UNVALIDATED:
        for state, reason in ((lifecycle.VALIDATED, "Receiver account resolved"),
                              (lifecycle.ENRICHED, "Account restrictions and originator screened"),
                              (lifecycle.FINAL_VALIDATED, "Posting decision recorded")):
            lifecycle.advance(payments, oid, state, actor=ACTOR, reason=reason,
                              session=session, at=now)

    summary = {key: decision[key] for key in ("outcome", "cause", "proposedReturnCode", "returnDeadline")}
    if posts:
        details = {"decision": summary, **({"nocPending": decision["nocPending"]}
                                           if decision["nocPending"] else {})}
        ach_entry_store.advance(db, payment["paymentId"], ex.RECEIVED_STATUS, ex.QUEUED, now=now,
                                session=session, inbound=True, details=details)
        return
    ach_entry_store.advance(db, payment["paymentId"], ex.RECEIVED_STATUS, ex.HELD, now=now,
                            session=session, inbound=True,
                            details={"decision": summary, "heldCause": decision["cause"]})
    open_hold(service, payment, decision, file_doc["achFileId"], record["traceNumber"], stage, session)


def open_hold(service, payment: dict, decision: dict, ach_file_id: str, trace: str, stage: str,
              session=None) -> dict:
    """Open the exception for a held entry: a UTA when no account matched, else `ACH_INBOUND_HELD`.
    Also the writer of a hold found at settlement (stage `6 post`)."""
    detail = {"achFileId": ach_file_id, "originalTraceNumber": trace, "traceNumber": trace,
              "cause": decision["cause"], "discrepancyReason": decision["reason"],
              "discrepancyAmount": payment["amount"], "returnCode": None, "duplicateOf": None,
              "expectedAmount": None, "actualAmount": None, "currency": payment["currency"],
              "returnDeadline": decision["returnDeadline"],
              "proposedReturnCode": decision["proposedReturnCode"], "evidence": decision["evidence"]}
    if decision["cause"] == rdfi.NO_ACCOUNT:
        claimed = {"name": (payment["creditor"] if payment["achDetails"]["direction"] == "CREDIT"
                            else payment["debtor"]).get("name"),
                   "accountNo": payment["achDetails"]["receiver"]["accountNumber"]}
        ctx = SimpleNamespace(
            payment_id=payment["paymentId"], collections=service._collections(), payment_doc=payment,
            claimed_creditor=claimed, instructed_amount=payment["amount"],
            instructed_currency=payment["currency"])
        return uta.record(ctx, reason=decision["reason"], stage=stage, session=session,
                          service=SERVICE_TRANSACTIONS,
                          detail_extra={key: detail[key] for key in (
                              "achFileId", "originalTraceNumber", "cause", "returnDeadline",
                              "proposedReturnCode", "evidence")})
    return record_exception(
        service._collections(), payment, CATEGORY_ACH_INBOUND_HELD, detail,
        source={"stage": stage, "service": SERVICE_TRANSACTIONS}, session=session)


def pending_credits(db, account_id: str) -> list[dict]:
    """Unsettled incoming credits to this account, queued or held: the funds evidence of a debit that
    is short. Read through the PENDING inbound positions (a small, indexed set) and then by
    `paymentId`, never by a scan of `payments`, which is shared with other demos."""
    ids = [payment_id for position in db["settlementPositions"].find(
        {"rail": ach_position.RAIL, "flow": ach_position.INBOUND, "direction": mapping.CREDIT,
         "settlementStatus": ach_position.PENDING}) for payment_id in position["paymentIds"]]
    if not ids:
        return []
    return [{"paymentId": p["paymentId"], "amountCents": _cents(p["amount"]),
             "window": p["achDetails"]["window"], "settlementDate": p["achDetails"]["settlementDate"]}
            for p in db["payments"].find({
                "paymentId": {"$in": ids}, "creditor.accountId": account_id,
                "lifecycle.currentState": lifecycle.FINAL_VALIDATED})]


# --- the window's inbound net position ---------------------------------------------------------

def _ensure_position(db, payment: dict, cents: int, held: bool, now: datetime,
                     ach_file_id: str) -> None:
    """Add the payment to its window's inbound position, once, and the file that delivered it (a
    retransmission delivers entries already counted). The position is keyed
    `(INBOUND, window, direction, valueDate)`; `paymentIds` membership makes this idempotent and the
    unique index makes it race-safe: a lost insert race retries as an update."""
    ach = payment["achDetails"]
    positions = db["settlementPositions"]
    key = ach_position.position_key(window=ach["window"], direction=ach["direction"],
                                    value_date=ach["settlementDate"], flow=ach_position.INBOUND)
    for _ in range(2):
        if positions.find_one({**key, "paymentIds": payment["paymentId"]}) is not None:
            positions.update_one(key, {"$addToSet": {"achFileIds": ach_file_id}})
            return
        grown = positions.update_one(
            {**key, "paymentIds": {"$ne": payment["paymentId"]}},
            {"$push": {"paymentIds": payment["paymentId"]},
             "$addToSet": {"achFileIds": ach_file_id},
             "$inc": {"entryCount": 1, "expectedAmountCents": cents,
                      "heldAmountCents": cents if held else 0},
             "$set": {"updatedAt": now}})
        if grown.modified_count:
            return
        row = {"paymentId": payment["paymentId"], "direction": ach["direction"],
               "amountCents": cents, "achFileId": ach["achFileId"], "held": held}
        try:
            positions.insert_one(ach_position.net_positions(
                [row], window=ach["window"], value_date=date.fromisoformat(ach["settlementDate"]),
                now=now, flow=ach_position.INBOUND)[0])
            return
        except DuplicateKeyError:
            continue                                  # another writer created it: update it
    raise RuntimeError(f"could not add {payment['paymentId']} to its inbound position")


# --- a retransmission closes the incomplete file ---------------------------------------------

def _close_retransmitted(service, file_doc: dict, summary: dict, now: datetime) -> None:
    """When this file retransmits an incomplete one and ties out (no problems), the original's
    `ACH_FILE_INCOMPLETE` auto-resolves `RETRANSMISSION_RECEIVED` and the original file is
    PROCESSED. A retransmission that is itself incomplete closes nothing."""
    original_id = file_doc.get("retransmissionOf")
    if not original_id or file_doc.get("problems"):
        return
    db = service.db

    def callback(session):
        db["exceptions"].update_one(
            {"paymentId": original_id, "category": CATEGORY_ACH_FILE_INCOMPLETE,
             "status": STATUS_OPEN},
            {"$set": {"status": STATUS_RESOLVED, "updatedAt": now, "resolution": {
                "action": ACTION_RETRANSMISSION_RECEIVED, "by": ACTOR, "at": now,
                "note": f"File {file_doc['achFileId']} was received complete and ties out."}}},
            session=session)
        db[files.ACH_FILES].update_one(
            {"achFileId": original_id, "status": files.RECEIVED},
            {"$set": files.advance_file(files.RECEIVED, files.PROCESSED, now=now)}, session=session)

    try:
        with db.client.start_session() as session:
            session.with_transaction(callback)
    except Exception:
        logger.exception("closing the incomplete file %s failed", original_id)
        summary["failed"].append({"cause": "ERROR", "ref": original_id})


def _cents(major) -> int:
    return int(round(float(major) * 100))
