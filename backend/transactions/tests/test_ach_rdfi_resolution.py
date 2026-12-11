"""ACH phase 6.10: resolving incoming-ACH exceptions, and the read models over them.

`resolve_exception` and `resolve_uta` read the real clock, so the tests that depend on a return
deadline pin it through `payments_service.datetime`. The fakes apply no validator and no real unique
scope: the closed exceptions and the new check are hand-checked against the specs in
`test_ach_rdfi_returns` (same writer) and here.
"""

import json
from datetime import datetime
from pathlib import Path

import pytest

from contexts.payment_rail.adapters import ach_inbound_scenarios as scenarios
from contexts.payment_rail.application import (
    ach_inbound_processing as inbound, ach_inbound_settlement as settlement,
)
from process.exceptions import ExceptionActionNotLegal, ExceptionConflict
from services import payments_service, workflow_read_service as read
from tests._ach_inbound_support import (  # noqa: F401  (db and service are fixtures)
    NOW, NOW_ET, SETTLES, WINDOW, account, check_results, db, deliver, exceptions, execution_of, payment_for,
    service, set_available, states,
)
from tests.test_ach_inbound_entries import a_r3  # noqa: F401  (a fixture)
from tests.test_ach_inbound_settlement import balance, credit, position, settle
from tests.test_ach_rdfi_noc import SAVINGS, noc_executions
from tests.test_ach_rdfi_returns import AFTER_DEADLINE, held_debit, reread, return_executions
from tests.test_v14_entry_points import call, main

ACTOR = "payments-operations"


@pytest.fixture
def clock(monkeypatch):
    """`clock(when)` pins the service's `datetime.now`."""
    def pin(when):
        class Pinned(datetime):
            @classmethod
            def now(cls, tz=None):
                return when
        monkeypatch.setattr(payments_service, "datetime", Pinned)
    pin(NOW)
    return pin


def only_hold(db, category="ACH_INBOUND_HELD"):
    [exc] = exceptions(db, category)
    return exc


def resolve(service, exc, action, **over):
    return service.resolve_exception(exc["exceptionId"], action=action, **over)


# --- the legal table ---------------------------------------------------------------------------

@pytest.mark.parametrize("action", ["RETURN_FUNDS", "REVERSE_POSTING", "ACCEPT_DISCREPANCY",
                                    "REQUEST_RETRANSMISSION", "RETRY_SETTLEMENT",
                                    "ESCALATE_TO_CORRESPONDENT"])
def test_a_held_entry_refuses_every_action_outside_its_table(db, service, action):
    held_debit(db, service)
    with pytest.raises(ExceptionActionNotLegal):
        resolve(service, only_hold(db), action)
    assert only_hold(db)["status"] == "OPEN"


@pytest.mark.parametrize("action", ["RETURN", "RETRY_POSTING", "RETURN_FUNDS", "REVERSE_POSTING",
                                    "ACCEPT_DISCREPANCY"])
def test_an_incomplete_file_refuses_every_action_outside_its_table(db, service, a_r3, action):
    with pytest.raises(ExceptionActionNotLegal):
        resolve(service, only_hold(db, "ACH_FILE_INCOMPLETE"), action)
    assert only_hold(db, "ACH_FILE_INCOMPLETE")["status"] == "OPEN"


def test_dismiss_is_legal_for_both_inbound_categories(db, service, clock):
    held_debit(db, service)
    assert resolve(service, only_hold(db), "DISMISS")["status"] == "DISMISSED"


def test_dismiss_closes_an_incomplete_file(db, service, a_r3):
    closed = resolve(service, only_hold(db, "ACH_FILE_INCOMPLETE"), "DISMISS")
    assert closed["status"] == "DISMISSED" and closed["resolution"]["by"] == ACTOR


def test_the_generic_route_refuses_return_on_a_uta_and_the_wrong_action_is_422(db, service, monkeypatch):
    monkeypatch.setattr(main.app.state, "payments_service", service)
    deliver(service, [credit(account_number="000999111", amount_cents=70_000)])
    uta = only_hold(db, "UTA")
    status, _ = call("POST", f"/workflow/exceptions/{uta['exceptionId']}/resolve",
                     {"action": "RETURN", "returnCode": "R03"})
    assert status == 422 and uta["status"] == "OPEN"
    held_debit(db, service)
    status, _ = call("POST", f"/workflow/exceptions/{only_hold(db)['exceptionId']}/resolve",
                     {"action": "REVERSE_POSTING"})
    assert status == 422


