"""ACH phase 6.7: the window's settlement posts what Leafy queued as RDFI.

The fakes run transactions serially, apply no composite unique index and no isolation. Two
simultaneous runs are simulated as far as that allows: the loser holds a stale read, its guarded
state claim fails and the transaction rolls back; the unique `settlementCreditOf` key is simulated
on the one field the fake supports. A real Mongo run proves the actual race (see the phase 6 report).
"""

import copy
from datetime import date, timedelta

import pytest

from contexts.payment_rail.adapters import ach_inbound_scenarios as scenarios
from contexts.payment_rail.application import (
    ach_inbound_processing as inbound, ach_inbound_settlement as settlement,
)
from contexts.payment_rail.ports.ach_gateway import AchInboundEntry
from contexts.payment_settlement import ach_position, ach_settlement
from tests._ach_inbound_support import (  # noqa: F401  (db and service are fixtures)
    NOW, NOW_ET, SETTLES, WINDOW, account, check_results, db, deliver, exceptions, execution_of,
    inbound_positions, payment_for, service, set_available, states, without_rollback,
)
from workers import ach_window_worker

DAY = date.fromisoformat(SETTLES)
CLEARING = "ACC-CLEARING-ACH"


def credit(**over):
    base = dict(originator_odfi_id="11122233", company_name="ABC MFG INC", company_id="1123456789",
                sec_code="PPD", transaction_code="22", account_number="716974731", amount_cents=125_000,
                individual_name="GRACE HOPPER", individual_id="EMP00001", description="PAYROLL")
    return AchInboundEntry(**{**base, **over})


def settle(service, direction="CREDIT", **over):
    return settlement.run_settlement(
        service, window=over.pop("window", WINDOW), settlement_date=DAY, direction=direction,
        now=over.pop("now", NOW), **over)


def balance(db, number_or_id):
    found = next(a for a in db["accounts"].docs
                 if number_or_id in (a["accountNumber"], a["accountId"]))
    return found["balance"]


def position(db, direction="CREDIT"):
    return next(p for p in inbound_positions(db) if p["direction"] == direction)


def touch_for_rollback(db):
    """The fake snapshots only collections that exist when a transaction opens."""
    for name in ("payments", "paymentExecutions", "paymentEvents", "exceptions", "transactions",
                 "notifications", "accounts"):
        db[name]


# --- a credit and a debit ---------------------------------------------------------------------

def test_a_credit_settles_through_accepted_and_in_progress_and_credits_the_customer(db, service):
    deliver(service, [credit()])
    before_customer, before_clearing = balance(db, "716974731")["available"], balance(db, CLEARING)["available"]

    result = settle(service)

    payment = payment_for(db, "716974731")
    assert result["settled"] == [payment["paymentId"]] and result["held"] == [] and result["failed"] == []
    assert states(db, payment)[-3:] == ["ACCEPTED", "IN_PROGRESS", "SETTLED"]
    assert payment["status"] == "SETTLED" and payment["lifecycle"]["settlementStatus"] == "SETTLED"
    assert payment["clearing"]["settlementAccountCode"] == "1121"     # what the ledger worker keys on
    assert payment["clearing"]["settlementDate"] == SETTLES
    assert balance(db, "716974731")["available"] == before_customer + 1250.0
    assert balance(db, CLEARING)["available"] == before_clearing - 1250.0
    assert execution_of(db, payment)["status"] == "SETTLED"
    assert check_results(db, payment)["ach_inbound_posted"] == "PASS"


def test_the_credit_is_one_inbound_transaction_from_clearing_to_the_customer(db, service):
    deliver(service, [credit()])
    settle(service)

    [txn] = db["transactions"].docs
    payment = payment_for(db, "716974731")
    assert txn["direction"] == "INBOUND" and txn["rail"] == "ACH" and txn["amount"] == 1250.0
    assert (txn["payer"]["accountId"], txn["payee"]["accountId"]) == (CLEARING, payment["creditor"]["accountId"])
    assert txn["settlementCreditOf"] == payment["paymentId"]
    assert payment["refs"]["transactionId"] == txn["txnId"]
    # the ledger derives the principal from each account's own gl code: Dr 1132 / Cr 2111
    assert account(db, "716974731")["gl"]["accountCode"] == "2111"
    assert next(a for a in db["accounts"].docs if a["accountId"] == CLEARING)["gl"]["accountCode"] == "1132"
    [note] = db["notifications"].docs
    assert note["eventType"] == "PaymentReceived" and "ABC MFG INC" in note["message"]
    assert note["recipient"]["customerId"] == payment["customerId"]


