"""The NOC Leafy sends as the RDFI (stage 5/9): C05, the corrected transaction code.

Decision-table row 8 applies an entry whose transaction code disagrees with the account's type (a 22
to a savings account) and flags it `nocPending` on the entry execution. Once the entry has POSTED,
`send_noc` tells the originator's bank the code to use next time. No approval: no funds move
(plan 6 decision 14). C05 only; the demo data can detect a wrong code, not a former account.

What it does, in order: skip when this trace already has a NOC (`RDFI-NOC-<trace>`); reserve a
Leafy-prefixed trace number (`ach_trace_sequence`, the sequence outbound entries and returns use, so
the global trace index cannot collide); write the zero-dollar entry with addenda 98 (Leafy as sender);
transmit; then ONE transaction: the raw file (`ACH_NOC_FILE_OUT`), the `achFiles` OUTBOUND kind NOC
document, the `nacha.noc` OUTBOUND execution and the payment check `ach_noc_sent` carrying the
`noc_deadlines` dates. The payment's status, amount and posting are never touched; the check is the
only change to it.

Failure never reaches the entry's posting: the caller (`ach_inbound_settlement`) runs this after the
posting transaction has committed. `send_noc` records a failure instead of raising: it logs and writes
an `ach_noc_sent` FAIL check, and returns None. The execution keeps `nocPending`, so a re-run of the
settlement retries (`pending_noc`); the unique `inboundKey` keeps the retry, or a race between two
runs, from sending twice. As in 6.8, a race lost in the transaction leaves one transmitted file with
no record.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from contexts.payment_order_initiation.domain import checks
from contexts.payment_orchestration.domain import ach_windows
from contexts.payment_rail.application import ach_entry_store, ach_trace_sequence
from contexts.payment_rail.domain import (
    ach_config, ach_file_documents as files, ach_return_reasons as reasons,
    execution_documents as ex,
)
from contexts.payment_rail.ports.ach_gateway import AchNocItem
from shared import business_clock
from shared.refs import derive_ref

logger = logging.getLogger(__name__)

ACTOR = "ach-settlement-service"
STAGE = "9 exceptions"
CHECK_NAME = "ach_noc_sent"


def pending_noc(db, execution: Optional[dict]) -> bool:
    """True when the entry's execution flagged a NOC and none has been recorded for its trace."""
    if not execution or not execution.get("nocPending"):
        return False
    return ach_entry_store.find_by_inbound_key(
        db, ex.rdfi_noc_key(execution["traceNumber"])) is None


def send_noc(service, payment: dict, execution: dict, *, now: Optional[datetime] = None,
             config: ach_config.AchConfig = ach_config.DEFAULT_CONFIG) -> Optional[dict]:
    """Send the C05 for a posted entry. Returns a summary, or None when a NOC already exists for the
    trace or the send failed (the failure is recorded, never raised)."""
    db = service.db
    now = now or datetime.now(timezone.utc)
    ach = payment["achDetails"]
    pending = execution["nocPending"]
    key = ex.rdfi_noc_key(ach["traceNumber"])
    if ach_entry_store.find_by_inbound_key(db, key) is not None:
        return None
    try:
        return _send(service, payment, execution, pending, now, config)
    except DuplicateKeyError:
        logger.info("ach rdfi noc: %s was sent by another run; skipping", key)
        return None
    except Exception as error:
        logger.exception("ach rdfi noc: %s failed", key)
        _record_failure(service, payment, error, now)
        return None