# --- RETURN ------------------------------------------------------------------------------------

def test_return_sends_the_proposed_code_and_resolves_the_hold(db, service, clock):
    payment = held_debit(db, service)

    closed = resolve(service, only_hold(db), "RETURN", note="customer short")

    assert reread(db, payment)["status"] == "RETURNED"
    [sent] = return_executions(db)
    assert sent["returnReasonCode"] == "R01"                        # the hold's proposal, no code given
    assert closed["status"] == "RESOLVED" and closed["resolution"]["action"] == "RETURN"
    assert closed["resolution"]["by"] == ACTOR and closed["resolution"]["note"] == "customer short"
    assert "ach_rdfi_return_sent" in check_results(db, payment)


def test_return_takes_an_explicit_code(db, service, clock):
    held_debit(db, service)
    resolve(service, only_hold(db), "RETURN", return_code="R16")
    assert return_executions(db)[0]["returnReasonCode"] == "R16"


def test_a_late_return_is_refused_and_the_exception_stays_open(db, service, clock):
    payment = held_debit(db, service)
    clock(AFTER_DEADLINE)

    with pytest.raises(ExceptionConflict, match="deadline 2026-12-16"):
        resolve(service, only_hold(db), "RETURN")

    assert only_hold(db)["status"] == "OPEN" and return_executions(db) == []
    assert reread(db, payment)["status"] == "FINAL_VALIDATED"


def test_an_illegal_code_is_422_and_leaves_the_exception_open(db, service, clock):
    held_debit(db, service)
    with pytest.raises(ExceptionActionNotLegal):
        resolve(service, only_hold(db), "RETURN", return_code="R29")      # CCD only; this is PPD
    assert only_hold(db)["status"] == "OPEN"


def test_return_without_a_code_or_a_proposal_is_refused(db, service, clock):
    deliver(service, [credit(account_number="716974731")])
    # a hold with no proposed code (a duplicate conflict, say), written by hand
    db["exceptions"].insert_one({"exceptionId": "EXC-x", "paymentId": payment_for(db, "716974731")["paymentId"],
                     "category": "ACH_INBOUND_HELD", "status": "OPEN", "detail": {}})
    with pytest.raises(ExceptionActionNotLegal, match="needs a returnCode"):
        service.resolve_exception("EXC-x", action="RETURN")


def test_return_through_the_route_with_a_code(db, service, monkeypatch, clock):
    monkeypatch.setattr(main.app.state, "payments_service", service)
    payment = held_debit(db, service)
    status, body = call("POST", f"/workflow/exceptions/{only_hold(db)['exceptionId']}/resolve",
                        {"action": "RETURN", "returnCode": "R01", "note": "short"})
    assert status == 200 and body["status"] == "RESOLVED"
    assert reread(db, payment)["status"] == "RETURNED"


def test_a_late_return_through_the_route_is_409(db, service, monkeypatch, clock):
    monkeypatch.setattr(main.app.state, "payments_service", service)
    held_debit(db, service)
    clock(AFTER_DEADLINE)
    status, body = call("POST", f"/workflow/exceptions/{only_hold(db)['exceptionId']}/resolve",
                        {"action": "RETURN"})
    assert status == 409 and "stays open" in body["detail"]


# --- RETRY_POSTING -----------------------------------------------------------------------------

def test_retry_before_the_window_settles_queues_the_entry_and_settlement_posts_it(db, service, clock):
    payment = held_debit(db, service)                # $9,800 against $6,300: held at arrival
    set_available(db, "989800989", 10_000.0)

    closed = resolve(service, only_hold(db), "RETRY_POSTING")

    assert closed["status"] == "RESOLVED" and closed["resolution"]["action"] == "RETRY_POSTING"
    assert execution_of(db, payment)["status"] == "QUEUED"
    assert execution_of(db, payment)["heldCause"] is None
    assert reread(db, payment)["status"] == "FINAL_VALIDATED" and db["transactions"].docs == []
    assert position(db, "DEBIT")["heldAmountCents"] == 0
    assert check_results(db, payment)["ach_posting_retried"] == "PASS"

    settle(service, "DEBIT")
    assert reread(db, payment)["status"] == "SETTLED"
    assert balance(db, "989800989")["available"] == 200.0


