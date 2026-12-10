"""Control totals for NACHA batches and files, and the check of stated against computed.
Pure: stdlib only, no I/O.

Code computes the arithmetic (ACH-AI-3); the reconciliation agent classifies the cause from the
discrepancies this module names. Amounts are integer cents. The entry hash is not money: it is
the sum of the 8-digit receiving bank ids, keeping only the rightmost 10 digits.

A batch is `{"header": {...}, "entries": [{..., "addenda": [...]}]}`; the entries carry the same
field names as the entry-detail layout in `nacha_records`.
"""

from __future__ import annotations

from typing import Iterable

from . import nacha_records as rec
from .nacha_format import BLOCKING_FACTOR

HASH_MODULUS = 10 ** 10


def entry_hash(receiving_dfi_ids: Iterable) -> int:
    return sum(int(i) for i in receiving_dfi_ids) % HASH_MODULUS


def batch_controls(entries: list[dict]) -> dict:
    """Computed control values for one batch's entries."""
    debit = credit = 0
    for entry in entries:
        code = str(entry["transactionCode"])
        if rec.is_credit(code):
            credit += entry["amountCents"]
        elif rec.is_debit(code):
            debit += entry["amountCents"]
        else:
            raise ValueError(f"unknown transaction code {code!r}")
    return {
        "entryAddendaCount": len(entries) + sum(len(e.get("addenda") or []) for e in entries),
        "entryHash": entry_hash(e["receivingDfiId"] for e in entries),
        "totalDebitCents": debit,
        "totalCreditCents": credit,
    }


def file_controls(batches: list[dict]) -> dict:
    """Computed file control values. `blockCount` counts the 94-character records a file of these
    batches holds (headers, controls, entries, addenda) in blocks of ten."""
    per_batch = [batch_controls(b["entries"]) for b in batches]
    records = 2 + sum(2 + p["entryAddendaCount"] for p in per_batch)
    return {
        "batchCount": len(batches),
        "blockCount": block_count(records),
        "entryAddendaCount": sum(p["entryAddendaCount"] for p in per_batch),
        "entryHash": sum(p["entryHash"] for p in per_batch) % HASH_MODULUS,
        "totalDebitCents": sum(p["totalDebitCents"] for p in per_batch),
        "totalCreditCents": sum(p["totalCreditCents"] for p in per_batch),
    }


def block_count(record_count: int) -> int:
    return -(-record_count // BLOCKING_FACTOR)


def padding_records(record_count: int) -> int:
    """How many all-nines records pad `record_count` records to a full block."""
    return -record_count % BLOCKING_FACTOR


def discrepancies(stated: dict, computed: dict, *, scope: str) -> list[dict]:
    """One item per control field where the stated value differs from the computed one. Only
    the fields present in `computed` are compared, so a batch control is not asked for a
    block count."""
    found = []
    for field, expected in computed.items():
        if stated.get(field) != expected:
            found.append({
                "scope": scope,
                "field": field,
                "stated": stated.get(field),
                "computed": expected,
                "difference": _difference(stated.get(field), expected),
            })
    return found


def gap_explained_by(file_discrepancies: list[dict], malformed: list[dict]) -> bool:
    """True when the file-level entry count and money gaps equal exactly what the held-out
    records carry: one count per malformed record, and its amount in the right direction. Records
    whose amount could not be read cannot explain a money gap, so they explain only the count."""
    by_field = {d["field"]: d["difference"] for d in file_discrepancies}
    debit = credit = 0
    for item in malformed:
        if item.get("recordType") == rec.ADDENDA:
            continue
        amount = item.get("amountCents")
        code = item.get("transactionCode")
        if amount is None or code is None:
            return False
        if rec.is_credit(code):
            credit += amount
        elif rec.is_debit(code):
            debit += amount
        else:
            return False
    return (by_field.get("entryAddendaCount", 0) == len(malformed)
            and by_field.get("totalDebitCents", 0) == debit
            and by_field.get("totalCreditCents", 0) == credit)


def _difference(stated, computed):
    if isinstance(stated, int) and isinstance(computed, int):
        return stated - computed
    return None
