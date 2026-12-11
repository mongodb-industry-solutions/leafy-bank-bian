"""Receive an inbound ACH file and apply what it carries; and drive the simulated operator for the
demo (returns and NOCs).

`receive` is the one entry point for an inbound file's text: store it once (`ach_inbound_files`),
then apply its returns (`ach_returns`), NOCs (`ach_noc`) and payment entries (`ach_inbound_entries`),
then mark it PROCESSED once no item failed. A payment file carries the operator's delivery envelope
(`window`, `settlementDate`). A file stored with an explained gap (`problems`, an open
`ACH_FILE_INCOMPLETE`) stays RECEIVED until its retransmission ties out. A duplicate of a finished file and a refused file apply nothing; a duplicate of a file still
RECEIVED (a run that crashed or had a failed item) applies what is left, each item being idempotent. The simulation helpers build the operator's file from
the original entries the caller names (by payment id, or by a trace number Leafy never issued, the
orphan) and feed it through `receive`, so the demo exercises the same path a real file would.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from contexts.payment_rail.application import (
    ach_entry_store, ach_inbound_entries, ach_inbound_files, ach_noc, ach_returns,
)
from contexts.payment_rail.domain import (
    ach_file_documents as files, ach_return_reasons as reasons,
)
from contexts.payment_rail.ports.ach_gateway import AchNocItem, AchReturnItem
from shared import business_clock

# Details an orphan item needs when it names no entry of ours.
_ORPHAN_DEFAULTS = {"original_transaction_code": "22", "sec_code": "PPD",
                    "receiving_routing_number": "111222337", "account_number": "000000000",
                    "company_id": "0000000000", "company_name": "UNKNOWN"}


def receive(service, text: str, *, now: Optional[datetime] = None,
            delivery: Optional[dict] = None) -> dict:
    """`delivery` is the operator's envelope for a payment file, `{window, settlementDate}`; a
    return or NOC file needs none."""
    now = now or datetime.now(timezone.utc)
    stored = ach_inbound_files.store_inbound_file(service, text, now=now, delivery=delivery)
    file_doc = stored["file"]
    base = {"achFileId": file_doc["achFileId"], "duplicate": stored["duplicate"],
            "status": file_doc["status"], "problems": stored["problems"]}
    if stored["parsed"] is None or file_doc["status"] == files.REJECTED:
        return {**base, "returns": None, "nocs": None, "entries": None}
    returns = ach_returns.process_returns(service, file_doc, stored["parsed"], now=now)
    nocs = ach_noc.process_nocs(service, file_doc, stored["parsed"], now=now)
    entries = ach_inbound_entries.process_entries(
        service, stored["parsed"], file_doc, delivery, now)
    result = {**base, "returns": returns, "nocs": nocs, "entries": entries}
    if returns["failed"] or nocs["failed"] or entries["failed"] or file_doc.get("problems"):
        return {**result, "status": files.RECEIVED}
    _mark_processed(service.db, file_doc, now)
    return {**result, "status": files.PROCESSED}


def _mark_processed(db, file_doc: dict, now: datetime) -> None:
    db[files.ACH_FILES].update_one(
        {"achFileId": file_doc["achFileId"], "status": files.RECEIVED},
        {"$set": files.advance_file(files.RECEIVED, files.PROCESSED, now=now)})


def simulate_returns(service, items: list[dict], *, as_of: Optional[datetime] = None) -> dict:
    """The operator returns each named entry. An item is `{paymentId | traceNumber, code,
    amountCents?}`; a `traceNumber` Leafy never issued becomes an orphan return."""
    now = as_of or datetime.now(timezone.utc)
    built = [_return_item(service.db, item) for item in items]
    text = service.ach_gateway.return_file(built, now_et=business_clock.to_et(now))
    return receive(service, text, now=now)


def simulate_nocs(service, items: list[dict], *, as_of: Optional[datetime] = None) -> dict:
    """The operator notifies a change for each named entry: `{paymentId | traceNumber, code,
    corrected}` where `corrected` holds `accountNumber`, `routingNumber` and or `transactionCode`."""
    now = as_of or datetime.now(timezone.utc)
    built = [_noc_item(service.db, item) for item in items]
    text = service.ach_gateway.noc_file(built, now_et=business_clock.to_et(now))
    return receive(service, text, now=now)


def _original(db, item: dict) -> tuple[Optional[dict], Optional[dict], str]:
    """(entry execution, payment, trace number) for an item, any of which may be None."""
    if item.get("paymentId"):
        entry = ach_entry_store.find(db, item["paymentId"])
        if entry is None or not entry.get("traceNumber"):
            raise ValueError(f"Payment {item['paymentId']} has no originated ACH entry to name.")
        return entry, db["payments"].find_one({"paymentId": item["paymentId"]}), entry["traceNumber"]
    trace = item.get("traceNumber")
    if not trace:
        raise ValueError("Each item needs a paymentId or a traceNumber.")
    entry = ach_entry_store.find_by_trace(db, trace)
    payment = db["payments"].find_one({"paymentId": entry["paymentId"]}) if entry else None
    return entry, payment, trace


def _details(entry: Optional[dict], payment: Optional[dict], item: dict) -> dict:
    if entry is None or payment is None:
        return {**_ORPHAN_DEFAULTS, **({"receiving_routing_number": item["routingNumber"]}
                                      if item.get("routingNumber") else {})}
    ach = payment["achDetails"]
    receiver = ach["receiver"]
    return {"original_transaction_code": entry["transactionCode"], "sec_code": entry["secCode"],
            "receiving_routing_number": receiver["routingNumber"],
            "account_number": receiver["accountNumber"],
            "individual_name": receiver.get("name") or "",
            "individual_id": receiver.get("individualId") or "",
            "company_name": ach.get("companyName") or "", "company_id": ach["companyId"]}


def _return_item(db, item: dict) -> AchReturnItem:
    entry, payment, trace = _original(db, item)
    amount = item.get("amountCents")
    if amount is None:
        if entry is None:
            raise ValueError("An item naming an unknown trace number needs amountCents.")
        amount = entry["amountCents"]
    return AchReturnItem(original_trace_number=trace, return_code=item["code"],
                         amount_cents=amount, **_details(entry, payment, item))


def _noc_item(db, item: dict) -> AchNocItem:
    entry, payment, trace = _original(db, item)
    code = item["code"]
    corrected = item.get("corrected") or {}
    reasons.format_corrected_data(code, corrected)          # refuse a malformed correction up front
    return AchNocItem(original_trace_number=trace, change_code=code, corrected=corrected,
                      **_details(entry, payment, item))