def test_retry_after_the_window_settled_posts_in_the_same_step(db, service, clock):
    set_available(db, "989800989", 10_000.0)
    deliver(service, scenarios.a_c3()["debit"])
    payment = payment_for(db, "989800989")
    set_available(db, "989800989", 100.0)
    settle(service, "DEBIT")                         # re-check at settlement holds it
    exc = only_hold(db)
    assert execution_of(db, payment)["status"] == "HELD" and exc["source"]["stage"] == "6 post"
    set_available(db, "989800989", 10_000.0)

    resolve(service, exc, "RETRY_POSTING")

    assert reread(db, payment)["status"] == "SETTLED"
    assert execution_of(db, payment)["status"] == "SETTLED"
    assert balance(db, "989800989")["available"] == 200.0
    [txn] = db["transactions"].docs
    assert txn["settlementCreditOf"] == payment["paymentId"]
    assert only_hold(db)["status"] == "RESOLVED"


def test_retry_still_works_after_the_return_deadline_while_return_is_refused(db, service, clock):
    payment = held_debit(db, service)
    set_available(db, "989800989", 10_000.0)
    clock(AFTER_DEADLINE)
    exc = only_hold(db)

    with pytest.raises(ExceptionConflict):
        resolve(service, exc, "RETURN")
    assert exc["status"] == "OPEN"

    assert resolve(service, exc, "RETRY_POSTING")["status"] == "RESOLVED"
    assert execution_of(db, payment)["status"] == "QUEUED"


def test_a_retry_that_still_holds_changes_nothing(db, service, clock):
    payment = held_debit(db, service)                # funds are still short

    with pytest.raises(ExceptionConflict, match="still cannot be applied"):
        resolve(service, only_hold(db), "RETRY_POSTING")

    assert only_hold(db)["status"] == "OPEN" and execution_of(db, payment)["status"] == "HELD"
    assert check_results(db, payment).get("ach_posting_retried") is None


def test_a_failed_posting_rolls_the_retry_back_and_the_exception_stays_open(
        db, service, clock, monkeypatch):
    set_available(db, "989800989", 10_000.0)
    deliver(service, scenarios.a_c3()["debit"])
    payment = payment_for(db, "989800989")
    set_available(db, "989800989", 100.0)
    settle(service, "DEBIT")
    set_available(db, "989800989", 10_000.0)
    monkeypatch.setattr(settlement, "_recheck",
                        lambda *a, **kw: {"outcome": "QUEUE", "cause": None, "nocPending": None,
                                          "proposedReturnCode": None, "returnDeadline": None})
    set_available(db, "989800989", 50.0)             # a stale re-check; the guarded move refuses

    with pytest.raises(ExceptionConflict):
        resolve(service, only_hold(db), "RETRY_POSTING")

    assert only_hold(db)["status"] == "OPEN"
    assert execution_of(db, payment)["status"] == "HELD" and db["transactions"].docs == []
    assert balance(db, "989800989")["available"] == 50.0


def test_a_held_row_8_entry_applied_by_retry_sends_one_noc(db, service, clock):
    account(db, SAVINGS)["status"] = "DORMANT"
    deliver(service, [credit(account_number=SAVINGS, amount_cents=40_000)])
    payment = payment_for(db, SAVINGS)
    settle(service)                                   # the hold stays held through the settlement
    assert execution_of(db, payment)["status"] == "HELD" and noc_executions(db) == []
    account(db, SAVINGS)["status"] = "ACTIVE"
    before = balance(db, SAVINGS)["available"]

    resolve(service, only_hold(db), "RETRY_POSTING")

    assert reread(db, payment)["status"] == "SETTLED"
    assert balance(db, SAVINGS)["available"] == before + 400.0
    [sent] = noc_executions(db)
    assert sent["changeCode"] == "C05" and sent["correctedData"] == {"transactionCode": "32"}
    assert execution_of(db, payment)["nocPending"]["changeCode"] == "C05"
    settle(service)                                   # a re-run sends nothing more
    assert len(noc_executions(db)) == 1


# --- UTA on ACH --------------------------------------------------------------------------------

