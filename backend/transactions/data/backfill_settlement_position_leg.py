"""One-time backfill: give every legacy `settlementPositions` row a `leg`.

Run from ``backend/transactions``, BEFORE ``python -m data.ensure_indexes`` builds the unique
``(paymentId, leg)`` index::

    python -m data.backfill_settlement_position_leg           # dry run: list what it would do
    python -m data.backfill_settlement_position_leg --apply   # write

Rows written before `leg` existed carry none. Per payment, the newest row becomes the PRIMARY
position (`runCount` = how many rows there were); any older row, left behind when a DELAYED
settlement was retried, is retired as `SUPERSEDED-<n>` and points at the PRIMARY through
`supersededBy`. No row is deleted, and every reader ignores a superseded one.

Re-running is safe: a row that already has a `leg` is never touched. A row without a string
`paymentId` is outside the index and is left alone.
"""

from __future__ import annotations

import argparse
import logging
import os
from typing import Optional

from dotenv import load_dotenv

from database.connection import MongoDBConnection
from shared import settlement_legs as legs

logger = logging.getLogger(__name__)


def _age(row: dict):
    return (row.get("createdAt") is not None, row.get("createdAt"), str(row["_id"]))


def plan(rows: list[dict], existing_primaries: Optional[dict[str, dict]] = None
         ) -> list[tuple[object, dict]]:
    """The `$set` for each legacy row, as `(_id, fields)`. Pure.

    `rows` are the positions with no `leg`. Newest per payment is PRIMARY, the rest are retired
    oldest first (`SUPERSEDED-1` is the oldest). `existing_primaries` maps a paymentId to a row
    that already has `leg` PRIMARY (written after a partial rollout): that row stays the winner
    and every legacy row of the payment is retired, so the unique index never sees two.
    """
    existing_primaries = existing_primaries or {}
    by_payment: dict[str, list[dict]] = {}
    for row in rows:
        if isinstance(row.get("paymentId"), str):
            by_payment.setdefault(row["paymentId"], []).append(row)

    updates: list[tuple[object, dict]] = []
    for group in by_payment.values():
        group.sort(key=_age)
        existing = existing_primaries.get(group[0]["paymentId"])
        if existing is not None:
            primary, retire = existing, group
        else:
            primary, retire = group[-1], group[:-1]
            updates.append((primary["_id"], {"leg": legs.PRIMARY, "runCount": len(group)}))
        for n, older in enumerate(retire, start=1):
            updates.append((older["_id"], {
                "leg": f"{legs.SUPERSEDED_PREFIX}{n}",
                "supersededBy": primary.get("settlementPositionId"),
            }))
    return updates


def run(positions, *, apply: bool) -> int:
    """Returns how many rows were (or would be) updated."""
    legacy = list(positions.find({"leg": None, "paymentId": {"$type": "string"}}))
    payment_ids = sorted({r["paymentId"] for r in legacy})
    existing = {
        r["paymentId"]: r for r in positions.find(
            {"paymentId": {"$in": payment_ids}, "leg": legs.PRIMARY})
    } if payment_ids else {}
    updates = plan(legacy, existing)
    retired = sum(1 for _, fields in updates if fields["leg"].startswith(legs.SUPERSEDED_PREFIX))
    print(f"{len(legacy)} legacy positions: {len(updates) - retired} become PRIMARY, "
          f"{retired} retired as superseded.")
    if not apply:
        print("Dry run. Re-run with --apply to write.")
        return len(updates)
    for _id, fields in updates:
        positions.update_one({"_id": _id, "leg": None}, {"$set": fields})
    print(f"Updated {len(updates)} positions.")
    return len(updates)


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="write; default is a dry run")
    args = parser.parse_args(argv)

    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
    uri = os.getenv("MONGODB_URI")
    if not uri:
        raise SystemExit("MONGODB_URI is not set. Create backend/transactions/.env (see README).")
    db_name = os.getenv("LEAFYBANK_DB_NAME", "leafy_bank_bian")

    connection = MongoDBConnection(uri)
    run(connection.get_collection(db_name, "settlementPositions"), apply=args.apply)


if __name__ == "__main__":
    main()
