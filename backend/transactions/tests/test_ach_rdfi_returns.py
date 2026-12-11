"""ACH phase 6.8: Leafy returns an entry it received as RDFI (stage 9).

The fakes apply no validator and no composite unique index, so the shapes this writes are checked
by hand against the `paymentEvents` and `exceptions` specs, and the one-return-per-entry guard is
simulated on the one field the fake supports (`traceNumber`) plus an explicit key check.
"""

import json
from datetime import datetime, timezone

import pytest

from contexts.payment_rail.adapters import ach_inbound_scenarios as scenarios
from contexts.payment_rail.application import ach_rdfi_returns as returns
from contexts.payment_rail.domain import ach_file_documents as files
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.ports.ach_gateway import AchInboundEntry
from tests._ach_inbound_support import (  # noqa: F401  (db and service are fixtures)
    NOW, account, check_results, db, deliver, exceptions, execution_of, payment_for, service,
    set_available, states,
)
from tests.test_ach_inbound_settlement import CLEARING, balance, credit, settle
from tests.test_v14_entry_points import call, main

ACTOR = "payments-operations"
LEAFY_PREFIX = "87654321"
AFTER_DEADLINE = datetime(2026, 12, 22, 14, 30, tzinfo=timezone.utc)


def debit(**over):
    base = dict(originator_odfi_id="10200030", company_name="CITY POWER", company_id="1555000111",
                sec_code="PPD", transaction_code="27", account_number="716974731",
                amount_cents=50_000, individual_name="GRACE HOPPER", individual_id="ACCT1",
                description="UTILITY")
    return AchInboundEntry(**{**base, **over})


def send(service, payment, code, **over):
    return returns.send_return(service, payment["paymentId"], code, actor=ACTOR,
                               now=over.pop("now", NOW), **over)


def reread(db, payment):
    return next(p for p in db["payments"].docs if p["paymentId"] == payment["paymentId"])


def held_debit(db, service):
    """A-C3's debit: $9,800.00 against $6,300.00 available, held with a proposed R01."""
    set_available(db, "989800989", 6300.0)
    deliver(service, scenarios.a_c3()["debit"])
    return payment_for(db, "989800989")


def return_executions(db):
    return [e for e in db["paymentExecutions"].docs if e["messageType"] == "nacha.return"]


# --- returns of an entry that never posted ----------------------------------------------------

def test_r01_returns_a_held_debit_and_posts_nothing(db, service):
    payment = held_debit(db, service)
    before = (balance(db, "989800989")["available"], balance(db, CLEARING)["available"])

    result = send(service, payment, "R01", reason="Insufficient funds at settlement")

    stored = reread(db, payment)
    assert result["state"] == "RETURNED" and result["postingReversed"] is False
    assert stored["status"] == "RETURNED" and states(db, payment)[-1] == "RETURNED"
    assert stored["return"]["reasonCode"] == "R01" and stored["return"]["initiator"] == "RDFI"
    assert stored["return"]["additionalText"] == "Insufficient funds at settlement"
    assert (balance(db, "989800989")["available"], balance(db, CLEARING)["available"]) == before
    assert db["transactions"].docs == []
    assert check_results(db, payment)["ach_rdfi_return_sent"] == "PASS"
    assert "compensation_posted" not in check_results(db, payment)


def test_the_held_exception_closes_with_the_return_as_its_resolution(db, service):
    payment = held_debit(db, service)
    [hold] = exceptions(db, "ACH_INBOUND_HELD")
    assert hold["status"] == "OPEN"

    send(service, payment, "R01")

    assert hold["status"] == "RESOLVED"
    assert hold["resolution"]["action"] == "RETURN" and hold["resolution"]["by"] == ACTOR
    assert set(hold["resolution"]) >= {"action", "by", "at"}      # the exceptions spec's required keys


def test_r02_returns_an_entry_to_a_closed_account(db, service):
    account(db, "716974731")["status"] = "CLOSED"
    deliver(service, [credit()])
    payment = payment_for(db, "716974731")
    assert exceptions(db, "ACH_INBOUND_HELD")[0]["detail"]["proposedReturnCode"] == "R02"

    result = send(service, payment, "R02")

    assert result["state"] == "RETURNED" and result["postingReversed"] is False
    assert reread(db, payment)["return"]["reasonCode"] == "R02"
    assert exceptions(db, "ACH_INBOUND_HELD")[0]["status"] == "RESOLVED"


def test_r03_returns_an_unable_to_apply_entry_and_closes_the_uta(db, service):
    deliver(service, [credit(account_number="000999111", amount_cents=70_000)])
    payment = payment_for(db, "000999111")
    [uta] = exceptions(db, "UTA")
    assert reread(db, payment)["status"] == "RECEIVED" and uta["status"] == "OPEN"

    result = send(service, payment, "R03")

    assert result["state"] == "RETURNED"
    assert uta["status"] == "RESOLVED" and uta["resolution"]["action"] == "RETURN"
    assert db["transactions"].docs == []


# --- returns of a posted entry -----------------------------------------------------------------

def test_r10_on_a_posted_debit_credits_the_customer_back(db, service):
    deliver(service, [debit()])
    start = balance(db, "716974731")["available"]
    settle(service, direction="DEBIT")
    payment = payment_for(db, "716974731")
    assert balance(db, "716974731")["available"] == start - 500.0

    result = send(service, payment, "R10")

    assert result["postingReversed"] is True and reread(db, payment)["status"] == "RETURNED"
    assert balance(db, "716974731")["available"] == start
    reversal = next(t for t in db["transactions"].docs if t.get("reversalOf"))
    assert reversal["reversalOf"] == payment["refs"]["transactionId"]
    assert reversal["txnId"] == result["reversalTxnId"]
    assert reversal["settlementReversed"] is True and reversal["settlementAccountCode"] == "1121"
    assert "returnedDebit" not in reversal                 # the customer is credited: not a returned debit
    assert reversal["feeAmount"] == 0.0 and "settlementCreditOf" not in reversal
    assert check_results(db, payment)["compensation_posted"] == "PASS"


def test_a_credit_returned_after_posting_is_clawed_back_from_the_customer(db, service):
    deliver(service, [credit()])
    start = balance(db, "716974731")["available"]
    clearing_start = balance(db, CLEARING)["available"]
    settle(service)
    payment = payment_for(db, "716974731")

    result = send(service, payment, "R16")

    assert result["postingReversed"] is True
    assert balance(db, "716974731")["available"] == start
    assert balance(db, CLEARING)["available"] == clearing_start
    reversal = next(t for t in db["transactions"].docs if t.get("reversalOf"))
    assert reversal["settlementReversed"] is True and reversal["returnedDebit"] is True


def test_a_clawback_the_balance_cannot_cover_is_refused_and_nothing_is_sent(db, service):
    deliver(service, [credit()])
    settle(service)
    payment = payment_for(db, "716974731")
    set_available(db, "716974731", 10.0)

    with pytest.raises(returns.ReturnConflict, match="cannot cover"):
        send(service, payment, "R16")

    assert reread(db, payment)["status"] == "SETTLED"
    assert [f for f in db["achFiles"].docs if f.get("kind") == "RETURN"] == []
    assert return_executions(db) == [] and len(db["transactions"].docs) == 1


def test_the_guarded_clawback_rolls_the_whole_return_back_when_the_pre_check_missed(
        db, service, monkeypatch):
    """The friendly pre-check can be raced; the guarded update inside the transaction is the guard."""
    deliver(service, [credit()])
    settle(service)
    payment = payment_for(db, "716974731")
    set_available(db, "716974731", 10.0)
    monkeypatch.setattr(returns, "_check_clawback_funds", lambda *_: None)
    for name in ("payments", "paymentExecutions", "paymentEvents", "exceptions", "transactions",
                 "accounts", "achFiles", "canonicalJsonStorage"):
        db[name]                                           # the fake snapshots existing collections

    with pytest.raises(returns.ReturnConflict, match="cannot cover"):
        send(service, payment, "R16")

    assert reread(db, payment)["status"] == "SETTLED"
    assert return_executions(db) == [] and len(db["transactions"].docs) == 1
    assert [f for f in db["achFiles"].docs if f.get("kind") == "RETURN"] == []


# --- refusals ----------------------------------------------------------------------------------

def test_r29_is_refused_on_a_ppd_entry(db, service):
    payment = held_debit(db, service)
    with pytest.raises(returns.ReturnNotAllowed, match="cannot return a PPD"):
        send(service, payment, "R29")
    assert reread(db, payment)["status"] == "FINAL_VALIDATED" and return_executions(db) == []


def test_r29_returns_a_ccd_debit(db, service):
    deliver(service, scenarios.ccd_debit())
    payment = payment_for(db, "310028841")
    assert send(service, payment, "R29")["state"] == "RETURNED"


def test_r01_is_refused_on_a_credit(db, service):
    deliver(service, [credit()])
    payment = payment_for(db, "716974731")
    with pytest.raises(returns.ReturnNotAllowed, match="cannot return an ACH credit"):
        send(service, payment, "R01")


def test_an_unknown_code_is_refused(db, service):
    payment = held_debit(db, service)
    with pytest.raises(returns.ReturnNotAllowed, match="Unknown return reason code"):
        send(service, payment, "R99")


