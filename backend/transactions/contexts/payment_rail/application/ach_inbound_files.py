"""Store an inbound NACHA file once: the shared front door for return files, NOC files and (phase
6) incoming payment files.

"An inbound file is ingested once" (Dec 3, guardrails). The file's SHA-256 is the key: a second
delivery of the same bytes returns the stored document and changes nothing (`duplicate`). A file
that does not tie out (control totals, structure, a held-out entry) is stored REJECTED with its
problems and a paymentless `ACH_FILE_REJECTED` exception, and none of its items is applied. Items
are applied by the caller, from the parsed JSON this module returns, never from simulator objects.

One exception, for a PAYMENT file only (phase 6, decision 11; A-R3): when every control gap is exactly
what the malformed entries carry (count, amount, entry hash, block count), the file is stored
RECEIVED with its `problems[]`, the rest of it is applied, and a paymentless `ACH_FILE_INCOMPLETE`
exception carries the evidence, the malformed records included (a separate row per record would
need a category and an action of its own, and the retransmission resolves the file's one row). Any
gap that is not exactly explained still rejects the whole file. The gap is never written off. A later
file with the same sender, creation date and time and different bytes, arriving while that exception
is open, is the retransmission: it is linked by `retransmissionOf`.

Raw text and parsed JSON go to `canonicalJsonStorage` and the `achFiles` document is inserted in
one transaction, so a file is never half stored. A file with no readable header or control record
is refused outright (`InboundFileError`) and stores nothing.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from contexts.payment_rail.domain import (
    ach_file_documents as files, nacha_controls as controls, nacha_records as rec,
)
from contexts.payment_rail.domain.nacha_parser import parse
from process.exceptions import (
    CATEGORY_ACH_FILE_INCOMPLETE, CATEGORY_ACH_FILE_REJECTED, SERVICE_TRANSACTIONS,
    SOURCE_STAGE_ACH_RECEIVE, SOURCE_STAGE_EXECUTE, STATUS_OPEN, SUBJECT_ACH_FILE, record_exception,
)
from shared.refs import derive_ref

logger = logging.getLogger(__name__)

CANONICAL_STORAGE = "canonicalJsonStorage"


class InboundFileError(ValueError):
    """The text is not a NACHA file Leafy can store."""


def store_inbound_file(service, text: str, *, now: Optional[datetime] = None,
                       delivery: Optional[dict] = None) -> dict:
    """Store `text`. Returns `{"file": <achFiles doc>, "parsed": <parser result or None>,
    "duplicate": bool, "problems": [..]}`. `parsed` is None for a duplicate: nothing to apply.

    `delivery` is the operator's envelope for a payment file, `{window, settlementDate}`: the file
    text carries neither (decision 13). It is stored on the `achFiles` document."""
    db = service.db
    now = now or datetime.now(timezone.utc)
    settlement_date = date.fromisoformat(delivery["settlementDate"]) if delivery else None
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
    contents = _contents(parsed)
    incomplete = _explained_gap(parsed, contents) if problems else None

    file_oid, message_oid = ObjectId(), ObjectId()
    doc = files.ach_file(
        parsed=parsed, text=text, direction=files.INBOUND,
        window=(delivery or {}).get("window"), settlement_date=settlement_date,
        payment_ids_by_trace={}, raw_file_ref=derive_ref("PM", message_oid), now=now, oid=file_oid)
    doc["fileCreationTime"] = parsed["fileHeader"]["fileCreationTime"]
    doc["contents"] = contents
    if problems:
        doc["problems"] = problems
        if incomplete is None:
            doc["status"] = files.REJECTED
    if _is_payment_file(contents):
        original = _open_incomplete_original(db, doc)
        if original is not None:
            doc["retransmissionOf"] = original["achFileId"]

    def callback(session):
        db[CANONICAL_STORAGE].insert_one(files.raw_file_message(
            text=text, ach_file_id=doc["achFileId"], direction=files.INBOUND, now=now,
            parsed=parsed, oid=message_oid), session=session)
        db[files.ACH_FILES].insert_one(doc, session=session)
        if incomplete is not None:
            _incomplete_exception(service, doc, parsed, incomplete, session)

    try:
        with db.client.start_session() as session:
            session.with_transaction(callback)
    except DuplicateKeyError:
        # Two deliveries raced; the unique `fileHash` index decided which one stored the file.
        return _duplicate(db, _stored(db, digest))

    if problems and incomplete is None:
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


def _is_payment_file(contents: dict) -> bool:
    return contents["entries"] > 0 and not contents["returns"] and not contents["nocs"]


def _explained_gap(parsed: dict, contents: dict) -> Optional[dict]:
    """The malformed entries and the control gaps they explain, when the file is a payment file and
    EVERY control discrepancy (file and batch scope) is exactly what the malformed records carry;
    None otherwise, and the file is rejected. Count and amount go through `gap_explained_by`; the
    entry hash must differ by the malformed entries' receiving bank ids, and the block count by the
    records the parsed entries leave out, so an unrelated gap in either is not swallowed."""
    malformed = parsed["malformed"]
    if parsed["structuralErrors"] or not malformed or not _is_payment_file(contents):
        return None
    by_scope: dict[str, list[dict]] = {}
    for item in parsed["controlDiscrepancies"]:
        by_scope.setdefault(item["scope"], []).append(item)
    held_by_scope: dict[str, list[dict]] = {"FILE": malformed}
    for item in malformed:
        held_by_scope.setdefault(f"BATCH {item['batchNumber']}", []).append(item)
    if set(by_scope) - set(held_by_scope):
        return None
    expected_blocks = _expected_blocks(parsed)
    for scope, held in held_by_scope.items():
        found = by_scope.get(scope, [])
        if not controls.gap_explained_by(found, held):
            return None
        for item in found:
            if item["field"] == "entryHash":
                if not _hash_explained(item, held):
                    return None
            elif item["field"] == "blockCount":
                if item["stated"] != expected_blocks:
                    return None
            elif item["field"] not in ("entryAddendaCount", "totalDebitCents", "totalCreditCents"):
                return None
    return {"malformed": malformed}


def _hash_explained(discrepancy: dict, held: list[dict]) -> bool:
    ids = [item.get("receivingDfiId") for item in held if item.get("recordType") != rec.ADDENDA]
    if any(i is None for i in ids):
        return False
    return (discrepancy["stated"] - discrepancy["computed"]) % controls.HASH_MODULUS == (
        sum(int(i) for i in ids) % controls.HASH_MODULUS)


def _expected_blocks(parsed: dict) -> int:
    """Blocks the file really holds: the parsed records plus the malformed ones the parser set aside."""
    records = 2 + sum(2 + controls.batch_controls(b["entries"])["entryAddendaCount"]
                      for b in parsed["batches"]) + len(parsed["malformed"])
    return controls.block_count(records)


def _incomplete_evidence(doc: dict, parsed: dict, incomplete: dict) -> dict:
    stated = doc["controls"]
    computed = controls.file_controls(parsed["batches"])
    held = incomplete["malformed"]
    amounts = {"totalCreditCents": 0, "totalDebitCents": 0}
    for item in held:
        if item.get("amountCents") is not None and item.get("transactionCode"):
            key = "totalCreditCents" if rec.is_credit(item["transactionCode"]) else "totalDebitCents"
            amounts[key] += item["amountCents"]
    return {
        "stated": {"entryCount": stated["entryCount"], "totalCreditCents": stated["totalCreditCents"],
                   "totalDebitCents": stated["totalDebitCents"]},
        "parsed": {"entryCount": computed["entryAddendaCount"],
                   "totalCreditCents": computed["totalCreditCents"],
                   "totalDebitCents": computed["totalDebitCents"]},
        "explainedDifference": {"entryCount": len(held), **amounts},
        "malformedEntries": [
            {key: item.get(key) for key in ("line", "rawRecord", "reason", "batchNumber",
                                            "transactionCode", "receivingDfiId", "amountCents")}
            for item in held],
    }


def _incomplete_exception(service, doc: dict, parsed: dict, incomplete: dict, session) -> None:
    evidence = _incomplete_evidence(doc, parsed, incomplete)
    stated, seen, gap = evidence["stated"], evidence["parsed"], evidence["explainedDifference"]
    stated_total = stated["totalCreditCents"] + stated["totalDebitCents"]
    parsed_total = seen["totalCreditCents"] + seen["totalDebitCents"]
    record_exception(
        service._collections(), {"paymentId": doc["achFileId"]}, CATEGORY_ACH_FILE_INCOMPLETE,
        detail={"achFileId": doc["achFileId"],
                "discrepancyReason": (
                    f"The file states {stated['entryCount']} entries and ${stated_total / 100:,.2f}; "
                    f"{seen['entryCount']} entries and ${parsed_total / 100:,.2f} parsed. The "
                    f"{gap['entryCount']} record(s) that did not parse carry exactly the "
                    f"${(stated_total - parsed_total) / 100:,.2f} difference. The rest of the file "
                    "is applied; request a retransmission."),
                "discrepancyAmount": (stated_total - parsed_total) / 100, "returnCode": None,
                "duplicateOf": None, "expectedAmount": stated_total / 100,
                "actualAmount": parsed_total / 100, "evidence": evidence},
        source={"stage": SOURCE_STAGE_ACH_RECEIVE, "service": SERVICE_TRANSACTIONS},
        subject_ref={"kind": SUBJECT_ACH_FILE, "achFileId": doc["achFileId"]}, session=session)


def _open_incomplete_original(db, doc: dict) -> Optional[dict]:
    """The stored file this one retransmits: same sender, creation date and time, other bytes, and
    an `ACH_FILE_INCOMPLETE` still open for it."""
    for candidate in db[files.ACH_FILES].find({
            "direction": files.INBOUND, "immediateOrigin": doc["immediateOrigin"],
            "fileCreationDate": doc["fileCreationDate"], "fileCreationTime": doc["fileCreationTime"]}):
        if candidate["fileHash"] != doc["fileHash"] and db["exceptions"].find_one({
                "paymentId": candidate["achFileId"], "category": CATEGORY_ACH_FILE_INCOMPLETE,
                "status": STATUS_OPEN}) is not None:
            return candidate
    return None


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