def test_repair_assigns_the_account_and_queues_the_entry(db, service, clock):
    deliver(service, [credit(account_number="000999111", amount_cents=70_000)])
    payment = payment_for(db, "000999111")
    uta = only_hold(db, "UTA")
    target = account(db, "716974731")

    closed = service.resolve_uta(uta["exceptionId"], action="REPAIR",
                                 matched_account_id=target["accountId"], note="confirmed by phone")

    assert closed["status"] == "RESOLVED" and closed["resolution"]["action"] == "REPAIR"
    repaired = reread(db, payment)
    assert repaired["status"] == "FINAL_VALIDATED"
    assert states(db, repaired)[-4:] == ["RECEIVED", "VALIDATED", "ENRICHED", "FINAL_VALIDATED"]
    assert repaired["creditor"]["accountId"] == target["accountId"]
    assert repaired["achDetails"]["receiver"]["accountNumber"] == "716974731"
    assert repaired["achDetails"]["receiver"]["accountType"] == "CHECKING"
    assert execution_of(db, payment)["status"] == "QUEUED"
    before = balance(db, "716974731")["available"]
    settle(service)
    assert balance(db, "716974731")["available"] == before + 700.0


def test_repair_to_an_account_that_cannot_be_applied_leaves_the_uta_open(db, service, clock):
    deliver(service, [credit(account_number="000999111", amount_cents=70_000)])
    uta = only_hold(db, "UTA")
    account(db, "716974731")["status"] = "CLOSED"

    with pytest.raises(ExceptionConflict, match="still cannot be applied"):
        service.resolve_uta(uta["exceptionId"], action="REPAIR",
                            matched_account_id=account(db, "716974731")["accountId"])

    assert uta["status"] == "OPEN" and payment_for(db, "000999111")["status"] == "RECEIVED"


def test_repair_to_an_unknown_account_is_refused(db, service, clock):
    deliver(service, [credit(account_number="000999111")])
    with pytest.raises(ExceptionConflict):
        service.resolve_uta(only_hold(db, "UTA")["exceptionId"], action="REPAIR",
                            matched_account_id="ACC-nope")


def test_uta_return_sends_r03_through_the_ach_path(db, service, clock):
    deliver(service, [credit(account_number="000999111", amount_cents=70_000)])
    payment = payment_for(db, "000999111")

    closed = service.resolve_uta(only_hold(db, "UTA")["exceptionId"], action="RETURN",
                                 return_reason_code="R03")

    assert closed["status"] == "RESOLVED" and closed["resolution"]["action"] == "RETURN"
    assert reread(db, payment)["status"] == "RETURNED"
    assert return_executions(db)[0]["returnReasonCode"] == "R03"


def test_a_late_uta_return_is_409_through_the_uta_route(db, service, monkeypatch, clock):
    monkeypatch.setattr(main.app.state, "payments_service", service)
    deliver(service, [credit(account_number="000999111")])
    clock(AFTER_DEADLINE)
    status, body = call("POST", f"/workflow/exceptions/{only_hold(db, 'UTA')['exceptionId']}/uta",
                        {"action": "RETURN", "returnReasonCode": "R03"})
    assert status == 409 and "stays open" in body["detail"]


# --- REQUEST_RETRANSMISSION --------------------------------------------------------------------

def test_a_retransmission_request_is_recorded_and_the_exception_stays_open(db, service, a_r3):
    exc = only_hold(db, "ACH_FILE_INCOMPLETE")

    updated = resolve(service, exc, "REQUEST_RETRANSMISSION", note="please resend")

    assert updated["status"] == "OPEN" and updated["resolution"] is None
    assert updated["retransmissionRequest"]["by"] == ACTOR
    assert updated["retransmissionRequest"]["note"] == "please resend"
    assert len(db["payments"].docs) == 411            # nothing else moved
    spec = json.loads((Path(__file__).resolve().parents[1] / "data" / "exceptions_schema.json").read_text())
    declared = spec["validator"]["$jsonSchema"]["properties"]["retransmissionRequest"]["properties"]
    assert set(updated["retransmissionRequest"]) <= set(declared)       # the fakes apply no validator


def test_the_retransmitted_file_still_resolves_the_requested_exception(db, service, a_r3):
    resolve(service, only_hold(db, "ACH_FILE_INCOMPLETE"), "REQUEST_RETRANSMISSION")
    whole = service.ach_gateway.retransmit(
        scenarios.a_r3(), window=WINDOW, settlement_date=SETTLES, now_et=NOW_ET, scenario="A-R3")

    inbound.receive(service, whole.text, now=NOW, delivery=whole.delivery)

    closed = only_hold(db, "ACH_FILE_INCOMPLETE")
    assert closed["status"] == "RESOLVED" and closed["resolution"]["action"] == "RETRANSMISSION_RECEIVED"
    assert closed["retransmissionRequest"]["by"] == ACTOR


