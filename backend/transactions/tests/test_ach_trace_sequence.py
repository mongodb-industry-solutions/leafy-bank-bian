from datetime import date

import pytest

from contexts.payment_rail.application import ach_trace_sequence as seq
from tests.test_payments_service import FakeCollection, FakeDb

DAY = date(2026, 12, 10)


class SortingCollection(FakeCollection):
    """The shared fake ignores `sort`; the highest-issued lookup needs it honoured."""

    def find_one(self, flt, *a, **kw):
        matches = self.find(flt)
        for field, direction in reversed(kw.get("sort") or []):
            matches.sort(key=lambda d: self._get(d, field), reverse=direction < 0)
        return matches[0] if matches else None


def _db():
    return FakeDb({"achTraceSequences": FakeCollection(key="_id"),
                   "paymentExecutions": SortingCollection(key="paymentExecutionId")})


def _used(db, *traces):
    for trace in traces:
        db["paymentExecutions"].insert_one({"paymentExecutionId": f"E-{trace}", "traceNumber": trace})


def test_the_first_reservation_starts_at_one_and_blocks_never_overlap():
    db = _db()
    first = seq.reserve(db, odfi_id="87654321", business_date=DAY, count=3)
    second = seq.reserve(db, odfi_id="87654321", business_date=DAY, count=2)
    assert (first, second) == (1, 4)
    assert db["achTraceSequences"].find_one({"_id": "87654321-2026-12-10"})["next"] == 5


def test_each_business_date_and_odfi_has_its_own_counter():
    db = _db()
    assert seq.reserve(db, odfi_id="87654321", business_date=DAY, count=5) == 1
    assert seq.reserve(db, odfi_id="87654321", business_date=date(2026, 12, 11), count=1) == 1
    assert seq.reserve(db, odfi_id="11111111", business_date=DAY, count=1) == 1


def test_an_unused_reserved_number_leaves_a_gap_not_a_duplicate():
    db = _db()
    first = seq.reserve(db, odfi_id="87654321", business_date=DAY, count=3)
    used = [first, first + 2]                                   # the middle entry was dropped
    nxt = seq.reserve(db, odfi_id="87654321", business_date=DAY, count=1)
    assert nxt not in used and nxt == first + 3


def test_a_counter_created_by_a_racing_run_is_reused(monkeypatch):
    db = _db()
    real = db["achTraceSequences"].find_one_and_update
    state = {"raced": False}

    def racing(flt, update, *a, **kw):
        if not state["raced"]:
            state["raced"] = True
            db["achTraceSequences"].insert_one({"_id": flt["_id"], "next": 0})
            return None                                          # we saw no counter, then it appeared
        return real(flt, update, *a, **kw)

    monkeypatch.setattr(db["achTraceSequences"], "find_one_and_update", racing)
    assert seq.reserve(db, odfi_id="87654321", business_date=DAY, count=2) == 1


def test_exhausting_the_seven_digit_sequence_is_refused():
    db = _db()
    db["achTraceSequences"].insert_one({"_id": "87654321-2026-12-10", "next": seq.MAX_SEQUENCE - 1})
    with pytest.raises(ValueError):
        seq.reserve(db, odfi_id="87654321", business_date=DAY, count=2)


def test_a_zero_block_is_refused():
    with pytest.raises(ValueError):
        seq.reserve(_db(), odfi_id="87654321", business_date=DAY, count=0)


# --- real-Mongo finding (5.14): trace numbers are unique across days in the index ---------

def test_a_new_business_date_continues_after_the_highest_trace_already_issued():
    db = _db()
    _used(db, "876543210000001", "876543210000003", "111111110000009")     # the last is another ODFI's
    assert seq.reserve(db, odfi_id="87654321", business_date=date(2026, 12, 11), count=2) == 4


def test_a_counter_that_fell_behind_the_issued_traces_is_lifted():
    db = _db()
    db["achTraceSequences"].insert_one({"_id": "87654321-2026-12-10", "next": 1})
    _used(db, "876543210000001", "876543210000002", "876543210000003")
    assert seq.reserve(db, odfi_id="87654321", business_date=DAY, count=1) == 4
    assert seq.reserve(db, odfi_id="87654321", business_date=DAY, count=1) == 5


def test_a_counter_ahead_of_the_issued_traces_is_left_alone():
    db = _db()
    db["achTraceSequences"].insert_one({"_id": "87654321-2026-12-10", "next": 10})
    _used(db, "876543210000003")
    assert seq.reserve(db, odfi_id="87654321", business_date=DAY, count=1) == 11
