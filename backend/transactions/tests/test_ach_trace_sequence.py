from datetime import date

import pytest

from contexts.payment_rail.application import ach_trace_sequence as seq
from tests.test_payments_service import FakeCollection, FakeDb

DAY = date(2026, 12, 10)


def _db():
    return FakeDb({"achTraceSequences": FakeCollection(key="_id")})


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