def test_a_debit_takes_the_customers_money_into_clearing(db, service):
    deliver(service, scenarios.ccd_debit())          # $4,850 against ABC's $2,500,000
    before_customer, before_clearing = balance(db, "310028841")["available"], balance(db, CLEARING)["available"]

    result = settle(service, "DEBIT")

    payment = payment_for(db, "310028841")
    assert result["settled"] == [payment["paymentId"]] and payment["status"] == "SETTLED"
    assert balance(db, "310028841")["available"] == before_customer - 4850.0
    assert balance(db, "310028841")["current"] == before_customer - 4850.0
    assert balance(db, CLEARING)["available"] == before_clearing + 4850.0
    [txn] = db["transactions"].docs
    assert txn["direction"] == "INBOUND"
    assert (txn["payer"]["accountId"], txn["payee"]["accountId"]) == ("ACC-acc10001", CLEARING)
    assert txn["settlementCreditOf"] == payment["paymentId"]
    [note] = db["notifications"].docs
    assert note["eventType"] == "PaymentMade" and "NORTHWIND LTD" in note["message"]
    assert note["recipient"]["customerId"] == "CUST-abc10001"


def test_a_debit_is_guarded_by_the_available_balance(db, service, monkeypatch):
    deliver(service, scenarios.ccd_debit())
    touch_for_rollback(db)
    set_available(db, "310028841", 100.0)
    monkeypatch.setattr(settlement, "_recheck",
                        lambda *a, **kw: {"outcome": "QUEUE", "cause": None})   # a stale re-check
    payment = payment_for(db, "310028841")
    position_doc = position(db, "DEBIT")

    with pytest.raises(settlement.FundsGone):
        settlement._post(service, position_doc, payment, NOW, None)

    assert balance(db, "310028841")["available"] == 100.0       # never negative, never moved
    assert db["transactions"].docs == [] and payment_for(db, "310028841")["status"] == "FINAL_VALIDATED"


def test_funds_that_vanish_between_the_recheck_and_the_move_turn_into_a_hold(db, service, monkeypatch):
    deliver(service, scenarios.ccd_debit())
    touch_for_rollback(db)
    set_available(db, "310028841", 100.0)
    real = settlement._recheck
    calls = []

    def stale_then_real(*args, **kw):
        calls.append(1)
        return ({"outcome": "QUEUE", "cause": None} if len(calls) == 1 else real(*args, **kw))
    monkeypatch.setattr(settlement, "_recheck", stale_then_real)

    result = settle(service, "DEBIT")

    assert result["held"] == [{"paymentId": payment_for(db, "310028841")["paymentId"],
                               "cause": "INSUFFICIENT_FUNDS"}]
    assert balance(db, "310028841")["available"] == 100.0 and db["transactions"].docs == []
    assert execution_of(db, payment_for(db, "310028841"))["status"] == "HELD"


# --- re-runs and simultaneous runs -------------------------------------------------------------

def test_a_second_run_of_a_settled_window_changes_nothing(db, service):
    deliver(service, [credit(), credit(account_number="828299311", amount_cents=98_050,
                                       individual_name="FRIDA KAHLO")])
    first = settle(service)
    snapshot = (copy.deepcopy(db["accounts"].docs), copy.deepcopy(db["transactions"].docs),
                copy.deepcopy(db["payments"].docs), copy.deepcopy(db["notifications"].docs))

    again = settle(service, now=NOW + timedelta(minutes=5))

    assert len(first["settled"]) == 2 and again["settled"] == [] and again["alreadySettled"] is True
    assert again["outcome"] == "MATCHED"
    assert (db["accounts"].docs, db["transactions"].docs, db["payments"].docs,
            db["notifications"].docs) == snapshot


