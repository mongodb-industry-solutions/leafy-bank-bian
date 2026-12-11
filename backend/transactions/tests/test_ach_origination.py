"""ACH phase 4.7: the window job. Queued credits in, one acknowledged file and originated payments out."""

import copy
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from contexts.payment_rail.application import ach_origination as job
from contexts.payment_rail.domain import ach_file_documents as files, execution_documents as ex
from contexts.payment_rail.domain.nacha_parser import parse
from shared import business_clock
from tests.test_ach_stage_four import _ach, _send
from tests.test_payments_service import (  # noqa: F401
    _CLEARING_WIRE, DEBTOR, db, service,
)

ET = ZoneInfo("America/New_York")
WINDOW, SETTLES = "SAME_DAY_1", date(2026, 12, 10)
RUN_AT = datetime(2026, 12, 10, 9, 30, tzinfo=ET).astimezone(timezone.utc)

_CLEARING_ACH = {
    **_CLEARING_WIRE, "accountId": "ACC-CLEARING-ACH", "accountNumber": "1132-ACH-CLEARING",
    "gl": {**_CLEARING_WIRE["gl"], "accountCode": "1132"},
    "balance": {**_CLEARING_WIRE["balance"]},
}


@pytest.fixture(autouse=True)
def clearing_account(db, monkeypatch):
    db["accounts"].docs.append(copy.deepcopy(_CLEARING_ACH))
    at = datetime(2026, 12, 10, 9, 0, tzinfo=ET).astimezone(timezone.utc)
    monkeypatch.setattr(business_clock, "now", lambda *a, **kw: at)


def _queue_three(service):
    """The Dec 3 PDF shape: two PPD credits in one batch, one CCD credit in another."""
    business = {"receiverType": "BUSINESS", "name": "ACME CORP"}
    return [
        _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550001"})),
        _send(service, amount=300.0, ach=_ach(receiver={"accountNumber": "5550002"})),
        _send(service, amount=450.0, ach=_ach(receiver={"accountNumber": "5550003", **business},
                                              entryDescription="INV 20261")),
    ]


def _run(service, **over):
    return job.run_window(service, window=WINDOW, settlement_date=SETTLES, now=RUN_AT, **over)


def _balance(db, account_id):
    return db["accounts"].find_one({"accountId": account_id})["balance"]["current"]


def test_the_file_is_built_acknowledged_and_ties_out(service, db):
    payments = _queue_three(service)
    summary = _run(service)

    assert summary["entries"] == 3 and summary["originated"] == 3
    assert summary["fileAccepted"] is True and summary["failed"] == []
    (file_doc,) = db[files.ACH_FILES].docs
    assert file_doc["status"] == files.ACKNOWLEDGED and file_doc["achFileId"] == summary["achFileId"]

    raw = [m for m in db["canonicalJsonStorage"].docs if m.get("achFileId") == summary["achFileId"]]
    parsed = parse(raw[0]["rawText"])
    assert parsed["malformed"] == [] and parsed["controlDiscrepancies"] == []
    assert [b["header"]["standardEntryClass"] for b in parsed["batches"]] == ["CCD", "PPD"]
    assert [len(b["entries"]) for b in parsed["batches"]] == [1, 2]
    assert parsed["fileControl"]["totalCreditCents"] == 25000 + 30000 + 45000
    assert file_doc["controls"]["totalCreditCents"] == 100000

    assert {e["status"] for e in db["paymentExecutions"].docs} == {ex.ACKNOWLEDGED}
    assert all(e["achFileId"] == summary["achFileId"] and e["traceNumber"]
               for e in db["paymentExecutions"].docs)
    for payment in payments:
        assert db["payments"].find_one({"paymentId": payment["paymentId"]})["status"] == "IN_PROGRESS"


def test_origination_debits_the_customer_and_credits_ach_clearing(service, db):
    before = _balance(db, DEBTOR)
    _queue_three(service)
    _run(service)
    assert _balance(db, "ACC-CLEARING-ACH") == 1000.0
    assert _balance(db, DEBTOR) == before - 1000.0
    assert _balance(db, "ACC-CLEARING-WIRE") == 0.0


def test_the_window_opens_one_net_position_for_the_file(service, db):
    _queue_three(service)
    summary = _run(service)
    (position,) = db["settlementPositions"].docs
    assert position["window"] == WINDOW and position["direction"] == "CREDIT"
    assert position["entryCount"] == 3 and position["expectedAmountCents"] == 100000
    assert position["achFileIds"] == [summary["achFileId"]]
    assert not position.get("actualAmountCents")


def test_a_second_run_finds_nothing_to_do(service, db):
    _queue_three(service)
    _run(service)
    again = _run(service)
    assert again["entries"] == 0 and again["achFileId"] is None
    assert len(db[files.ACH_FILES].docs) == 1
    assert _balance(db, "ACC-CLEARING-ACH") == 1000.0           # nothing posted twice


def test_an_empty_window_does_nothing(service, db):
    summary = _run(service)
    assert summary["entries"] == 0 and db[files.ACH_FILES].docs == []


def test_a_lost_claim_rolls_back_and_the_retry_files_what_is_left(service, db, monkeypatch):
    payments = _queue_three(service)
    stale = [db["payments"].find_one({"paymentId": p["paymentId"]}) for p in payments]
    # Another run claims the first entry after this run selected its queue.
    from contexts.payment_rail.application import ach_entry_store
    assert ach_entry_store.advance(db, payments[0]["paymentId"], ex.QUEUED, ex.BATCHED, now=RUN_AT)

    real, calls = job._eligible, []

    def selection(*args, **kwargs):
        calls.append(1)
        return stale if len(calls) == 1 else real(*args, **kwargs)
    monkeypatch.setattr(job, "_eligible", selection)

    summary = _run(service)
    assert len(calls) == 2
    assert summary["entries"] == 2 and summary["originated"] == 2
    assert len(db[files.ACH_FILES].docs) == 1
    by_payment = {e["paymentId"]: e["status"] for e in db["paymentExecutions"].docs}
    assert by_payment[payments[0]["paymentId"]] == ex.BATCHED            # not ours: untouched
    assert sorted(by_payment.values()) == [ex.ACKNOWLEDGED, ex.ACKNOWLEDGED, ex.BATCHED]


def test_a_file_the_operator_rejects_leaves_entries_rejected_and_a_file_exception(service, db):
    payments = _queue_three(service)
    summary = _run(service, file_reject="Simulated file reject")

    assert summary["fileAccepted"] is False and summary["originated"] == 0
    assert summary["reason"] == "Simulated file reject"
    (file_doc,) = db[files.ACH_FILES].docs
    assert file_doc["status"] == files.REJECTED
    assert {e["status"] for e in db["paymentExecutions"].docs} == {ex.REJECTED}
    for payment in payments:                                          # nothing was posted
        assert db["payments"].find_one({"paymentId": payment["paymentId"]})["status"] == "APPROVED"
    assert _balance(db, "ACC-CLEARING-ACH") == 0.0
    assert db["settlementPositions"].docs == []
    (exception,) = db["exceptions"].docs
    assert exception["category"] == "ACH_FILE_REJECTED"
