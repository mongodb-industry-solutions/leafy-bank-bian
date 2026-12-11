"""ACH phase 5.8: a notification of change updates the stored receiver details, never the entry."""

from datetime import datetime, timezone

import pytest

from contexts.payment_rail.adapters.simulated_fedach import SimulatedFedAch
from contexts.payment_rail.application import ach_inbound_files as inbound, ach_noc
from contexts.payment_rail.domain import execution_documents as ex
from contexts.payment_settlement import ach_settlement as settle
from tests.test_ach_origination import (  # noqa: F401
    SETTLES, WINDOW, _run, clearing_account,
)
from tests.test_ach_returns import RECEIVED_AT, _exceptions, _state
from tests.test_ach_stage_four import _ach, _send
from tests.test_payments_service import db, joined, service  # noqa: F401
from tests.test_simulated_fedach_returns import AchNocItem

FRIDAY = datetime(2026, 12, 11, 6, 0)
operator = SimulatedFedAch()


def _noc_item(db, payment, code="C01", corrected=None, **over):
    entry = db["paymentExecutions"].find_one({"paymentId": payment["paymentId"]})
    stored = db["payments"].find_one({"paymentId": payment["paymentId"]})
    ach = stored["achDetails"]
    base = dict(
        original_trace_number=entry["traceNumber"], change_code=code,
        corrected=corrected or {"accountNumber": "5559999"},
        original_transaction_code=entry["transactionCode"], sec_code=entry["secCode"],
        receiving_routing_number=ach["receiver"]["routingNumber"],
        account_number=ach["receiver"]["accountNumber"],
        individual_name=ach["receiver"].get("name") or "",
        company_name=ach.get("companyName") or "", company_id=ach["companyId"])
    return AchNocItem(**{**base, **over})


def _deliver(service, items, *, at=FRIDAY):
    stored = inbound.store_inbound_file(service, operator.noc_file(items, now_et=at), now=RECEIVED_AT)
    summary = ach_noc.process_nocs(service, stored["file"], stored["parsed"], now=RECEIVED_AT)
    return stored, summary