def test_two_runs_that_read_the_same_queued_entry_post_it_once(db, service):
    """Both runs read the entry QUEUED; the second one's guarded FINAL_VALIDATED -> ACCEPTED claim
    finds it gone, its transaction rolls back before any money moves."""
    deliver(service, [credit()])
    touch_for_rollback(db)
    stale = payment_for(db, "716974731")
    position_doc = position(db)
    assert settlement._settle_one(service, position_doc, stale, NOW, None) == "settled"
    after_first = (copy.deepcopy(db["accounts"].docs), copy.deepcopy(db["transactions"].docs))

    assert settlement._settle_one(service, position_doc, stale, NOW, None) is None

    assert (db["accounts"].docs, db["transactions"].docs) == after_first and len(db["transactions"].docs) == 1


def test_the_unique_settlement_key_stops_a_second_money_move_even_past_the_state_claim(db, service):
    """`idx_txn_settlement_credit_of_unique`, simulated on the fake's one-field index: a rival's
    committed money move for this payment makes ours raise and roll back."""
    deliver(service, [credit()])
    touch_for_rollback(db)
    payment = payment_for(db, "716974731")
    db["transactions"].insert_one({"txnId": "TXN-rival", "settlementCreditOf": payment["paymentId"]})
    before = copy.deepcopy(db["accounts"].docs)

    result = settlement._settle_one(service, position(db), payment, NOW, None)

    assert result is None and db["accounts"].docs == before
    assert payment_for(db, "716974731")["status"] == "FINAL_VALIDATED"
    assert execution_of(db, payment)["status"] == "QUEUED"


def test_one_bad_entry_does_not_strand_the_rest_of_the_window(db, service, monkeypatch):
    deliver(service, scenarios.happy_payroll()[:3])
    real = settlement._move_money

    def flaky(db_, payment, now, session):
        if payment["achDetails"]["receiver"]["accountNumber"] == "828299311":
            raise RuntimeError("the receiver's account is missing")
        return real(db_, payment, now, session)
    monkeypatch.setattr(settlement, "_move_money", flaky)

    result = settle(service)

    assert len(result["settled"]) == 2 and result["incomplete"] is True
    assert [f["paymentId"] for f in result["failed"]] == [payment_for(db, "828299311")["paymentId"]]
    assert position(db)["paymentsPending"] is True
    monkeypatch.setattr(settlement, "_move_money", real)

    repaired = settle(service, now=NOW + timedelta(minutes=1))

    assert len(repaired["settled"]) == 1 and position(db)["paymentsPending"] is False
    assert len(db["transactions"].docs) == 3


# --- the re-check ---------------------------------------------------------------------------------

def test_a_debit_whose_funds_vanished_before_settlement_is_held_not_posted(db, service):
    deliver(service, scenarios.ccd_debit())
    set_available(db, "310028841", 1_000.0)          # a card payment cleared meanwhile
    before = copy.deepcopy(db["accounts"].docs)

    result = settle(service, "DEBIT")

    payment = payment_for(db, "310028841")
    assert result["settled"] == [] and result["held"][0]["cause"] == "INSUFFICIENT_FUNDS"
    assert db["accounts"].docs == before and db["transactions"].docs == []
    assert payment["status"] == "FINAL_VALIDATED" and execution_of(db, payment)["status"] == "HELD"
    [exception] = exceptions(db, "ACH_INBOUND_HELD")
    assert exception["source"] == {"stage": "6 post", "service": "transactions-service"}
    detail = exception["detail"]
    assert (detail["cause"], detail["proposedReturnCode"]) == ("INSUFFICIENT_FUNDS", "R01")
    assert detail["evidence"]["shortfallCents"] == 485_000 - 100_000
    assert check_results(db, payment)["ach_settlement_recheck"] == "FAIL"
    p = position(db, "DEBIT")
    assert p["settlementStatus"] == "SETTLED" and p["heldAmountCents"] == 485_000


