"""Group queued ACH entries into batches and shape the `nacha_writer` input. Pure: stdlib only.

Entries that share (SEC code, company ID, company entry description, effective date, direction) go
in one batch (Dec 3 requirements, stage 5). Direction is part of the key so a credit and a debit
never share a batch (service class 220 vs 225, as in the PDF's sample file). An entry is never split
or relabelled. Order is
deterministic: batches in key order, entries by payment id, so the same queue gives the same
bytes. Trace numbers are assigned here, in file order, from a sequence block the caller has
already reserved (`first_sequence`); persistence of that counter is the caller's.
"""

from __future__ import annotations

from datetime import datetime

from . import ach_config
from .ach_validation import build_trace_number

_KEY = ("secCode", "companyId", "entryDescription", "effectiveEntryDate")


def _key(entry: dict) -> tuple:
    return (*(entry[name] for name in _KEY), entry.get("direction") or "CREDIT")


def group_entries(entries: list[dict]) -> list[list[dict]]:
    """Batches of compatible entries, each sorted by payment id; batches sorted by key."""
    grouped: dict[tuple, list[dict]] = {}
    for entry in entries:
        grouped.setdefault(_key(entry), []).append(entry)
    return [sorted(grouped[key], key=lambda e: e["paymentId"]) for key in sorted(grouped)]


def queue_entry(payment: dict) -> dict:
    """The flat batching view of one queued payment."""
    ach = payment.get("achDetails") or {}
    return {
        "paymentId": payment["paymentId"], "direction": ach.get("direction") or "CREDIT",
        "secCode": ach["secCode"], "companyId": ach["companyId"],
        "companyName": ach.get("companyName") or "", "entryDescription": ach["entryDescription"],
        "effectiveEntryDate": ach["effectiveEntryDate"], "transactionCode": ach["transactionCode"],
        "receiver": ach["receiver"], "addenda": ach.get("addenda"),
        "amountCents": int(round(float(payment["amount"]) * 100)),
    }


def build_file(entries: list[dict], *, now_et: datetime, first_sequence: int,
               config: ach_config.AchConfig = ach_config.DEFAULT_CONFIG,
               exclude: frozenset = frozenset()) -> dict:
    """The writer input for `entries`, plus the links back to payments.

    Trace numbers and batch numbers are assigned over ALL `entries`; those in `exclude` are then
    left out (an entry another run claimed first), so the numbers already stored on the entries
    this run did claim stay valid. Gaps in either numbering are legal.

    Returns `{"file": <nacha_writer input>, "byTrace": {trace: paymentId},
    "placement": {paymentId: {"traceNumber", "batchNumber"}}}`.
    """
    sequence = first_sequence
    by_trace: dict[str, str] = {}
    placement: dict[str, dict] = {}
    batches = []
    for batch_number, group in enumerate(group_entries(entries), start=1):
        head = group[0]
        written = []
        for entry in group:
            trace = build_trace_number(config.odfi_id, sequence)
            sequence += 1
            by_trace[trace] = entry["paymentId"]
            placement[entry["paymentId"]] = {"traceNumber": trace, "batchNumber": batch_number}
            receiver = entry["receiver"]
            routing = str(receiver["routingNumber"])
            item = {
                "transactionCode": entry["transactionCode"],
                "receivingDfiId": routing[:8], "checkDigit": routing[8],
                "dfiAccountNumber": receiver["accountNumber"], "amountCents": entry["amountCents"],
                "individualIdNumber": receiver.get("individualId") or "",
                "individualName": receiver.get("name") or "", "traceNumber": trace,
            }
            if entry.get("addenda"):
                item["addenda"] = [{"paymentRelatedInformation": entry["addenda"]}]
            if entry["paymentId"] in exclude:
                del by_trace[trace], placement[entry["paymentId"]]
                continue
            written.append(item)
        if not written:
            continue
        batches.append({"header": {
            "companyName": head["companyName"], "companyIdentification": head["companyId"],
            "standardEntryClass": head["secCode"],
            "companyEntryDescription": head["entryDescription"],
            "effectiveEntryDate": head["effectiveEntryDate"].replace("-", "")[2:],
            "odfiIdentification": config.odfi_id, "batchNumber": batch_number,
        }, "entries": written})
    return {
        "file": {
            "fileHeader": {
                "immediateDestination": config.operator_routing_number,
                "immediateOrigin": config.odfi_routing_number,
                "fileCreationDate": now_et.strftime("%y%m%d"),
                "fileCreationTime": now_et.strftime("%H%M"),
                "immediateDestinationName": config.operator_name,
                "immediateOriginName": config.odfi_name,
            },
            "batches": batches,
        },
        "byTrace": by_trace, "placement": placement,
    }