def _send(service, payment: dict, execution: dict, pending: dict, now: datetime,
          config: ach_config.AchConfig) -> dict:
    db = service.db
    ach = payment["achDetails"]
    now_et = business_clock.to_et(now)
    corrected = {"transactionCode": pending["correctedTransactionCode"]}
    first = ach_trace_sequence.reserve(
        db, odfi_id=config.odfi_id, business_date=now_et.date(), count=1)
    written = service.ach_gateway.rdfi_noc_file(
        [_item(ach, pending, corrected, payment)], now_et=now_et, first_sequence=first)
    ack = service.ach_gateway.transmit(written["text"], ach_file_id=f"NOC-{ach['traceNumber']}")
    if not ack.accepted:
        raise RuntimeError(f"The operator refused the NOC file: {ack.reason}")

    trace = written["parsed"]["batches"][0]["entries"][0]["traceNumber"]
    file_oid, message_oid = ObjectId(), ObjectId()
    ach_file_id = derive_ref("ACHF", file_oid)
    settled = date.fromisoformat(ach["settlementDate"])
    deadlines = ach_windows.noc_deadlines(settled)
    notice_by, update_by = (deadlines[k].isoformat() for k in ("passToOriginatorBy",
                                                               "originatorUpdateBy"))
    file_doc = files.ach_file(
        parsed=written["parsed"], text=written["text"], direction=files.OUTBOUND, window=None,
        settlement_date=None, payment_ids_by_trace={trace: payment["paymentId"]},
        raw_file_ref=derive_ref("PM", message_oid), now=now, oid=file_oid, kind=files.KIND_NOC)
    file_doc.update(status=files.ACKNOWLEDGED, transmittedAt=now, acknowledgedAt=now)
    doc = ex.ach_rdfi_noc_execution(
        payment=payment, entry_execution=execution, ach_file_id=ach_file_id, trace_number=trace,
        change_code=pending["changeCode"], change_text=reasons.change_text(pending["changeCode"]),
        corrected=corrected, notice_by=notice_by, update_by=update_by, file_ref=ack.file_ref,
        now=now)

    def callback(session):
        db["canonicalJsonStorage"].insert_one(files.raw_file_message(
            text=written["text"], ach_file_id=ach_file_id, direction=files.OUTBOUND, now=now,
            parsed=written["parsed"], oid=message_oid, purpose=files.ACH_NOC_FILE_OUT_PURPOSE),
            session=session)
        db[files.ACH_FILES].insert_one(file_doc, session=session)
        ach_entry_store.insert(db, doc, session=session)
        checks.append_checks(service.payments, payment["_id"], [checks.check(
            STAGE, CHECK_NAME, checks.PASS, mode=checks.SYNC, actor=ACTOR, at=now,
            detail=f"Sent NOC {pending['changeCode']} ({reasons.change_text(pending['changeCode'])}) "
                   f"for entry {ach['traceNumber']}: use transaction code "
                   f"{pending['correctedTransactionCode']} instead of "
                   f"{pending['originalTransactionCode']}. NOC entry {trace} in file {ach_file_id}. "
                   f"Pass to the originator by {notice_by}; originator updates by {update_by}. "
                   "No funds move; the entry is unchanged.")], session=session)

    with db.client.start_session() as session:
        session.with_transaction(callback)
    logger.info("ach rdfi noc %s sent for %s (trace %s)", pending["changeCode"],
                payment["paymentId"], trace)
    return {"paymentId": payment["paymentId"], "changeCode": pending["changeCode"],
            "achFileId": ach_file_id, "nocTraceNumber": trace,
            "originalTraceNumber": ach["traceNumber"], "correctedData": corrected,
            "noticeToOriginatorBy": notice_by, "originatorUpdateBy": update_by}


def _item(ach: dict, pending: dict, corrected: dict, payment: dict) -> AchNocItem:
    return AchNocItem(
        original_trace_number=ach["traceNumber"], change_code=pending["changeCode"],
        corrected=corrected, original_transaction_code=ach["transactionCode"],
        sec_code=ach["secCode"], receiving_routing_number=ach["receiver"]["routingNumber"],
        account_number=ach["receiver"]["accountNumber"],
        individual_name=(ach["originator"].get("individualName") or ""),
        company_name=ach["originator"].get("companyName") or "", company_id=ach["companyId"])


def _record_failure(service, payment: dict, error: Exception, now: datetime) -> None:
    """Best effort: a failure to record the failure is only logged."""
    try:
        checks.append_checks(service.payments, payment["_id"], [checks.check(
            STAGE, CHECK_NAME, checks.FAIL, mode=checks.SYNC, actor=ACTOR, at=now,
            detail=f"The NOC for entry {payment['achDetails']['traceNumber']} was not sent: {error}. "
                   "The entry posted normally; a settlement re-run retries the NOC.")])
    except Exception:
        logger.exception("ach rdfi noc: could not record the failure for %s", payment["paymentId"])