@pytest.fixture
def settled(service, db):
    payment = _send(service, amount=1400.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    _run(service)
    settle.run_settlement(service, window=WINDOW, settlement_date=SETTLES)
    return payment


def _noc_docs(db):
    return [e for e in db["paymentExecutions"].docs if e["messageType"] == ex.ACH_NOC]


def test_a_c01_is_recorded_and_the_original_entry_and_payment_are_untouched(service, db, settled):
    entry_before = dict(db["paymentExecutions"].find_one({"messageType": ex.ACH_ENTRY}))
    _, summary = _deliver(service, [_noc_item(db, settled)])

    assert summary["applied"] == [settled["paymentId"]] and summary["held"] == []
    (noc,) = _noc_docs(db)
    assert noc["changeCode"] == "C01" and noc["correctedData"] == {"accountNumber": "5559999"}
    assert noc["originalPaymentExecutionId"] == entry_before["paymentExecutionId"]
    assert noc["inboundKey"] == f"{entry_before['traceNumber']}:C01"
    assert noc["noticeToOriginatorBy"] == "2026-12-14" and noc["originatorUpdateBy"] == "2026-12-18"
    assert db["paymentExecutions"].find_one({"messageType": ex.ACH_ENTRY}) == entry_before
    assert _state(db, settled)["status"] == "SETTLED"              # informational: no status change
    assert _state(db, settled)["achDetails"]["receiver"]["accountNumber"] == "5550001"
    names = {c["name"] for c in joined(db, _state(db, settled))["checks"]}
    assert {"ach_noc_received", "customer_notified"} <= names
    assert _exceptions(db, "ACH_RETURN_EXCEPTION") == []            # no approval, no exception


def test_the_next_entry_to_that_receiver_uses_the_corrected_account(service, db, settled):
    _deliver(service, [_noc_item(db, settled)])
    (profile,) = db["achReceiverProfiles"].docs
    assert profile["original"]["accountNumber"] == "5550001"
    assert profile["corrected"]["accountNumber"] == "5559999" and profile["version"] == 1

    nxt = _send(service, amount=100.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    stored = db["payments"].find_one({"paymentId": nxt["paymentId"]})
    assert stored["achDetails"]["receiver"]["accountNumber"] == "5559999"
    assert stored["achDetails"]["receiverCorrection"]["changeCode"] == "C01"
    assert stored["achDetails"]["receiverCorrection"]["original"]["accountNumber"] == "5550001"
    assert stored["creditor"]["accountNo"] == "5559999"


def test_a_receiver_with_no_correction_is_left_alone(service, db, settled):
    _deliver(service, [_noc_item(db, settled)])
    other = _send(service, amount=100.0, ach=_ach(receiver={"accountNumber": "7770001"}))
    stored = db["payments"].find_one({"paymentId": other["paymentId"]})
    assert stored["achDetails"]["receiver"]["accountNumber"] == "7770001"
    assert "receiverCorrection" not in stored["achDetails"]


def test_a_c05_changes_the_transaction_code_for_the_next_entry(service, db, settled):
    _deliver(service, [_noc_item(db, settled, code="C05", corrected={"transactionCode": "32"})])
    nxt = _send(service, amount=100.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    stored = db["payments"].find_one({"paymentId": nxt["paymentId"]})
    assert stored["achDetails"]["receiver"]["accountType"] == "SAVINGS"
    assert stored["achDetails"]["transactionCode"] == "32"


def test_a_second_noc_chains_onto_the_same_profile(service, db, settled):
    _deliver(service, [_noc_item(db, settled)])
    nxt = _send(service, amount=100.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    _run(service)
    db["payments"].update_one(                                       # settled by an earlier window run
        {"paymentId": nxt["paymentId"]},
        {"$set": {"status": "SETTLED", "lifecycle.currentState": "SETTLED",
                  "clearing.settlementDate": "2026-12-10"}})
    _, summary = _deliver(service, [_noc_item(db, nxt, corrected={"accountNumber": "5558888"})],
                          at=datetime(2026, 12, 11, 7, 0))
    assert summary["applied"] == [nxt["paymentId"]]
    (profile,) = db["achReceiverProfiles"].docs
    assert profile["corrected"]["accountNumber"] == "5558888" and profile["version"] == 2


def test_a_noc_for_no_entry_of_ours_is_an_orphan(service, db, settled):
    _, summary = _deliver(service, [_noc_item(db, settled, original_trace_number="999999990000042")])
    assert summary["applied"] == [] and summary["held"][0]["cause"] == "ORPHAN"
    assert _noc_docs(db) == [] and db["achReceiverProfiles"].docs == []
    (exc,) = _exceptions(db, "ACH_RETURN_EXCEPTION")
    assert exc["subjectRef"]["kind"] == "ACH_RETURN_ITEM" and exc["detail"]["returnCode"] == "C01"


def test_the_same_file_again_changes_nothing(service, db, settled):
    stored, _ = _deliver(service, [_noc_item(db, settled)])
    rerun = ach_noc.process_nocs(service, stored["file"], stored["parsed"], now=RECEIVED_AT)
    assert rerun["alreadyApplied"] == [settled["paymentId"]] and rerun["held"] == []
    assert len(_noc_docs(db)) == 1 and db["achReceiverProfiles"].docs[0]["version"] == 1


def test_the_same_noc_in_another_file_is_a_duplicate(service, db, settled):
    _deliver(service, [_noc_item(db, settled)])
    _, again = _deliver(service, [_noc_item(db, settled)], at=datetime(2026, 12, 11, 7, 0))
    assert again["held"][0]["cause"] == "DUPLICATE"
    assert len(_noc_docs(db)) == 1 and db["achReceiverProfiles"].docs[0]["version"] == 1


def test_a_noc_for_an_entry_that_has_not_settled_is_held(service, db):
    payment = _send(service, amount=1400.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    _run(service)
    _, summary = _deliver(service, [_noc_item(db, payment)])
    assert summary["held"][0]["cause"] == "NOT_SETTLED" and db["achReceiverProfiles"].docs == []


def test_a_late_noc_is_recorded_with_a_warning(service, db, settled):
    _deliver(service, [_noc_item(db, settled)], at=datetime(2026, 12, 16, 6, 0))   # after 12-14
    check = next(c for c in joined(db, _state(db, settled))["checks"] if c["name"] == "ach_noc_received")
    assert check["result"] == "WARN" and "pass-to-originator deadline 2026-12-14" in check["detail"]
    assert len(_noc_docs(db)) == 1


def test_a_held_noc_and_a_held_return_for_one_payment_share_one_exception_with_two_items(service, db, settled):
    from tests.test_ach_returns import _deliver as deliver_return, _item
    _deliver(service, [_noc_item(db, settled)])
    _deliver(service, [_noc_item(db, settled)], at=datetime(2026, 12, 11, 7, 0))     # a later file: DUPLICATE
    deliver_return(service, [_item(db, settled, cents=100)])                           # AMOUNT_MISMATCH

    (exc,) = _exceptions(db, "ACH_RETURN_EXCEPTION")
    assert [i["cause"] for i in exc["detail"]["items"]] == ["DUPLICATE", "AMOUNT_MISMATCH"]
    names = [c["name"] for c in joined(db, _state(db, settled))["checks"]]
    assert "ach_noc_held" in names and "ach_return_held" in names