def test_a_restriction_or_a_closure_added_after_arrival_holds_the_entry_at_settlement(db, service):
    deliver(service, [credit(), credit(account_number="828299311", amount_cents=98_050,
                                       individual_name="FRIDA KAHLO")])
    account(db, "716974731")["restrictions"] = [{"type": "CREDIT_BLOCK"}]
    account(db, "828299311")["status"] = "CLOSED"

    result = settle(service)

    assert result["settled"] == []
    assert {h["cause"] for h in result["held"]} == {"ACCOUNT_RESTRICTED", "ACCOUNT_CLOSED"}
    assert db["transactions"].docs == []
    assert position(db)["heldAmountCents"] == 125_000 + 98_050


def test_an_entry_held_at_arrival_is_not_posted_by_the_settlement(db, service):
    deliver(service, [credit(), credit(account_number="000000042", amount_cents=50_000)])
    set_before = balance(db, "716974731")["available"]

    result = settle(service)

    assert len(result["settled"]) == 1 and len(db["transactions"].docs) == 1
    assert balance(db, "716974731")["available"] == set_before + 1250.0
    assert position(db)["expectedAmountCents"] == 175_000 and position(db)["heldAmountCents"] == 50_000


def test_an_entry_with_a_pending_noc_posts_like_any_other_and_keeps_the_noc_on_the_execution(db, service):
    deliver(service, [credit(transaction_code="32")])                # a savings code on a checking account

    settle(service)

    payment = payment_for(db, "716974731")
    execution = execution_of(db, payment)
    assert payment["status"] == "SETTLED" and execution["status"] == "SETTLED"
    assert execution["nocPending"]["correctedTransactionCode"] == "22"


# --- the operator's advice, and the position -----------------------------------------------------

def test_the_position_records_expected_actual_outcome_and_the_advice(db, service):
    deliver(service, scenarios.happy_payroll())

    result = settle(service)

    p = position(db)
    assert (p["expectedAmountCents"], p["actualAmountCents"], p["outcome"]) == (629_625, 629_625, "MATCHED")
    assert p["settlementStatus"] == "SETTLED" and p["adviceRef"] == "ADV-IN-SAME_DAY_1-CREDIT-2026-12-15"
    assert p["paymentsPending"] is False and p["settledAt"] == NOW
    assert result["outcome"] == "MATCHED" and result["actualAmountCents"] == 629_625


def test_an_unmatched_advice_still_settles_the_entries_and_records_the_shortfall(db, service):
    deliver(service, scenarios.happy_payroll())

    result = settle(service, outcome="UNMATCHED", short_by_cents=2_500)

    p = position(db)
    assert (p["outcome"], p["actualAmountCents"]) == ("UNMATCHED", 629_625 - 2_500)
    assert len(result["settled"]) == 5


def test_a_delayed_advice_leaves_the_position_pending_and_a_later_matched_run_posts(db, service):
    deliver(service, scenarios.happy_payroll()[:2])

    delayed = settle(service, outcome="DELAYED")

    p = position(db)
    assert delayed["outcome"] == "DELAYED" and delayed["settled"] == []
    assert (p["settlementStatus"], p["outcome"], p["actualAmountCents"]) == ("PENDING", "DELAYED", None)
    assert p["adviceDueAt"] is not None and db["transactions"].docs == []

    matched = settle(service, now=NOW + timedelta(hours=1))

    assert matched["outcome"] == "MATCHED" and len(matched["settled"]) == 2
    p = position(db)
    assert (p["settlementStatus"], p["outcome"], p["adviceDueAt"]) == ("SETTLED", "MATCHED", None)
    assert len(db["transactions"].docs) == 2


def test_an_exception_advice_settles_nothing(db, service):
    deliver(service, scenarios.happy_payroll()[:2])

    result = settle(service, outcome="EXCEPTION")

    p = position(db)
    assert result["settled"] == [] and (p["settlementStatus"], p["actualAmountCents"]) == ("EXCEPTION", 0)
    assert db["transactions"].docs == []
    assert all(x["status"] == "FINAL_VALIDATED" for x in db["payments"].docs)


def test_a_window_with_no_inbound_position_is_refused(service):
    with pytest.raises(LookupError):
        settle(service)


# --- the outbound side is untouched --------------------------------------------------------------

