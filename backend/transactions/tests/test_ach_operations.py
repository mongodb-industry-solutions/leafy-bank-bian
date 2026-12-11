"""ACH phase 4.11: operator routes, the opt-in worker, and the payment read model."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from services import workflow_read_service as read
from tests.test_ach_origination import clearing_account, _balance  # noqa: F401
from tests.test_ach_rejects import STALE
from tests.test_ach_stage_four import _ach, _send
from tests.test_payments_service import db, service  # noqa: F401
from tests.test_v14_entry_points import call, main
from workers import ach_window_worker as worker

ET = ZoneInfo("America/New_York")
SETTLES = date(2026, 12, 10)


def _at(hour, minute=0):
    return datetime(2026, 12, 10, hour, minute, tzinfo=ET).astimezone(timezone.utc)


@pytest.fixture
def api(service, monkeypatch):
    monkeypatch.setattr(main.app.state, "payments_service", service)
    return service


def _queue(service, *, stale=False):
    good = _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    other = _send(service, amount=300.0, ach=_ach(receiver={
        "accountNumber": "5550002", **({"routingNumber": STALE} if stale else {})}))
    return good, other


# --- routes --------------------------------------------------------------------

def test_the_window_route_runs_a_window_and_a_rerun_finds_nothing(api, db):
    _queue(api)
    body = {"window": "SAME_DAY_1", "settlementDate": "2026-12-10", "asOf": "2026-12-10T14:30:00+00:00"}
    status, first = call("POST", "/PaymentRail/Ach/Window/Run", body)
    assert status == 200 and first["entries"] == 2 and first["originated"] == 2
    status, second = call("POST", "/PaymentRail/Ach/Window/Run", body)
    assert status == 200 and second["entries"] == 0 and second["achFileId"] is None


def test_an_unknown_window_is_a_422(api):
    status, _ = call("POST", "/PaymentRail/Ach/Window/Run",
                     {"window": "SAME_DAY_9", "settlementDate": "2026-12-10"})
    assert status == 422


def test_the_file_reject_lever_rejects_the_whole_file(api, db):
    _queue(api)
    status, body = call("POST", "/PaymentRail/Ach/Window/Run", {
        "window": "SAME_DAY_1", "settlementDate": "2026-12-10",
        "asOf": "2026-12-10T14:30:00+00:00", "fileReject": "Operator down"})
    assert status == 200 and body["fileAccepted"] is False and body["reason"] == "Operator down"


def test_the_settlement_route_settles_the_window_after_the_run(api, db):
    _queue(api)
    call("POST", "/PaymentRail/Ach/Window/Run", {
        "window": "SAME_DAY_1", "settlementDate": "2026-12-10", "asOf": "2026-12-10T14:30:00+00:00"})
    status, body = call("POST", "/PaymentRail/Ach/Settlement/Run",
                        {"window": "SAME_DAY_1", "settlementDate": "2026-12-10"})
    assert status == 200 and body["outcome"] == "MATCHED" and len(body["settled"]) == 2


def test_settling_a_window_that_never_ran_is_a_404(api):
    status, _ = call("POST", "/PaymentRail/Ach/Settlement/Run",
                     {"window": "SAME_DAY_1", "settlementDate": "2026-12-10"})
    assert status == 404


def test_an_unknown_outcome_is_a_422(api):
    status, _ = call("POST", "/PaymentRail/Ach/Settlement/Run",
                     {"window": "SAME_DAY_1", "settlementDate": "2026-12-10", "outcome": "BOGUS"})
    assert status == 422


def test_reject_notices_for_an_unknown_file_are_a_404(api):
    status, _ = call("POST", "/PaymentRail/Ach/RejectNotices/Run", {"achFileId": "ACHF-nope"})
    assert status == 404


def test_the_files_routes_list_a_file_and_return_its_raw_text_and_parsed_json(api, db):
    _queue(api)
    _, run = call("POST", "/PaymentRail/Ach/Window/Run", {
        "window": "SAME_DAY_1", "settlementDate": "2026-12-10", "asOf": "2026-12-10T14:30:00+00:00"})
    status, listing = call("GET", "/PaymentRail/Ach/Files")
    assert status == 200 and [f["achFileId"] for f in listing["items"]] == [run["achFileId"]]
    status, detail = call("GET", f"/PaymentRail/Ach/Files/{run['achFileId']}")
    assert status == 200 and detail["rawText"].startswith("101") and detail["parsed"]["batches"]
    assert call("GET", "/PaymentRail/Ach/Files/ACHF-nope")[0] == 404


def test_the_resolve_route_accepts_reverse_posting_and_moves_the_money_back(api, db):
    _queue(api, stale=True)
    run = call("POST", "/PaymentRail/Ach/Window/Run", {
        "window": "SAME_DAY_1", "settlementDate": "2026-12-10", "asOf": "2026-12-10T14:30:00+00:00"})[1]
    call("POST", "/PaymentRail/Ach/RejectNotices/Run", {"achFileId": run["achFileId"]})
    before = _balance(db, "ACC-CLEARING-ACH")
    exception_id = db["exceptions"].docs[0]["exceptionId"]

    status, body = call("POST", f"/workflow/exceptions/{exception_id}/resolve",
                        {"action": "REVERSE_POSTING", "note": "approved"})

    assert status == 200 and body["status"] == "RESOLVED"
    assert _balance(db, "ACC-CLEARING-ACH") == before - 300.0
    status, _ = call("POST", f"/workflow/exceptions/{exception_id}/resolve", {"action": "REVERSE_POSTING"})
    assert status == 409


# --- the worker ----------------------------------------------------------------

@pytest.mark.parametrize("window, settles, hour, minute, due", [
    ("SAME_DAY_1", SETTLES, 10, 0, True),        # Leafy cutoff is 30 minutes before the 10:30 deadline
    ("SAME_DAY_1", SETTLES, 9, 59, False),
    ("NEXT_DAY", date(2026, 12, 11), 19, 30, True),     # cuts off the banking day before it settles
    ("NEXT_DAY", date(2026, 12, 11), 19, 29, False),
    ("NEXT_DAY", date(2026, 12, 14), 19, 30, False),    # a Friday file day for a Monday settlement
])
def test_window_due_follows_the_leafy_cutoff(window, settles, hour, minute, due):
    assert worker.window_due(window, settles, _at(hour, minute).astimezone(ET)) is due


def test_a_cycle_runs_a_due_window_delivers_notices_and_settles_short_by_the_rejected_entry(api, db):
    good, stale = _queue(api, stale=True)

    early = worker.run_cycle(api, now=_at(9, 30))
    assert early == {"windows": [], "rejectNotices": [], "settlements": []}

    cut = worker.run_cycle(api, now=_at(10, 5))
    assert [w["originated"] for w in cut["windows"]] == [2]
    assert cut["rejectNotices"][0]["rejected"] == [stale["paymentId"]]
    assert cut["settlements"] == []                                  # 13:00 has not come

    settled = worker.run_cycle(api, now=_at(13, 1))
    (result,) = settled["settlements"]
    assert result["expectedAmountCents"] == 55000 and result["actualAmountCents"] == 25000
    assert result["settled"] == [good["paymentId"]]

    quiet = worker.run_cycle(api, now=_at(13, 2))
    assert quiet == {"windows": [], "rejectNotices": [], "settlements": []}


def test_a_delayed_position_waits_for_its_advice_due_time(api, db):
    _queue(api)
    worker.run_cycle(api, now=_at(10, 5))
    from contexts.payment_settlement import ach_settlement
    ach_settlement.run_settlement(api, window="SAME_DAY_1", settlement_date=SETTLES,
                                  outcome="DELAYED", now=_at(13, 1))
    position = db["settlementPositions"].docs[0]
    assert not worker.settlement_due(position, _at(13, 20).astimezone(ET))
    assert worker.settlement_due(position, _at(13, 31).astimezone(ET))


def test_the_worker_is_off_unless_enabled(monkeypatch):
    monkeypatch.delenv("ACH_WINDOW_WORKER_ENABLED", raising=False)
    assert worker.enabled() is False
    monkeypatch.setenv("ACH_WINDOW_WORKER_ENABLED", "1")
    assert worker.enabled() is True


# --- read model ----------------------------------------------------------------

def _ach_conn(**over):
    from tests.test_workflow_read_service import FakeConnection, FakePayments, _payment
    payment = {**_payment("PAY-A1", rail="ACH", status="IN_PROGRESS"),
               "achDetails": {"window": "SAME_DAY_1", "settlementDate": "2026-12-10"}}
    entry = {"paymentId": "PAY-A1", "messageType": "nacha.entry", "status": "ACKNOWLEDGED",
             "achFileId": "ACHF-1", "traceNumber": "876543210000001", "attempt": 1}
    file_doc = {"achFileId": "ACHF-1", "status": "ACKNOWLEDGED"}
    position = {"rail": "ACH", "window": "SAME_DAY_1", "paymentIds": ["PAY-A1", "PAY-A2"],
                "settlementStatus": "PENDING"}
    return FakeConnection(FakePayments([payment]), executions=over.get("executions", [entry]),
                          positions=[position], ach_files=[file_doc])


def test_the_payment_view_carries_the_entry_the_file_and_the_window_position():
    view = read.get_payment(_ach_conn(), "db", "PAY-A1")

    assert view["ach"]["entry"]["traceNumber"] == "876543210000001"
    assert view["ach"]["file"]["achFileId"] == "ACHF-1"
    assert view["ach"]["position"]["window"] == "SAME_DAY_1"       # found by membership
    assert view["ach"]["window"] == "SAME_DAY_1"
    assert view["executions"] == []                                  # executions[] stays pacs.008 attempts


def test_an_ach_payment_with_no_entry_yet_still_loads():
    view = read.get_payment(_ach_conn(executions=[]), "db", "PAY-A1")
    assert view["ach"]["entry"] is None and view["ach"]["file"] is None


def test_a_non_ach_payment_has_no_ach_block():
    from tests.test_workflow_read_service import FakeConnection, FakePayments, _payment
    conn = FakeConnection(FakePayments([_payment("PAY-W1", rail="WIRE")]))
    assert read.get_payment(conn, "db", "PAY-W1")["ach"] is None