# --- the read models ---------------------------------------------------------------------------

class Connection:
    """The read service's `get_collection(db_name, name)` over the fake database."""

    def __init__(self, db):
        self.db = db

    def get_collection(self, _db_name, name):
        return self.db[name]


def ach_view(db, payment):
    executions = [e for e in db["paymentExecutions"].docs if e["paymentId"] == payment["paymentId"]]
    return read._ach_view(Connection(db), "leafy_bank_bian", payment, executions)


def test_a_held_entrys_read_model_carries_the_deadline_and_the_evidence(db, service):
    set_available(db, "989800989", 6300.0)
    scenario = scenarios.a_c3()
    deliver(service, scenario["credit"], window="NEXT_DAY", settles="2026-12-18")
    deliver(service, scenario["debit"], modifier="B")
    payment = next(p for p in db["payments"].docs if p["achDetails"]["direction"] == "DEBIT")

    inbound = ach_view(db, payment)["inbound"]

    assert inbound["direction"] == "DEBIT" and inbound["queueStatus"] == "HELD"
    assert inbound["achFileId"] == payment["achDetails"]["achFileId"]
    assert inbound["window"] == "SAME_DAY_1" and inbound["settlementDate"] == SETTLES
    assert inbound["decision"] == "HOLD" and inbound["heldCause"] == "INSUFFICIENT_FUNDS"
    assert inbound["proposedReturnCode"] == "R01" and inbound["returnDeadline"] == "2026-12-16"
    assert inbound["evidence"]["shortfallCents"] == 350_000
    assert inbound["evidence"]["pendingCredits"][0]["arrivesBeforeDeadline"] is False


def test_a_queued_entry_has_no_hold_evidence(db, service):
    deliver(service, [credit()])
    inbound = ach_view(db, payment_for(db, "716974731"))["inbound"]
    assert inbound["queueStatus"] == "QUEUED" and inbound["decision"] == "QUEUE"
    assert inbound["heldCause"] is None and inbound["evidence"] is None


def test_the_read_model_shows_the_return_leafy_sent(db, service, clock):
    payment = held_debit(db, service)
    resolve(service, only_hold(db), "RETURN")

    view = ach_view(db, reread(db, payment))

    assert view["rdfiReturn"]["returnReasonCode"] == "R01" and view["rdfiReturn"]["direction"] == "OUTBOUND"
    assert view["rdfiNoc"] is None
    assert view["inbound"]["queueStatus"] == "HELD"


def test_the_read_model_shows_the_noc_leafy_sent(db, service):
    deliver(service, [credit(account_number=SAVINGS, amount_cents=40_000)])
    settle(service)

    view = ach_view(db, payment_for(db, SAVINGS))

    assert view["rdfiNoc"]["changeCode"] == "C05" and view["rdfiReturn"] is None
    assert view["inbound"]["queueStatus"] == "SETTLED"


def test_an_originated_payment_has_no_rdfi_view(db):
    db["payments"].insert_one({"paymentId": "PAY-out", "rail": "ACH", "direction": "OUTBOUND",
                               "achDetails": {"window": "SAME_DAY_1"}})
    view = read._ach_view(Connection(db), "leafy_bank_bian", db["payments"].docs[0], [])
    assert "inbound" not in view and "rdfiReturn" not in view


def test_the_file_read_model_shows_contents_problems_and_the_retransmission_link(
        db, service, a_r3, monkeypatch):
    monkeypatch.setattr(main.app.state, "payments_service", service)
    original_id = db["achFiles"].docs[0]["achFileId"]
    status, body = call("GET", f"/PaymentRail/Ach/Files/{original_id}")
    assert status == 200
    assert body["contents"]["entries"] == 411 and {p["kind"] for p in body["problems"]} == {
        "CONTROL", "MALFORMED_ENTRY"}
    assert body.get("retransmissionOf") is None

    whole = service.ach_gateway.retransmit(
        scenarios.a_r3(), window=WINDOW, settlement_date=SETTLES, now_et=NOW_ET, scenario="A-R3")
    inbound.receive(service, whole.text, now=NOW, delivery=whole.delivery)
    second_id = db["achFiles"].docs[1]["achFileId"]
    status, body = call("GET", f"/PaymentRail/Ach/Files/{second_id}")
    assert status == 200 and body["retransmissionOf"] == original_id and not body.get("problems")
