"""`achFiles` and the raw-file record in `canonicalJsonStorage` (ACH-DR-2). Pure: no DB, no clock.

An `achFiles` document is the file's ledger entry: window, status, control totals, an embedded
batch summary, and a reference to the raw NACHA text. The text itself lives in
`canonicalJsonStorage` as a message with `purpose` ACH_FILE, like every other raw message.
Content is insert-only; `status` is the only field that moves (`advance_file`).

`fileHash` (SHA-256 of the text) is the idempotency key: a file delivered twice collides on the
unique index instead of posting twice.
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from typing import Optional

from bson import ObjectId

from shared.refs import derive_ref

ACH_FILES = "achFiles"

OUTBOUND, INBOUND = "OUTBOUND", "INBOUND"

RECEIVED = "RECEIVED"            # an inbound file, stored and not yet applied
PROCESSED = "PROCESSED"          # an inbound file whose items have all been applied or held
BUILT = "BUILT"
TRANSMITTED = "TRANSMITTED"
ACKNOWLEDGED = "ACKNOWLEDGED"
SETTLED = "SETTLED"
REJECTED = "REJECTED"

_TRANSITIONS = {
    BUILT: {TRANSMITTED, REJECTED},
    TRANSMITTED: {ACKNOWLEDGED, REJECTED},
    ACKNOWLEDGED: {SETTLED, REJECTED},
    RECEIVED: {PROCESSED, REJECTED},
}

ACH_FILE_PURPOSE = "ACH_FILE"
# A return file Leafy sends as the RDFI (`achFiles.kind` RETURN); its raw text sits under its own purpose.
KIND_RETURN = "RETURN"
ACH_RETURN_FILE_OUT_PURPOSE = "ACH_RETURN_FILE_OUT"
# A NOC file Leafy sends as the RDFI (`achFiles.kind` NOC), likewise.
KIND_NOC = "NOC"
ACH_NOC_FILE_OUT_PURPOSE = "ACH_NOC_FILE_OUT"
MESSAGE_STANDARD = "NACHA"
MESSAGE_FORMAT = "NACHA-94"
SOURCE_SYSTEM = "leafy-bank-payments-service"


def file_hash(text: str) -> str:
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def ach_file(*, parsed: dict, text: str, direction: str, window: Optional[str],
             settlement_date: Optional[date],
             payment_ids_by_trace: dict[str, str], raw_file_ref: Optional[str],
             now: datetime, oid: Optional[ObjectId] = None, kind: Optional[str] = None) -> dict:
    """An `achFiles` document from a parsed file (the writer's `parsed` or the parser's result).

    `payment_ids_by_trace` maps a trace number to its paymentId; an entry with no mapping (an
    inbound entry not yet matched) contributes no payment id. An inbound file has no window or
    settlement date of its own (the operator's batch headers leave the date blank) and starts
    RECEIVED.
    """
    oid = oid or ObjectId()
    header, control = parsed["fileHeader"], parsed["fileControl"]
    return {
        "_id": oid,
        "achFileId": derive_ref("ACHF", oid),
        "direction": direction,
        **({"kind": kind} if kind else {}),
        "status": BUILT if direction == OUTBOUND else RECEIVED,
        "window": window,
        "settlementDate": settlement_date.isoformat() if settlement_date else None,
        "fileCreationDate": header["fileCreationDate"],
        "immediateOrigin": header["immediateOrigin"].strip(),
        "immediateDestination": header["immediateDestination"].strip(),
        "controls": {
            "batchCount": control["batchCount"],
            "entryCount": control["entryAddendaCount"],
            "blockCount": control["blockCount"],
            "entryHash": control["entryHash"],
            "totalDebitCents": control["totalDebitCents"],
            "totalCreditCents": control["totalCreditCents"],
        },
        "batches": [_batch_summary(b, payment_ids_by_trace) for b in parsed["batches"]],
        "rawFileRef": raw_file_ref,
        "fileHash": file_hash(text),
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


def _batch_summary(batch: dict, payment_ids_by_trace: dict[str, str]) -> dict:
    header, control = batch["header"], batch["control"]
    return {
        "batchNumber": header["batchNumber"],
        "secCode": header["standardEntryClass"],
        "companyId": header["companyIdentification"],
        "entryDescription": header["companyEntryDescription"],
        "entryCount": len(batch["entries"]),
        "debitCents": control["totalDebitCents"],
        "creditCents": control["totalCreditCents"],
        "paymentIds": [payment_ids_by_trace[e["traceNumber"]] for e in batch["entries"]
                       if e["traceNumber"] in payment_ids_by_trace],
    }


def advance_file(current_status: str, new_status: str, *, now: datetime) -> dict:
    """The one `$set` that moves a file's status. ValueError for a transition not allowed."""
    if new_status not in _TRANSITIONS.get(current_status, set()):
        raise ValueError(f"ACH file cannot move from {current_status} to {new_status}")
    return {"status": new_status, f"{new_status.lower()}At": now}


def raw_file_message(*, text: str, ach_file_id: str, direction: str, now: datetime,
                     parsed: Optional[dict] = None, oid: Optional[ObjectId] = None,
                     purpose: str = ACH_FILE_PURPOSE) -> dict:
    """The raw NACHA text as a `canonicalJsonStorage` message, with its parsed JSON (the PDF:
    "stored with their parsed JSON"). No `paymentId`: a file carries many payments.
    Insert-only, like every message record."""
    oid = oid or ObjectId()
    return {
        "_id": oid,
        "paymentMessageId": derive_ref("PM", oid),
        "achFileId": ach_file_id,
        "direction": direction,
        "purpose": purpose,
        "messageStandard": MESSAGE_STANDARD,
        "messageFormat": MESSAGE_FORMAT,
        "rawText": text,
        "parsed": parsed,
        "fileHash": file_hash(text),
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


ACH_REJECT_NOTICE_PURPOSE = "ACH_REJECT_NOTICE"


def reject_notice_message(*, ach_file_id: str, payment_id: str, trace_number: str,
                          reason_code: str, reason_text: str, now: datetime,
                          oid: Optional[ObjectId] = None) -> dict:
    """The operator's entry reject notice as an INBOUND `canonicalJsonStorage` message. The code
    is a simulated operator code, not a NACHA R-code. Insert-only."""
    oid = oid or ObjectId()
    return {
        "_id": oid,
        "paymentMessageId": derive_ref("PM", oid),
        "achFileId": ach_file_id,
        "paymentId": payment_id,
        "direction": INBOUND,
        "purpose": ACH_REJECT_NOTICE_PURPOSE,
        "messageStandard": MESSAGE_STANDARD,
        "notice": {"traceNumber": trace_number, "reasonCode": reason_code,
                   "reasonText": reason_text},
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }
