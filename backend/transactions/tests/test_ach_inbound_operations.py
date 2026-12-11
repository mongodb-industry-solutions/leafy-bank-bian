"""ACH phase 6.12: the operator routes for incoming files, the worker, and A-C3 / A-R3 end to end.

Everything is driven through the HTTP routes the demo uses. The fakes apply no validator, no
composite unique index and no isolation; the live runner (`run_ach_inbound_scenario.py`) is what proves
those on real Mongo. The FILE reconciliation item (A-R3) is the ledger's, tested in
`ledger/tests/test_ach_inbound_reconciliation.py`.
"""

from datetime import timedelta

import pytest

from contexts.payment_rail.adapters import ach_inbound_scenarios as scenarios
from contexts.payment_rail.application import ach_inbound_simulation as simulation
from contexts.payment_rail.domain import ach_file_documents as files
from contexts.payment_rail.domain.nacha_parser import parse
from tests._ach_inbound_support import (  # noqa: F401  (db and service are fixtures)
    NOW, NOW_ET, SETTLES, WINDOW, account, db, deliver, exceptions, execution_of, inbound_positions,
    payment_for, service, set_available, without_rollback,
)
from tests.test_ach_inbound_settlement import CLEARING, balance
from tests.test_v14_entry_points import call, main
from workers import ach_window_worker

AS_OF = "2026-12-15T14:30:00+00:00"
BASE = "/PaymentRail/Ach/Inbound"


@pytest.fixture
def api(service, monkeypatch):
    monkeypatch.setattr(main.app.state, "payments_service", service)
    return service


def simulate(**body):
    return call("POST", f"{BASE}/Simulate", {"window": WINDOW, "settlementDate": SETTLES,
                                              "asOf": AS_OF, **body})


def settle(direction="CREDIT", window=WINDOW, settles=SETTLES, **body):
    return call("POST", f"{BASE}/Settlement/Run", {
        "window": window, "settlementDate": settles, "direction": direction, "asOf": AS_OF, **body})


def only_hold(db, category):
    [exc] = exceptions(db, category)
    return exc


# --- Simulate ----------------------------------------------------------------------------------

def test_simulate_delivers_a_named_scenario(db, api):
    status, body = simulate(scenario="PAYROLL")

    assert status == 200 and body["status"] == "PROCESSED" and len(body["entries"]["queued"]) == 5
    assert len(db["payments"].docs) == 5
    [position] = inbound_positions(db)
    assert position["expectedAmountCents"] == 629_625 and position["entryCount"] == 5


def test_simulate_delivers_caller_entries_in_camel_case(db, api):
    status, body = simulate(entries=[{
        "originatorOdfiId": "11122233", "companyName": "ABC MFG INC", "companyId": "1123456789",
        "secCode": "PPD", "transactionCode": "22", "accountNumber": "716974731",
        "amountCents": 5_000, "individualName": "GRACE HOPPER"}])

    assert status == 200 and len(body["entries"]["queued"]) == 1
    assert payment_for(db, "716974731")["amount"] == 50.0


def test_a_replaced_originator_gives_a_repeat_run_fresh_traces(db, api):
    first = simulate(scenario="PAYROLL", originatorOdfiId="90000010")[1]
    again = simulate(scenario="PAYROLL", originatorOdfiId="90000020")[1]

    assert len(first["entries"]["queued"]) == len(again["entries"]["queued"]) == 5
    assert len(db["payments"].docs) == 10
    assert {p["achDetails"]["traceNumber"][:8] for p in db["payments"].docs} == {"90000010", "90000020"}


def test_simulate_refuses_a_request_that_names_both_or_neither_source(api):
    entry = {"originatorOdfiId": "11122233", "companyName": "X", "companyId": "1", "secCode": "PPD",
             "transactionCode": "22", "accountNumber": "716974731", "amountCents": 1}
    assert simulate(scenario="PAYROLL", entries=[entry])[0] == 422
    assert simulate()[0] == 422
    assert simulate(scenario="NOT-A-SCENARIO")[0] == 422
    assert call("POST", f"{BASE}/Simulate", {"scenario": "PAYROLL", "window": "SAME_DAY_9",
                                              "settlementDate": SETTLES})[0] == 422


def test_a_file_with_no_entries_the_simulator_can_build_is_a_422(api):
    entry = {"originatorOdfiId": "11122233", "companyName": "X", "companyId": "1", "secCode": "PPD",
             "transactionCode": "22", "accountNumber": "716974731", "amountCents": 0}
    assert simulate(entries=[entry])[0] == 422                      # amount must be positive


# --- Receive -----------------------------------------------------------------------------------

def test_receive_takes_a_raw_nacha_file_once(db, api):
    text = api.ach_gateway.inbound_file(
        scenarios.happy_payroll(), window=WINDOW, settlement_date=SETTLES, now_et=NOW_ET).text
    body = {"text": text, "window": WINDOW, "settlementDate": SETTLES, "asOf": AS_OF}

    status, first = call("POST", f"{BASE}/Receive", body)
    status_again, again = call("POST", f"{BASE}/Receive", body)

    assert status == status_again == 200
    assert first["duplicate"] is False and len(first["entries"]["queued"]) == 5
    assert again["duplicate"] is True and len(db["payments"].docs) == 5


def test_receive_refuses_text_that_is_not_a_nacha_file(api):
    status, body = call("POST", f"{BASE}/Receive", {
        "text": "not a file", "window": WINDOW, "settlementDate": SETTLES})
    assert status == 422 and "Not a readable NACHA file" in body["detail"]


def test_receive_refuses_an_unknown_window_and_a_missing_envelope(api):
    assert call("POST", f"{BASE}/Receive", {"text": "x", "window": "NOON",
                                             "settlementDate": SETTLES})[0] == 422
    assert call("POST", f"{BASE}/Receive", {"text": "x"})[0] == 422


# --- Settlement/Run ------------------------------------------------------------------------------

def test_the_settlement_route_posts_the_queued_entries_once(db, api):
    simulate(scenario="PAYROLL")
    before = balance(db, "716974731")["available"]

    status, first = settle()
    status_again, second = settle()

    assert status == status_again == 200 and first["outcome"] == "MATCHED"
    assert len(first["settled"]) == 5 and second["alreadySettled"] is True and second["settled"] == []
    assert balance(db, "716974731")["available"] == before + 1_250.0
    assert len(db["transactions"].docs) == 5


def test_the_settlement_route_answers_404_for_a_window_nothing_arrived_in(api):
    assert settle()[0] == 404


def test_the_settlement_route_refuses_an_unknown_outcome(api):
    assert settle(outcome="BOGUS")[0] == 422


def test_a_delayed_advice_leaves_the_window_pending(db, api):
    simulate(scenario="PAYROLL")

    status, body = settle(outcome="DELAYED")

    assert status == 200 and body["outcome"] == "DELAYED" and body["settled"] == []
    assert inbound_positions(db)[0]["settlementStatus"] == "PENDING"
    assert db["transactions"].docs == []


# --- Retransmit ----------------------------------------------------------------------------------

def test_retransmit_answers_404_for_an_unknown_file(api):
    assert call("POST", f"{BASE}/Retransmit", {"achFileId": "ACHF-nope"})[0] == 404


def test_retransmit_answers_409_for_a_file_that_is_complete(db, api):
    simulate(scenario="PAYROLL")
    [file_doc] = db["achFiles"].docs

    status, body = call("POST", f"{BASE}/Retransmit", {"achFileId": file_doc["achFileId"]})

    assert status == 409 and "nothing to retransmit" in body["detail"]


def test_retransmit_answers_422_for_a_file_not_built_from_a_named_scenario(db, api):
    entries = [{"originatorOdfiId": "11122233", "companyName": "ABC MFG INC", "companyId": "1123456789",
                "secCode": "PPD", "transactionCode": "22", "accountNumber": account_number,
                "amountCents": cents, "malformed": cents == 7_000}
               for account_number, cents in (("716974731", 5_000), ("828299311", 7_000))]
    simulate(entries=entries)
    only_hold(db, "ACH_FILE_INCOMPLETE")
    [file_doc] = db["achFiles"].docs

    status, body = call("POST", f"{BASE}/Retransmit", {"achFileId": file_doc["achFileId"]})

    assert status == 422 and "named scenario" in body["detail"]