def test_a_late_return_is_refused_with_its_deadline(db, service):
    payment = held_debit(db, service)

    with pytest.raises(returns.PastDeadline) as late:
        send(service, payment, "R01", now=AFTER_DEADLINE)

    assert late.value.deadline == "2026-12-16"        # same-day entry settled Tue 12-15: one banking day
    assert reread(db, payment)["status"] == "FINAL_VALIDATED" and return_executions(db) == []


def test_the_long_return_codes_keep_their_sixty_day_deadline(db, service):
    deliver(service, [debit()])
    settle(service, direction="DEBIT")
    payment = payment_for(db, "716974731")
    assert send(service, payment, "R10", now=AFTER_DEADLINE)["state"] == "RETURNED"


def test_a_second_return_of_the_same_entry_is_refused(db, service):
    payment = held_debit(db, service)
    send(service, payment, "R01")
    files_before = len(db["achFiles"].docs)

    with pytest.raises(returns.ReturnConflict, match="already been returned"):
        send(service, payment, "R01")

    assert len(db["achFiles"].docs) == files_before and len(return_executions(db)) == 1


def test_an_unknown_payment_and_a_non_inbound_entry_are_typed(db, service):
    with pytest.raises(returns.ReturnNotFound):
        returns.send_return(service, "PAY-nope", "R01", actor=ACTOR, now=NOW)
    db["payments"].insert_one({"paymentId": "PAY-wire", "rail": "WIRE", "direction": "OUTBOUND"})
    with pytest.raises(returns.ReturnNotAllowed, match="not an ACH entry Leafy received"):
        returns.send_return(service, "PAY-wire", "R01", actor=ACTOR, now=NOW)


def test_an_entry_that_is_not_leafys_to_apply_cannot_be_returned(db, service):
    deliver(service, [credit(account_number="716974731")])
    payment = payment_for(db, "716974731")
    execution_of(db, payment)["heldCause"] = "WRONG_RDFI"        # a hold the table never returns

    with pytest.raises(returns.ReturnNotAllowed, match="dismiss it"):
        send(service, payment, "R03")


# --- the return file ---------------------------------------------------------------------------

def test_the_return_file_is_stored_leafy_sent_and_ties_to_the_original_trace(db, service):
    payment = held_debit(db, service)
    original = payment["achDetails"]["traceNumber"]

    result = send(service, payment, "R01")

    [doc] = [f for f in db["achFiles"].docs if f.get("kind") == "RETURN"]
    assert doc["achFileId"] == result["achFileId"] and doc["direction"] == "OUTBOUND"
    assert doc["status"] == "ACKNOWLEDGED" and doc["immediateOrigin"] == "876543212"
    [raw] = [m for m in db["canonicalJsonStorage"].docs if m["achFileId"] == doc["achFileId"]]
    assert raw["purpose"] == files.ACH_RETURN_FILE_OUT_PURPOSE and raw["direction"] == "OUTBOUND"

    parsed = parse(raw["rawText"])
    assert parsed == raw["parsed"] and parsed["controlDiscrepancies"] == [] and parsed["malformed"] == []
    [batch] = parsed["batches"]
    [entry] = batch["entries"]
    [addenda] = entry["addenda"]
    assert batch["header"]["odfiIdentification"] == LEAFY_PREFIX
    assert entry["traceNumber"] == result["returnTraceNumber"] and entry["traceNumber"].startswith(LEAFY_PREFIX)
    assert entry["transactionCode"] == "26" and entry["amountCents"] == 980_000
    assert addenda["addendaTypeCode"] == "99" and addenda["returnReasonCode"] == "R01"
    assert addenda["originalTraceNumber"] == original
    assert addenda["originalReceivingDfiId"] == LEAFY_PREFIX
    assert entry["receivingDfiId"] == original[:8]               # back to the bank that originated it


def test_the_return_execution_is_a_further_document_and_the_entry_is_untouched(db, service):
    payment = held_debit(db, service)
    entry_before = dict(execution_of(db, payment))

    result = send(service, payment, "R01")

    [ret] = return_executions(db)
    assert ret["direction"] == "OUTBOUND" and ret["status"] == "ACKNOWLEDGED"
    assert ret["originalTraceNumber"] == payment["achDetails"]["traceNumber"]
    assert ret["traceNumber"] == result["returnTraceNumber"]
    assert ret["inboundKey"] == f"RDFI-RET-{payment['achDetails']['traceNumber']}"
    assert ret["originalPaymentExecutionId"] == entry_before["paymentExecutionId"]
    assert ret["returnReasonCode"] == "R01" and ret["achFileId"] == result["achFileId"]
    assert execution_of(db, payment) == entry_before


