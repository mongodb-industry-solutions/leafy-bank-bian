"""The one place an ACH entry execution is read for update and moved forward.

An entry execution advances in place (QUEUED, BATCHED, TRANSMITTED, ACKNOWLEDGED, REJECTED,
FAILED; decision 3), so it has exactly one named update site: `advance`. The update is
conditional on the status the caller believes the entry is in, so two runs that race for the same
entry cannot both win: the loser's filter matches nothing and `advance` returns False.
`test_ach_entry_store` holds the rule with an AST walk, as the wire guard does for `execute.py`.
Returns, NOCs and every other execution are further documents, never an update of this one.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from contexts.payment_rail.domain import execution_documents as ex


def find(db, payment_id: str) -> Optional[dict]:
    return db[ex.PAYMENT_EXECUTIONS].find_one(
        {"paymentId": payment_id, "messageType": ex.ACH_ENTRY})


def insert(db, execution: dict, *, session=None) -> None:
    """Insert a new entry execution (the one an incoming entry gets when it is parsed)."""
    db[ex.PAYMENT_EXECUTIONS].insert_one(execution, session=session)


def find_by_inbound_key(db, key: str) -> Optional[dict]:
    """The return or NOC execution carrying this unique `inboundKey` (read only)."""
    return db[ex.PAYMENT_EXECUTIONS].find_one({"inboundKey": key})


def find_by_trace(db, trace_number: str, ach_file_id: Optional[str] = None, *,
                  direction: str = ex.OUTBOUND) -> Optional[dict]:
    """The entry with this trace number. Trace numbers are unique across entries (a unique
    index), so `ach_file_id` only narrows the match when a caller already knows the file.
    `direction` keeps the ODFI paths (returns, NOC, rejects) off the entries Leafy received
    as RDFI, whose trace numbers come from other banks and can collide with ours."""
    query = {"messageType": ex.ACH_ENTRY, "traceNumber": trace_number, "direction": direction}
    if ach_file_id is not None:
        query["achFileId"] = ach_file_id
    return db[ex.PAYMENT_EXECUTIONS].find_one(query)


def advance(db, payment_id: str, from_status: str, to_status: str, *, now: datetime,
            session=None, **fields) -> bool:
    """Move the entry from `from_status` to `to_status`. True if this call did it.

    `fields` are `execution_documents.advance_ach_entry`'s keyword arguments (trace number, file,
    batch, rail status, approval state). An illegal transition raises ValueError before any write.
    """
    update = ex.advance_ach_entry(from_status, to_status, now=now, **fields)
    result = db[ex.PAYMENT_EXECUTIONS].update_one(
        {"paymentId": payment_id, "messageType": ex.ACH_ENTRY, "status": from_status},
        {"$set": update},
        session=session,
    )
    return result.modified_count == 1
