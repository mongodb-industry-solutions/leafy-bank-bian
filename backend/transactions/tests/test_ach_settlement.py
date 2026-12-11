"""ACH phase 4.9: the operator's settlement advice settles a window's net position."""

from datetime import date

import pytest

from contexts.payment_rail.application import ach_rejects
from contexts.payment_settlement import ach_settlement as settle
from tests.test_ach_origination import (  # noqa: F401
    SETTLES, WINDOW, _balance, _run, clearing_account,
)
from tests.test_ach_rejects import STALE
from tests.test_ach_stage_four import _ach, _send
from tests.test_payments_service import db, joined, service  # noqa: F401


def _status(db, payment):
    return db["payments"].find_one({"paymentId": payment["paymentId"]})


def _settle(service, **over):
    return settle.run_settlement(service, window=WINDOW, settlement_date=SETTLES, **over)


@pytest.fixture
def sent(service, db):
    payments = [
        _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550001"})),
        _send(service, amount=300.0, ach=_ach(receiver={"accountNumber": "5550002"})),
    ]
    return payments, _run(service)["achFileId"]


@pytest.fixture
def with_reject(service, db):
    good = _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    stale = _send(service, amount=300.0,
                  ach=_ach(receiver={"accountNumber": "5550002", "routingNumber": STALE}))
    file_id = _run(service)["achFileId"]
    ach_rejects.deliver_reject_notices(service, file_id)
    return good, stale


def test_a_matched_advice_settles_the_position_and_every_payment(service, db, sent):
    payments, _ = sent
    result = _settle(service)

    assert result["outcome"] == "MATCHED" and result["actualAmountCents"] == 55000
    assert sorted(result["settled"]) == sorted(p["paymentId"] for p in payments)
    (position,) = db["settlementPositions"].docs
    assert position["settlementStatus"] == "SETTLED" and position["outcome"] == "MATCHED"
    assert position["actualAmountCents"] == position["expectedAmountCents"] == 55000
    for payment in payments:
        stored = _status(db, payment)
        assert stored["status"] == "SETTLED" and stored["lifecycle"]["settlementStatus"] == "SETTLED"
        assert stored["clearing"]["settlementAccountCode"] == "1121"
        assert stored["clearing"]["settlementDate"] == "2026-12-10"
        assert "ach_settlement_completed" in {
            c["name"] for c in joined(db, stored)["checks"]}
    assert _balance(db, "ACC-CLEARING-ACH") == 550.0           # the ledger releases it, not this code


def test_a_rejected_entry_leaves_the_advice_short_by_exactly_that_entry(service, db, with_reject):
    good, stale = with_reject
    result = _settle(service)

    assert result["expectedAmountCents"] == 55000 and result["rejectedAmountCents"] == 30000
    assert result["actualAmountCents"] == 25000 and result["outcome"] == "MATCHED"
    assert result["settled"] == [good["paymentId"]]
    assert _status(db, good)["status"] == "SETTLED"
    assert _status(db, stale)["status"] == "REJECTED"           # untouched


def test_an_unmatched_advice_still_settles_but_records_the_shortfall(service, db, sent):
    payments, _ = sent
    result = _settle(service, outcome="UNMATCHED", short_by_cents=1200)
    assert result["actualAmountCents"] == 55000 - 1200
    assert all(_status(db, p)["status"] == "SETTLED" for p in payments)
    assert db["settlementPositions"].docs[0]["outcome"] == "UNMATCHED"


def test_a_delayed_advice_leaves_the_position_pending_until_a_later_run(service, db, sent):
    payments, _ = sent
    first = _settle(service, outcome="DELAYED")
    (position,) = db["settlementPositions"].docs
    assert first["outcome"] == "DELAYED" and first["settled"] == []
    assert position["settlementStatus"] == "PENDING" and position["adviceDueAt"] is not None
    assert all(_status(db, p)["status"] == "IN_PROGRESS" for p in payments)

    late = _settle(service, outcome="MATCHED")
    assert late["outcome"] == "MATCHED" and len(late["settled"]) == 2
    assert db["settlementPositions"].docs[0]["settlementStatus"] == "SETTLED"
    assert db["settlementPositions"].docs[0]["adviceDueAt"] is None


def test_an_exception_advice_settles_nothing(service, db, sent):
    payments, _ = sent
    result = _settle(service, outcome="EXCEPTION")
    assert result["actualAmountCents"] == 0 and result["settled"] == []
    assert db["settlementPositions"].docs[0]["settlementStatus"] == "EXCEPTION"
    assert all(_status(db, p)["status"] == "IN_PROGRESS" for p in payments)


def test_running_settlement_twice_changes_nothing(service, db, sent):
    _settle(service)
    events = len(db["paymentEvents"].docs)
    again = _settle(service)
    assert again["alreadySettled"] is True and again["settled"] == []
    assert len(db["paymentEvents"].docs) == events


def test_a_window_with_no_position_is_refused(service):
    with pytest.raises(LookupError):
        settle.run_settlement(service, window="SAME_DAY_3", settlement_date=date(2026, 12, 10))


def test_an_unknown_outcome_is_refused_before_anything_changes(service, db, sent):
    with pytest.raises(ValueError):
        _settle(service, outcome="BOGUS")
    assert db["settlementPositions"].docs[0]["settlementStatus"] == "PENDING"
