"""ACH phase 4.2 to 4.4: an outgoing credit through stages 1 to 5, ending queued at APPROVED."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from contexts.payment_rail.domain import execution_documents as ex
from shared import business_clock
from tests.test_payments_service import (  # noqa: F401
    CUST_D, DEBTOR, EXTERNAL_CREDITOR, _initiate, db, joined, service,
)

ET = ZoneInfo("America/New_York")


def _ach(**over):
    receiver = {"routingNumber": "111222337", "accountNumber": "123456789",
                "accountType": "CHECKING", "receiverType": "CONSUMER", "name": "JANE DOE",
                **over.pop("receiver", {})}
    return {"direction": "CREDIT", "companyId": "1123456789", "companyName": "LEAFY CUST",
            "entryDescription": "PAYROLL", "receiver": receiver, **over}


def _clock(monkeypatch, hour, minute=0, day=date(2026, 12, 10)):
    """Pin business time (a Thursday banking day by default)."""
    at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=ET).astimezone(timezone.utc)
    monkeypatch.setattr(business_clock, "now", lambda *a, **kw: at)


def _send(svc, *, amount=250.0, ach=None, **over):
    return _initiate(svc, creditor_account_ref=None, creditor_party=dict(EXTERNAL_CREDITOR),
                     payment_rail="ACH", instructed_amount=amount,
                     ach_details=ach if ach is not None else _ach(), **over)


def _checks(db, payment):
    return {c["name"]: c for c in joined(db, db["payments"].find_one(
        {"paymentId": payment["paymentId"]}))["checks"]}


def test_a_credit_reaches_stage_five_queued_and_stays_approved(service, db, monkeypatch):
    _clock(monkeypatch, 9, 0)
    payment = _send(service)
    assert payment["status"] == "APPROVED"
    stored = db["payments"].find_one({"paymentId": payment["paymentId"]})
    assert stored["achDetails"]["window"] == "SAME_DAY_1"
    assert stored["achDetails"]["settlementDate"] == "2026-12-10"
    entry = db["paymentExecutions"].find_one({"paymentId": payment["paymentId"]})
    assert entry["status"] == ex.QUEUED and entry["messageType"] == ex.ACH_ENTRY
    assert stored["refs"]["paymentExecutionIds"] == [entry["paymentExecutionId"]]
    assert db["transactions"].docs == []                       # no money has moved
    assert stored["refs"]["fundsReservationId"] and stored["refs"]["fundsReleasedAt"] is None
    debtor = db["accounts"].find_one({"accountId": DEBTOR})
    assert debtor["balance"]["available"] == debtor["balance"]["current"] - 250.0   # held, not debited


def test_a_credit_with_no_direction_given_is_a_credit(service, db, monkeypatch):
    """The API model dumps an absent `direction` as None, not as a missing key."""
    _clock(monkeypatch, 9, 0)
    payment = _send(service, ach=_ach(direction=None))
    assert payment["status"] == "APPROVED"


def test_every_stage_records_its_ach_checks(service, db, monkeypatch):
    _clock(monkeypatch, 9, 0)
    got = _checks(db, _send(service))
    for name in ("ach_entry_recorded", "ach_originator_valid", "ach_receiver_valid",
                 "ach_transaction_code_valid", "ach_effective_date_valid", "ach_amount_valid",
                 "ach_exposure_limit", "ach_window_selected", "ach_same_day_limit",
                 "within_cutoff", "ach_entry_queued"):
        assert got[name]["result"] in ("PASS",), (name, got.get(name))
    assert got["ach_window_selected"]["stage"].startswith("4")
    assert "rail_supported" not in got


def test_past_the_last_same_day_cutoff_the_entry_goes_next_day(service, db, monkeypatch):
    _clock(monkeypatch, 17, 0)
    payment = _send(service)
    assert db["payments"].find_one({"paymentId": payment["paymentId"]})["achDetails"]["window"] == "NEXT_DAY"
    assert _checks(db, payment)["ach_window_selected"]["result"] == "WARN"


def test_an_over_limit_entry_goes_next_day_unrefused_and_unsplit(service, db, monkeypatch):
    _clock(monkeypatch, 9, 0)
    db["accounts"].docs[0]["balance"].update({"available": 5_000_000, "current": 5_000_000})
    service.payment_limit_usd = 10_000_000.0     # the stage-1 sanity bound, not the same-day limit
    monkeypatch.setenv("ENTITLEMENT_PER_PAYMENT_LIMIT_RETAIL", "10000000")
    payment = _send(service, amount=1_250_000.0,
                    ach=_ach(receiver={"receiverType": "BUSINESS", "name": "ACME CORP"}))
    stored = db["payments"].find_one({"paymentId": payment["paymentId"]})
    # A $1.25M entry also scores into fraud manual review (amount tier), as a wire would; the
    # window decision of stage 4a is already stored by then and does not depend on the outcome.
    assert payment["status"] in ("APPROVED", "MANUAL_FRAUD_REVIEW")
    assert stored["achDetails"]["window"] == "NEXT_DAY" and stored["achDetails"]["overLimit"] is True
    assert stored["achDetails"]["secCode"] == "CCD"
    assert stored["amount"] == 1_250_000.0 and len(db["paymentExecutions"].docs) == 1
    assert _checks(db, payment)["ach_same_day_limit"]["result"] == "WARN"


def test_a_future_dated_entry_is_queued_not_warehoused(service, db, monkeypatch):
    _clock(monkeypatch, 9, 0)
    payment = _send(service, ach=_ach(effectiveEntryDate="2026-12-14"),
                    requested_execution_date=date(2026, 12, 14))
    assert payment["status"] == "APPROVED"
    assert db["payments"].find_one({"paymentId": payment["paymentId"]})["achDetails"]["window"] == "NEXT_DAY"
    assert _checks(db, payment)["ach_same_day_limit"]["result"] == "SKIP"


def test_an_entry_that_misses_its_window_by_stage_five_moves_to_the_next(service, db, monkeypatch):
    _clock(monkeypatch, 10, 0)
    from contexts.payment_orchestration import orchestrate
    real = orchestrate._select_ach_window

    def pick_then_time_passes(*args, **kwargs):
        picked = real(*args, **kwargs)
        _clock(monkeypatch, 10, 40)         # fraud review took until after the 10:00 cutoff
        return picked
    monkeypatch.setattr(orchestrate, "_select_ach_window", pick_then_time_passes)
    payment = _send(service)
    got = _checks(db, payment)
    assert got["ach_window_missed"]["result"] == "WARN"
    assert db["payments"].find_one({"paymentId": payment["paymentId"]})["achDetails"]["window"] == "SAME_DAY_2"


@pytest.mark.parametrize("ach, code", [
    (_ach(receiver={"routingNumber": "111222338"}), "ROUTING_CHECKSUM"),
    (_ach(receiver={"routingNumber": "999000111"}), "ROUTING_NOT_IN_DIRECTORY"),
    (_ach(receiver={"accountNumber": None}), None),
    (_ach(companyId=None), "ORIGINATOR_FIELD_MISSING"),
])
def test_a_failing_rule_refuses_the_payment_and_closes_the_queued_entry(service, db, monkeypatch, ach, code):
    _clock(monkeypatch, 9, 0)
    with pytest.raises(ValueError):
        _send(service, ach=ach)
    stored = db["payments"].docs[0]
    assert stored["status"] == "REJECTED"
    entry = db["paymentExecutions"].docs[0]
    assert entry["status"] == ex.FAILED                        # no live queue entry left behind
    assert stored["refs"].get("fundsReservationId") is None    # refused before funds were held
    failed = [c for c in joined(db, stored)["checks"] if c["result"] == "FAIL"]
    assert failed and (code is None or failed[0].get("code") == code)


def test_the_exposure_limit_counts_the_customers_other_ach_credits_today(service, db, monkeypatch):
    _clock(monkeypatch, 9, 0)
    monkeypatch.setenv("ACH_EXPOSURE_LIMIT_CENTS", str(60_000))      # $600
    _send(service, amount=250.0)
    _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    with pytest.raises(ValueError, match="exposure limit"):
        _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550002"}))


def test_a_wire_is_unchanged_by_the_ach_checks(service, db):
    wire = _initiate(service, creditor_account_ref=None, creditor_party=EXTERNAL_CREDITOR,
                     payment_rail="WIRE")
    names = {c["name"] for c in joined(db, db["payments"].find_one({"paymentId": wire["paymentId"]}))["checks"]}
    assert not any(n.startswith("ach_") for n in names)