def test_two_returns_get_distinct_leafy_traces_that_continue_past_an_earlier_one(db, service):
    db["paymentExecutions"].insert_one({            # an outbound entry already issued sequence 7
        "paymentId": "PAY-old", "messageType": "nacha.entry", "direction": "OUTBOUND",
        "traceNumber": f"{LEAFY_PREFIX}0000007"})
    deliver(service, [debit(account_number="716974731"), debit(account_number="828299311")])
    set_available(db, "716974731", 10.0)
    set_available(db, "828299311", 10.0)
    first, second = payment_for(db, "716974731"), payment_for(db, "828299311")
    traces = []
    for payment in (first, second):
        traces.append(send(service, payment, "R01")["returnTraceNumber"])

    assert all(t.startswith(LEAFY_PREFIX) and len(t) == 15 for t in traces)
    assert len(set(traces)) == 2 and min(traces) > f"{LEAFY_PREFIX}0000007"
    stored = [e["traceNumber"] for e in db["paymentExecutions"].docs if e.get("traceNumber")]
    assert len(stored) == len(set(stored))


def test_a_refused_operator_file_leaves_nothing_recorded(db, service, monkeypatch):
    payment = held_debit(db, service)
    from contexts.payment_rail.ports.ach_gateway import AchFileAck
    monkeypatch.setattr(service.ach_gateway, "transmit",
                        lambda *a, **k: AchFileAck(accepted=False, reason="simulated refusal"))

    with pytest.raises(returns.ReturnConflict, match="refused the return file"):
        send(service, payment, "R01")

    assert reread(db, payment)["status"] == "FINAL_VALIDATED" and return_executions(db) == []


# --- shapes the fakes do not validate ----------------------------------------------------------

def test_the_returned_event_fits_the_payment_events_validator(db, service):
    from data import ensure_indexes
    payment = held_debit(db, service)
    send(service, payment, "R01")

    branch = ensure_indexes.PAYMENT_EVENTS_VALIDATOR["$jsonSchema"]["oneOf"][0]
    event = next(e for e in db["paymentEvents"].docs
                 if e["paymentId"] == payment["paymentId"] and e["kind"] == "EVENT"
                 and e["state"] == "RETURNED")
    assert set(branch["required"]) <= set(event)
    assert set(branch["properties"]["return"]["required"]) <= set(event["return"])
    assert event["return"]["type"] == "RETURN" and event["actorType"] == "USER"


def test_the_closed_exception_fits_the_exceptions_spec(db, service):
    spec = json.load(open("data/exceptions_schema.json"))["validator"]["$jsonSchema"]["properties"]
    payment = held_debit(db, service)
    send(service, payment, "R01")

    [hold] = exceptions(db, "ACH_INBOUND_HELD")
    assert hold["status"] in spec["status"]["enum"]
    assert hold["resolution"]["action"] in spec["resolution"]["properties"]["action"]["enum"]
    assert set(spec["resolution"]["required"]) <= set(hold["resolution"])


# --- the route ---------------------------------------------------------------------------------

@pytest.fixture
def api(service, monkeypatch):
    monkeypatch.setattr(main.app.state, "payments_service", service)
    return service


def route(payment_id, **body):
    return call("POST", f"/PaymentRail/Ach/Inbound/Entries/{payment_id}/Return",
                {"asOf": "2026-12-15T14:30:00+00:00", **body})


def test_the_route_returns_a_held_debit(db, api):
    payment = held_debit(db, api)
    status, body = route(payment["paymentId"], code="R01", reason="short")
    assert status == 200 and body["state"] == "RETURNED" and body["returnCode"] == "R01"
    assert reread(db, payment)["return"]["additionalText"] == "short"


def test_the_route_maps_every_refusal(db, api):
    payment = held_debit(db, api)
    assert route("PAY-nope", code="R01")[0] == 404
    db["payments"].insert_one({"paymentId": "PAY-wire", "rail": "WIRE", "direction": "OUTBOUND"})
    assert route("PAY-wire", code="R01")[0] == 422
    assert route(payment["paymentId"], code="R29")[0] == 422                  # illegal for the SEC code
    assert route(payment["paymentId"], code="R9")[0] == 422                   # not an R-code at all
    status, body = route(payment["paymentId"], code="R01", asOf="2026-12-22T14:30:00+00:00")
    assert status == 409 and body["detail"]["deadline"] == "2026-12-16"
    assert route(payment["paymentId"], code="R01")[0] == 200
    assert route(payment["paymentId"], code="R01")[0] == 409                  # already returned


def test_the_route_refuses_a_short_clawback_with_409(db, api):
    deliver(api, [credit()])
    settle(api)
    payment = payment_for(db, "716974731")
    set_available(db, "716974731", 10.0)
    status, body = route(payment["paymentId"], code="R16")
    assert status == 409 and "cannot cover" in body["detail"]
