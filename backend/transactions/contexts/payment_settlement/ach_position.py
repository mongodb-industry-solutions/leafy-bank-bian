"""ACH net `settlementPositions` (ACH-DR-4). Pure: no DB, no clock reads.

The wire grain is one position per payment per leg. ACH settles in bulk, so a position here is
one per (window, direction, value date): it references the files and payments it covers and
carries the expected amount in integer cents. It has no `paymentId`, which is what keeps it
outside the wire key `(paymentId, leg)`.

`outcome` and `actualAmountCents` are null until the simulated settlement advice arrives
(phase 4); the outcome classes are then the wire ones (MATCHED, DELAYED, UNMATCHED, EXCEPTION).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from bson import ObjectId

from shared.refs import derive_ref

RAIL = "ACH"
PENDING = "PENDING"
SOURCE_SYSTEM = "leafy-bank-payments-service"


def net_positions(entries: list[dict], *, window: str, value_date: date,
                  now: datetime, oids: Optional[dict] = None) -> list[dict]:
    """One position document per direction present in `entries`.

    Each entry is `{paymentId, direction, amountCents, achFileId}`. `oids` maps a direction to a
    pre-minted ObjectId (for tests); otherwise one is minted.
    """
    grouped: dict[str, list[dict]] = {}
    for entry in entries:
        grouped.setdefault(entry["direction"], []).append(entry)
    return [
        _position(direction, group, window, value_date, now, (oids or {}).get(direction))
        for direction, group in sorted(grouped.items())
    ]


def _position(direction: str, group: list[dict], window: str, value_date: date,
              now: datetime, oid: Optional[ObjectId]) -> dict:
    oid = oid or ObjectId()
    return {
        "_id": oid,
        "settlementPositionId": derive_ref("SP", oid),
        "rail": RAIL,
        "window": window,
        "direction": direction,
        "valueDate": value_date.isoformat(),
        "achFileIds": sorted({e["achFileId"] for e in group if e.get("achFileId")}),
        "paymentIds": sorted(e["paymentId"] for e in group),
        "entryCount": len(group),
        "expectedAmountCents": sum(e["amountCents"] for e in group),
        "actualAmountCents": None,
        "currency": "USD",
        "outcome": None,
        "settlementStatus": PENDING,
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }
