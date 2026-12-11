"""Trace-number sequence reservation (phase 4.5).

A NACHA trace number is the ODFI's 8-digit id plus a 7-digit sequence, unique per ODFI per file
day. The sequence needs persistence, so one counter document per (ODFI id, business date) lives
in `achTraceSequences` and a block is reserved with a single atomic `$inc`. Two concurrent runs
get disjoint blocks. A reserved number that is never used (an entry dropped after reservation)
leaves a gap; a gap is legal, a duplicate is not.

The counter is per business date, but `idx_payment_execution_trace_number_unique` is global, so a
new day restarting at 1 collided with an earlier day's entry (found on the first real-Mongo ACH run,
5.14). Before reserving, the counter is lifted to the highest sequence already issued for this ODFI,
so sequences keep rising across days.
"""

from __future__ import annotations

from datetime import date

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

COLLECTION = "achTraceSequences"
MAX_SEQUENCE = 9_999_999


def reserve(db, *, odfi_id: str, business_date: date, count: int) -> int:
    """Reserve `count` sequence numbers and return the first. The block is first..first+count-1."""
    if count < 1:
        raise ValueError("reserve at least one trace number")
    counters = db[COLLECTION]
    key = {"_id": f"{odfi_id}-{business_date.isoformat()}"}
    update = {"$inc": {"next": count}}
    floor = _highest_issued(db, odfi_id)
    if floor:
        counters.update_one({**key, "next": {"$lt": floor}}, {"$set": {"next": floor}})
    after = counters.find_one_and_update(key, update, return_document=ReturnDocument.AFTER)
    if after is None:
        try:
            counters.insert_one({**key, "next": floor, "odfiId": odfi_id,
                                 "businessDate": business_date.isoformat()})
        except DuplicateKeyError:
            pass                                   # another run created it first
        after = counters.find_one_and_update(key, update, return_document=ReturnDocument.AFTER)
    last = after["next"]
    if last > MAX_SEQUENCE:
        raise ValueError(f"trace sequence exhausted for {key['_id']}: {last} > {MAX_SEQUENCE}")
    return last - count + 1


def _highest_issued(db, odfi_id: str) -> int:
    """The highest sequence already on a stored entry for this ODFI (0 when none)."""
    top = db["paymentExecutions"].find_one(
        {"traceNumber": {"$gte": f"{odfi_id}0000000", "$lte": f"{odfi_id}9999999"}},
        sort=[("traceNumber", -1)])
    return int(top["traceNumber"][len(odfi_id):]) if top else 0