def test_an_outbound_position_with_the_same_key_is_never_picked_up_by_the_inbound_run(db, service):
    outbound = ach_position.net_positions(
        [{"paymentId": "PAY-out", "direction": "CREDIT", "amountCents": 100, "achFileId": "F"}],
        window=WINDOW, value_date=DAY, now=NOW)[0]
    db["settlementPositions"].insert_one(outbound)
    deliver(service, [credit()])

    settle(service)

    untouched = next(p for p in db["settlementPositions"].docs if p["paymentIds"] == ["PAY-out"])
    assert untouched["settlementStatus"] == "PENDING" and untouched["outcome"] is None
    assert position(db)["settlementStatus"] == "SETTLED"
    inbound_doc = db["settlementPositions"].find_one(ach_position.position_key(
        window=WINDOW, direction="CREDIT", value_date=SETTLES, flow="INBOUND"))
    assert inbound_doc["paymentIds"] != ["PAY-out"]


def test_the_outbound_settlement_run_never_finds_an_inbound_position(db, service):
    deliver(service, [credit()])
    with pytest.raises(LookupError):
        ach_settlement.run_settlement(service, window=WINDOW, settlement_date=DAY, now=NOW)


def test_the_window_worker_settles_inbound_positions_through_the_inbound_run_only(db, service):
    deliver(service, [credit()])
    late = NOW + timedelta(days=1)

    cycle = ach_window_worker.run_cycle(service, now=late)

    assert cycle["settlements"] == [] and len(cycle["inboundSettlements"]) == 1
    assert position(db)["settlementStatus"] == "SETTLED"


# --- A-C3 and A-R3, deterministic ---------------------------------------------------------------

def test_a_c3_nothing_is_posted_for_the_held_debit_even_when_its_window_settles(db, service):
    set_available(db, "989800989", 6_300.0)
    scenario = scenarios.a_c3()
    deliver(service, scenario["credit"], window="NEXT_DAY", settles="2026-12-18")
    deliver(service, scenario["debit"], modifier="B")
    before = copy.deepcopy(balance(db, "989800989"))

    result = settle(service, "DEBIT")

    assert result["settled"] == [] and result["held"] == []
    assert balance(db, "989800989") == before and db["transactions"].docs == []
    p = position(db, "DEBIT")
    assert (p["expectedAmountCents"], p["heldAmountCents"], p["outcome"]) == (980_000, 980_000, "MATCHED")
    debit = next(x for x in db["payments"].docs if x["achDetails"]["direction"] == "DEBIT")
    assert debit["status"] == "FINAL_VALIDATED" and execution_of(db, debit)["status"] == "HELD"


def test_a_r3_the_411_post_once_and_the_retransmission_posts_only_the_missing_one(db, service):
    without_rollback(db)
    deliver(service, scenarios.a_r3())
    start = {a["accountId"]: a["balance"]["available"] for a in db["accounts"].docs}

    first = settle(service)

    assert len(first["settled"]) == 411 and first["failed"] == []
    assert position(db)["actualAmountCents"] == 239_610_000
    assert len(db["transactions"].docs) == 411
    after_first = {a["accountId"]: a["balance"]["available"] for a in db["accounts"].docs}
    assert round(sum(after_first[i] - start[i] for i in start if i != CLEARING), 2) == 2_396_100.0
    assert round(start[CLEARING] - after_first[CLEARING], 2) == 2_396_100.0

    whole = service.ach_gateway.retransmit(
        scenarios.a_r3(), window=WINDOW, settlement_date=SETTLES, now_et=NOW_ET, scenario="A-R3")
    inbound.receive(service, whole.text, now=NOW, delivery=whole.delivery)
    assert len(db["payments"].docs) == 412 and len(db["transactions"].docs) == 411    # nothing posted yet

    again = settle(service, now=NOW + timedelta(minutes=10))

    assert len(again["settled"]) == 1 and len(db["transactions"].docs) == 412
    final = {a["accountId"]: a["balance"]["available"] for a in db["accounts"].docs}
    assert round(sum(final[i] - start[i] for i in start if i != CLEARING), 2) == 2_418_900.0
    # each of the 411 was posted once: exactly one settlement transaction per payment
    keys = [t["settlementCreditOf"] for t in db["transactions"].docs]
    assert len(keys) == len(set(keys)) == 412
    assert all(p["status"] == "SETTLED" for p in db["payments"].docs)
