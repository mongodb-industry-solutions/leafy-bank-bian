"""Store an inbound NACHA file once: the shared front door for return files, NOC files and (phase
6) incoming payment files.

"An inbound file is ingested once" (Dec 3, guardrails). The file's SHA-256 is the key: a second
delivery of the same bytes returns the stored document and changes nothing (`duplicate`). A file
that does not tie out (control totals, structure, a held-out entry) is stored REJECTED with its
problems and a paymentless `ACH_FILE_REJECTED` exception, and none of its items is applied. Items
are applied by the caller, from the parsed JSON this module returns, never from simulator objects.

Raw text and parsed JSON go to `canonicalJsonStorage` and the `achFiles` document is inserted in
one transaction, so a file is never half stored. A file with no readable header or control record
is refused outright (`InboundFileError`) and stores nothing.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from contexts.payment_rail.domain import ach_file_documents as files, nacha_records as rec
from contexts.payment_rail.domain.nacha_parser import parse
from process.exceptions import (
    CATEGORY_ACH_FILE_REJECTED, SERVICE_TRANSACTIONS, SOURCE_STAGE_EXECUTE, SUBJECT_ACH_FILE,
    record_exception,
)
from shared.refs import derive_ref

logger = logging.getLogger(__name__)

CANONICAL_STORAGE = "canonicalJsonStorage"


class InboundFileError(ValueError):
    """The text is not a NACHA file Leafy can store."""


def store_inbound_file(service, text: str, *, now: Optional[datetime] = None) -> dict:
    """Store `text`. Returns `{"file": <achFiles doc>, "parsed": <parser result or None>,
    "duplicate": bool, "problems": [..]}`. `parsed` is None for a duplicate: nothing to apply."""
    db = service.db
    now = now or datetime.now(timezone.utc)
    try:
        digest = files.file_hash(text)
    except UnicodeEncodeError as exc:
        raise InboundFileError("The file is not ASCII text.") from exc
    existing = _stored(db, digest)
    if existing is not None:
        return _duplicate(db, existing)

    parsed = parse(text)
    if parsed["fileHeader"] is None or parsed["fileControl"] is None:
        reasons = "; ".join(e["reason"] for e in parsed["structuralErrors"]) or "no records"
        raise InboundFileError(f"Not a readable NACHA file: {reasons}.")
    problems = _problems(parsed)

    file_oid, message_oid = ObjectId(), ObjectId()
    doc = files.ach_file(
        parsed=parsed, text=text, direction=files.INBOUND, window=None, settlement_date=None,
        payment_ids_by_trace={}, raw_file_ref=derive_ref("PM", message_oid), now=now, oid=file_oid)
    doc["contents"] = _contents(parsed)
    if problems:
        doc["status"] = files.REJECTED
        doc["problems"] = problems

    def callback(session):
        db[CANONICAL_STORAGE].insert_one(files.raw_file_message(
            text=text, ach_file_id=doc["achFileId"], direction=files.INBOUND, now=now,
            parsed=parsed, oid=message_oid), session=session)
        db[files.ACH_FILES].insert_one(doc, session=session)

    try:
        with db.client.start_session() as session:
            session.with_transaction(callback)
    except DuplicateKeyError:
        # Two deliveries raced; the unique `fileHash` index decided which one stored the file.
        return _duplicate(db, _stored(db, digest))

    if problems:
        _file_exception(service, doc, problems)
    return {"file": doc, "parsed": parsed, "duplicate": False, "resume": False, "problems": problems}


def _duplicate(db, file_doc: dict) -> dict:
    stored = {"file": file_doc, "parsed": None, "duplicate": True, "resume": False, "problems": []}
    if file_doc["status"] != files.RECEIVED:
        return stored
    raw = db[CANONICAL_STORAGE].find_one({"achFileId": file_doc["achFileId"],
                                          "direction": files.INBOUND})
    if raw is None or not raw.get("rawText"):
        return stored
    return {**stored, "parsed": parse(raw["rawText"]), "resume": True}


def _stored(db, digest: str) -> Optional[dict]:
    return db[files.ACH_FILES].find_one({"direction": files.INBOUND, "fileHash": digest})


def _problems(parsed: dict) -> list[dict]:
    return [
        *({"kind": "STRUCTURE", "line": e["line"], "reason": e["reason"]}
          for e in parsed["structuralErrors"]),
        *({"kind": "CONTROL", **d} for d in parsed["controlDiscrepancies"]),
        *({"kind": "MALFORMED_ENTRY", "line": m["line"], "reason": m["reason"]}
          for m in parsed["malformed"]),
    ]


def _contents(parsed: dict) -> dict:
    """How many returns, NOCs and plain entries the file carries, for the file list and the
    processors' routing."""
    counts = {"returns": 0, "nocs": 0, "entries": 0}
    for batch in parsed["batches"]:
        for entry in batch["entries"]:
            kinds = {a.get("addendaTypeCode") for a in entry["addenda"]}
            if rec.ADDENDA_TYPE_RETURN in kinds:
                counts["returns"] += 1
            elif rec.ADDENDA_TYPE_NOC in kinds:
                counts["nocs"] += 1
            else:
                counts["entries"] += 1
    return counts


def _file_exception(service, doc: dict, problems: list[dict]) -> None:
    record_exception(
        service._collections(), {"paymentId": doc["achFileId"]}, CATEGORY_ACH_FILE_REJECTED,
        detail={"achFileId": doc["achFileId"],
                "discrepancyReason": f"Inbound file refused: {len(problems)} problem(s), "
                                     f"first: {problems[0]['reason'] if 'reason' in problems[0] else problems[0]['field']}",
                "discrepancyAmount": None, "returnCode": None, "duplicateOf": None,
                "expectedAmount": None, "actualAmount": None},
        source={"stage": SOURCE_STAGE_EXECUTE, "service": SERVICE_TRANSACTIONS},
        subject_ref={"kind": SUBJECT_ACH_FILE, "achFileId": doc["achFileId"]},
    )