def test_a_retransmission_that_arrives_after_the_gap_closed_is_a_409(db, api):
    without_rollback(db)
    simulate(scenario="A-R3")
    [file_doc] = db["achFiles"].docs
    call("POST", f"{BASE}/Retransmit", {"achFileId": file_doc["achFileId"], "asOf": AS_OF})

    status, _ = call("POST", f"{BASE}/Retransmit", {"achFileId": file_doc["achFileId"]})

    assert status == 409


# --- A-C3, end to end through the routes ----------------------------------------------------------

def test_a_c3_the_short_debit_holds_and_the_operator_return_sends_r01_with_nothing_posted(db, api):
    set_available(db, "989800989", 6_300.0)
    before = dict(balance(db, "989800989"))
    simulate(scenario="A-C3-CR", window="NEXT_DAY", settlementDate="2026-12-18")     # arrives first
    status, arrival = simulate(scenario="A-C3-DR", window=WINDOW)

    assert status == 200 and arrival["entries"]["held"][0]["cause"] == "INSUFFICIENT_FUNDS"
    hold = only_hold(db, "ACH_INBOUND_HELD")
    evidence = hold["detail"]["evidence"]
    assert hold["detail"]["proposedReturnCode"] == "R01"
    assert (evidence["availableCents"], evidence["amountCents"], evidence["shortfallCents"]) == (
        630_000, 980_000, 350_000)
    [late_credit] = evidence["pendingCredits"]
    assert late_credit["amountCents"] == 400_000 and late_credit["arrivesBeforeDeadline"] is False

    settled = settle("DEBIT")[1]                                  # the window settles; the hold posts nothing
    assert settled["settled"] == [] and db["transactions"].docs == []
    debit = next(p for p in db["payments"].docs if p["achDetails"]["direction"] == "DEBIT")

    status, sent = call("POST", f"{BASE}/Entries/{debit['paymentId']}/Return",
                        {"code": "R01", "asOf": AS_OF})

    assert status == 200 and sent["state"] == "RETURNED" and sent["returnCode"] == "R01"
    assert debit["status"] == "RETURNED" and hold["status"] == "RESOLVED"
    assert hold["resolution"]["action"] == "RETURN"
    [raw] = [m for m in db["canonicalJsonStorage"].docs if m["achFileId"] == sent["achFileId"]]
    [entry] = parse(raw["rawText"])["batches"][0]["entries"]
    assert entry["addenda"][0]["returnReasonCode"] == "R01" and entry["amountCents"] == 980_000
    assert balance(db, "989800989") == before and db["transactions"].docs == []      # nothing posted
    assert balance(db, CLEARING)["available"] == next(
        a for a in db["accounts"].docs if a["accountId"] == CLEARING)["balance"]["available"]


# --- A-R3, end to end through the routes ----------------------------------------------------------

