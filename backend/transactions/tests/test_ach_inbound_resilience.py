"""Review B1: inbound return and NOC processing survives a crash, a retry and one bad item."""

from datetime import datetime

import pytest
from pymongo.errors import DuplicateKeyError

from contexts.payment_rail.application import (
    ach_inbound_processing as inbound, ach_receiver_profiles as profiles, ach_returns,
)
from contexts.payment_rail.domain import execution_documents as ex
from contexts.payment_settlement import ach_settlement as settle
from tests.test_ach_noc import FRIDAY, _noc_item, operator as noc_operator
from tests.test_ach_origination import SETTLES, WINDOW, _run, clearing_account  # noqa: F401
from tests.test_ach_returns import (
    NEXT_BANKING_DAY, RECEIVED_AT, _exceptions, _item, _state, operator,
)
from tests.test_ach_stage_four import _ach, _send
from tests.test_payments_service import db, joined, service  # noqa: F401


@pytest.fixture
def two_settled(service, db):
    first = _send(service, amount=1400.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    second = _send(service, amount=900.0, ach=_ach(receiver={"accountNumber": "5550002"}))
    _run(service)
    settle.run_settlement(service, window=WINDOW, settlement_date=SETTLES)
    return first, second


def _return_text(db, *payments):
    return operator.return_file([_item(db, p) for p in payments], now_et=NEXT_BANKING_DAY)


def _returns(db):
    return [e for e in db["paymentExecutions"].docs if e["messageType"] == ex.ACH_RETURN]


def _file_status(db):
    return next(f for f in db["achFiles"].docs if f["direction"] == "INBOUND")["status"]


def _fail_returned_exception_for(monkeypatch, payment_id, times=1):
    real = ach_returns.record_exception
    left = {"n": times}

    def flaky(collections, payment, category, *a, **k):
        if payment.get("paymentId") == payment_id and category == "ACH_ENTRY_RETURNED" and left["n"]:
            left["n"] -= 1
            raise RuntimeError("process died before the exception was written")
        return real(collections, payment, category, *a, **k)
    monkeypatch.setattr(ach_returns, "record_exception", flaky)


def test_a_crash_before_the_exception_is_written_rolls_the_return_back_and_a_redelivery_repairs_it(
        service, db, two_settled, monkeypatch):
    first, _ = two_settled
    text = _return_text(db, first)
    _fail_returned_exception_for(monkeypatch, first["paymentId"])

    broken = inbound.receive(service, text, now=RECEIVED_AT)

    assert broken["status"] == "RECEIVED" and broken["returns"]["failed"][0]["ref"]
    assert _state(db, first)["status"] == "SETTLED" and _returns(db) == []
    assert _exceptions(db, "ACH_ENTRY_RETURNED") == []

    repaired = inbound.receive(service, text, now=RECEIVED_AT)

    assert repaired["status"] == "PROCESSED" and repaired["returns"]["applied"] == [first["paymentId"]]
    assert _state(db, first)["status"] == "RETURNED" and len(_returns(db)) == 1
    assert len(_exceptions(db, "ACH_ENTRY_RETURNED")) == 1 and _file_status(db) == "PROCESSED"


def test_one_bad_item_does_not_stop_the_others_and_a_redelivery_finishes_the_file(
        service, db, two_settled, monkeypatch):
    first, second = two_settled
    text = _return_text(db, first, second)
    with monkeypatch.context() as patch:
        _fail_returned_exception_for(patch, first["paymentId"])
        partial = inbound.receive(service, text, now=RECEIVED_AT)

    assert partial["returns"]["applied"] == [second["paymentId"]]
    assert len(partial["returns"]["failed"]) == 1 and _file_status(db) == "RECEIVED"

    finished = inbound.receive(service, text, now=RECEIVED_AT)

    assert finished["returns"]["applied"] == [first["paymentId"]]
    assert finished["returns"]["alreadyApplied"] == [second["paymentId"]]
    assert finished["status"] == "PROCESSED" and len(_returns(db)) == 2

    again = inbound.receive(service, text, now=RECEIVED_AT)
    assert again["duplicate"] is True and again["returns"] is None and len(_returns(db)) == 2


def test_a_return_whose_payment_is_missing_is_held_not_a_crash(service, db, two_settled):
    first, _ = two_settled
    text = _return_text(db, first)
    db["payments"].docs[:] = [p for p in db["payments"].docs if p["paymentId"] != first["paymentId"]]

    result = inbound.receive(service, text, now=RECEIVED_AT)

    assert result["returns"]["held"][0]["cause"] == "ORPHAN" and result["returns"]["failed"] == []


def _noc_text(db, payment):
    return noc_operator.noc_file([_noc_item(db, payment)], now_et=FRIDAY)


def _profiles(db):
    return db["achReceiverProfiles"].docs


def _noc_docs(db):
    return [e for e in db["paymentExecutions"].docs if e["messageType"] == ex.ACH_NOC]


def test_a_noc_is_recorded_with_its_profile_or_not_at_all(service, db, two_settled, monkeypatch):
    first, _ = two_settled
    text = _noc_text(db, first)
    real = profiles.record_change
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("process died after the NOC document")
        return real(*a, **k)
    monkeypatch.setattr(profiles, "record_change", flaky)

    broken = inbound.receive(service, text, now=RECEIVED_AT)

    assert broken["nocs"]["failed"] and _noc_docs(db) == [] and _profiles(db) == []
    assert _file_status(db) == "RECEIVED"

    repaired = inbound.receive(service, text, now=RECEIVED_AT)

    assert repaired["nocs"]["applied"] == [first["paymentId"]] and repaired["status"] == "PROCESSED"
    assert len(_noc_docs(db)) == 1 and len(_profiles(db)) == 1


def test_a_lost_race_on_the_profile_is_retried_once_as_an_update(service, db, two_settled, monkeypatch):
    first, _ = two_settled
    text = _noc_text(db, first)
    stored = db["payments"].find_one({"paymentId": first["paymentId"]})
    receiver = stored["achDetails"]["receiver"]
    competitor = {"_id": "competitor", "key": profiles.key_for(stored["customerId"], receiver["routingNumber"],
                                                               receiver["accountNumber"]),
                  "customerId": stored["customerId"], "corrected": {"routingNumber": receiver["routingNumber"],
                                                                   "accountNumber": receiver["accountNumber"]},
                  "version": 1}
    db["achReceiverProfiles"].docs.append(competitor)
    db["achReceiverProfiles"].unique_on = "key"
    real_find = db["achReceiverProfiles"].find_one
    seen = {"n": 0}

    def blind_once(*a, **k):
        seen["n"] += 1
        return None if seen["n"] == 1 else real_find(*a, **k)
    monkeypatch.setattr(db["achReceiverProfiles"], "find_one", blind_once)

    result = inbound.receive(service, text, now=RECEIVED_AT)

    assert result["nocs"]["applied"] == [first["paymentId"]] and result["nocs"]["failed"] == []
    assert len(_profiles(db)) == 1 and _profiles(db)[0]["version"] == 2
    assert len(_noc_docs(db)) == 1