def test_a_r3_the_gap_is_explained_the_retransmission_adds_only_the_missing_payment(db, api):
    without_rollback(db)
    status, arrival = simulate(scenario="A-R3")
    assert status == 200 and arrival["status"] == "RECEIVED" and len(arrival["entries"]["queued"]) == 411
    [original] = db["achFiles"].docs
    exc = only_hold(db, "ACH_FILE_INCOMPLETE")
    evidence = exc["detail"]["evidence"]
    assert evidence["stated"]["entryCount"] == 412 and evidence["parsed"]["entryCount"] == 411
    assert evidence["explainedDifference"] == {"entryCount": 1, "totalCreditCents": 2_280_000,
                                               "totalDebitCents": 0}
    assert (exc["detail"]["expectedAmount"], exc["detail"]["actualAmount"]) == (2_418_900.0, 2_396_100.0)
    assert "$22,800.00" in exc["detail"]["discrepancyReason"]

    resolved = call("POST", f"/workflow/exceptions/{exc['exceptionId']}/resolve",
                    {"action": "REQUEST_RETRANSMISSION", "note": "please resend"})
    assert resolved[0] == 200 and exc["status"] == "OPEN" and exc["retransmissionRequest"]["note"]

    first_run = settle()[1]                                        # the 411 post
    assert len(first_run["settled"]) == 411 and len(db["transactions"].docs) == 411
    start = {a["accountId"]: a["balance"]["available"] for a in db["accounts"].docs}

    status, whole = call("POST", f"{BASE}/Retransmit", {"achFileId": original["achFileId"],
                                                        "asOf": AS_OF})

    assert status == 200 and whole["status"] == "PROCESSED" and len(whole["entries"]["alreadyReceived"]) == 411
    assert len(db["payments"].docs) == 412 and len(db["transactions"].docs) == 411    # nothing posted twice
    assert exc["status"] == "RESOLVED" and exc["resolution"]["action"] == "RETRANSMISSION_RECEIVED"
    assert {a["accountId"]: a["balance"]["available"] for a in db["accounts"].docs} == start
    [original_now, retransmitted] = db["achFiles"].docs
    assert original_now["status"] == "PROCESSED" and retransmitted["retransmissionOf"] == original["achFileId"]
    missing = next(p for p in db["payments"].docs if p["amount"] == 22_800.0)
    assert missing["achDetails"]["achFileId"] == retransmitted["achFileId"]

    second_run = call("POST", f"{BASE}/Settlement/Run", {
        "window": WINDOW, "settlementDate": SETTLES, "asOf": "2026-12-15T14:40:00+00:00"})[1]
    assert len(second_run["settled"]) == 1 and len(db["transactions"].docs) == 412
    keys = [t["settlementCreditOf"] for t in db["transactions"].docs]
    assert len(keys) == len(set(keys)) == 412
    assert sum(a["balance"]["available"] - start[a["accountId"]] for a in db["accounts"].docs
               if a["accountId"] != "ACC-CLEARING-ACH") == pytest.approx(22_800.0)


# --- the worker ----------------------------------------------------------------------------------

def test_a_cycle_settles_a_due_inbound_position_once(db, service):
    deliver(service, scenarios.happy_payroll())
    early = ach_window_worker.run_cycle(service, now=NOW)                  # 09:30 ET, before 13:00
    assert early["inboundSettlements"] == [] and len(db["transactions"].docs) == 0

    due = ach_window_worker.run_cycle(service, now=NOW + timedelta(hours=4))        # 13:30 ET
    [result] = due["inboundSettlements"]
    assert result["outcome"] == "MATCHED" and len(result["settled"]) == 5
    assert len(db["transactions"].docs) == 5

    quiet = ach_window_worker.run_cycle(service, now=NOW + timedelta(hours=5))
    assert quiet["inboundSettlements"] == [] and len(db["transactions"].docs) == 5


def test_a_cycle_retries_a_settled_inbound_position_that_still_has_payments_pending(db, service):
    deliver(service, scenarios.happy_payroll())
    position = inbound_positions(db)[0]
    position.update(settlementStatus="SETTLED", outcome="MATCHED", actualAmountCents=629_625,
                    paymentsPending=True)

    cycle = ach_window_worker.run_cycle(service, now=NOW + timedelta(hours=5))

    [result] = cycle["inboundSettlements"]
    assert result["alreadySettled"] is True and len(result["settled"]) == 5
    assert inbound_positions(db)[0]["paymentsPending"] is False


def test_a_cycle_waits_for_a_delayed_inbound_advice_to_come_due(db, service):
    deliver(service, scenarios.happy_payroll())
    from contexts.payment_rail.application import ach_inbound_settlement
    from tests.test_ach_inbound_settlement import DAY
    ach_inbound_settlement.run_settlement(
        service, window=WINDOW, settlement_date=DAY, outcome="DELAYED", now=NOW + timedelta(hours=4))

    soon = ach_window_worker.run_cycle(service, now=NOW + timedelta(hours=4, minutes=5))
    later = ach_window_worker.run_cycle(service, now=NOW + timedelta(hours=5))

    assert soon["inboundSettlements"] == [] and len(later["inboundSettlements"]) == 1
    assert len(db["transactions"].docs) == 5
