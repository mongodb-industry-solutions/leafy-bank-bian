"""ACH phase 6.5 and 6.6: Leafy as RDFI receives a payment file, validates each entry and queues,
holds or refuses it. Nothing posts at arrival (6.7 posts at settlement).

Fakes apply no validator, one-field unique indexes only and no isolation; what only a real Mongo run
can prove (the unique position key under a race, the validator against these shapes) is listed in
the phase 6 report. The race is simulated here by a collection that loses its insert.
"""

import copy
from dataclasses import replace

import pytest
from pymongo.errors import DuplicateKeyError

from contexts.financial_gateway.application import suspense
from contexts.payment_rail.adapters import ach_inbound_scenarios as scenarios
from contexts.payment_rail.application import (
    ach_entry_store, ach_inbound_entries as entries, ach_inbound_files, ach_inbound_processing as inbound,
)
from contexts.payment_rail.domain import ach_config, ach_validation, nacha_records as rec
from contexts.payment_rail.domain.nacha_format import decode, encode
from contexts.payment_rail.ports.ach_gateway import AchInboundEntry
from contexts.payment_settlement import ach_position
from tests._ach_inbound_support import (  # noqa: F401  (db and service are fixtures)
    NOW, NOW_ET, SETTLES, WINDOW, account, check_results, db, deliver, exceptions, execution_of,
    inbound_positions, payment_for, service, set_available, states, without_rollback,
)
from tests.test_payments_service import FakeCollection

LEAFY_ID = ach_config.DEFAULT_CONFIG.odfi_id


def credit(**over):
    base = dict(originator_odfi_id="11122233", company_name="ABC MFG INC", company_id="1123456789",
                sec_code="PPD", transaction_code="22", account_number="716974731", amount_cents=125_000,
                individual_name="GRACE HOPPER", individual_id="EMP00001", description="PAYROLL")
    return AchInboundEntry(**{**base, **over})


def process(service, file_entries, mutate=lambda parsed: None, *, window=WINDOW, settles=SETTLES):
    """Store a file as `receive` would, let `mutate` reshape what the parser read (a record no
    simulator writes: a wrong RDFI, a prenote), and process its entries."""
    built = service.ach_gateway.inbound_file(
        file_entries, window=window, settlement_date=settles, now_et=NOW_ET)
    stored = ach_inbound_files.store_inbound_file(
        service, built.text, now=NOW, delivery=built.delivery)
    mutate(stored["parsed"])
    return entries.process_entries(service, stored["parsed"], stored["file"], built.delivery, NOW)


def only_entry(parsed):
    return parsed["batches"][0]["entries"][0]


def restate_file_control(text, **changes):
    """The same file with the file control record's stated values changed (a gap nothing explains)."""
    lines = text.split("\n")
    layout = rec.LAYOUTS[rec.FILE_CONTROL]
    index = next(i for i, line in enumerate(lines) if line[:1] == rec.FILE_CONTROL)
    lines[index] = encode(layout, {**decode(layout, lines[index]), **changes})[0]
    return "\n".join(lines)


# --- a clean file ----------------------------------------------------------------------------

def test_credits_create_a_payment_an_execution_and_the_lifecycle_events_per_entry(db, service):
    _, result = deliver(service, scenarios.happy_payroll())

    assert result["status"] == "PROCESSED" and result["entries"]["entries"] == 5
    assert len(result["entries"]["queued"]) == 5 and result["entries"]["held"] == []
    assert len(db["payments"].docs) == 5 and len(db["paymentExecutions"].docs) == 5
    payment = payment_for(db, "716974731")
    assert (payment["direction"], payment["rail"], payment["status"]) == (
        "INBOUND", "ACH", "FINAL_VALIDATED")
    assert states(db, payment) == ["DRAFT", "RECEIVED", "VALIDATED", "ENRICHED", "FINAL_VALIDATED"]
    execution = execution_of(db, payment)
    assert (execution["messageType"], execution["direction"], execution["status"]) == (
        "nacha.entry", "INBOUND", "QUEUED")
    assert execution["traceNumber"] == payment["achDetails"]["traceNumber"]
    assert execution["decision"]["outcome"] == "QUEUE"
    assert check_results(db, payment) == {
        "ach_account_resolved": "PASS", "ach_account_restrictions": "PASS",
        "ach_originator_screened": "PASS", "ach_txn_code_matches_account": "PASS",
        "ach_sec_matches_customer_type": "PASS", "ach_funds_available": "SKIP"}


def test_a_debit_to_a_corporate_customer_is_queued_and_funds_checked(db, service):
    deliver(service, scenarios.ccd_debit())

    payment = payment_for(db, "310028841")
    assert payment["achDetails"]["direction"] == "DEBIT"
    assert payment["debtor"]["accountId"] == "ACC-acc10001"
    assert execution_of(db, payment)["status"] == "QUEUED"
    assert check_results(db, payment)["ach_funds_available"] == "PASS"


def test_arrival_moves_no_money(db, service):
    before = {a["accountId"]: copy.deepcopy(a["balance"]) for a in db["accounts"].docs}
    deliver(service, scenarios.happy_payroll())
    deliver(service, scenarios.ccd_debit(), window="SAME_DAY_2")
    assert {a["accountId"]: a["balance"] for a in db["accounts"].docs} == before
    assert db["transactions"].docs == [] and db["notifications"].docs == []


def test_the_delivery_is_stored_on_the_file_and_stamped_on_every_payment(db, service):
    deliver(service, scenarios.happy_payroll(), window="SAME_DAY_2")
    file_doc = db["achFiles"].docs[0]
    assert (file_doc["window"], file_doc["settlementDate"]) == ("SAME_DAY_2", SETTLES)
    assert file_doc["fileCreationTime"] == "0930"
    for payment in db["payments"].docs:
        ach = payment["achDetails"]
        assert (ach["window"], ach["settlementDate"], ach["sameDay"]) == ("SAME_DAY_2", SETTLES, True)


def test_the_file_contents_count_queued_and_held_entries(db, service):
    deliver(service, [*scenarios.happy_payroll()[:2], credit(account_number="000000042")])
    assert db["achFiles"].docs[0]["contents"] == {"returns": 0, "nocs": 0, "entries": 2, "held": 1}


def test_a_payment_file_without_its_delivery_is_refused_and_a_redelivery_with_it_resumes(db, service):
    built = service.ach_gateway.inbound_file(
        scenarios.happy_payroll(), window=WINDOW, settlement_date=SETTLES, now_et=NOW_ET)
    with pytest.raises(ValueError, match="window and settlement date"):
        inbound.receive(service, built.text, now=NOW)
    assert db["payments"].docs == [] and db["achFiles"].docs[0]["status"] == "RECEIVED"

    result = inbound.receive(service, built.text, now=NOW, delivery=built.delivery)

    assert result["duplicate"] is True and len(result["entries"]["queued"]) == 5
    assert result["status"] == "PROCESSED"


def test_an_unknown_window_is_refused(service):
    built = service.ach_gateway.inbound_file(
        scenarios.happy_payroll(), window=WINDOW, settlement_date=SETTLES, now_et=NOW_ET)
    with pytest.raises(ValueError):
        inbound.receive(service, built.text, now=NOW,
                        delivery={"window": "WHENEVER", "settlementDate": SETTLES})


# --- once, and again --------------------------------------------------------------------------

def test_the_same_file_twice_is_a_no_op(db, service):
    built, _ = deliver(service, scenarios.happy_payroll())
    payments_before = copy.deepcopy(db["payments"].docs)

    again = inbound.receive(service, built.text, now=NOW, delivery=built.delivery)

    assert again["duplicate"] is True and again["entries"] is None
    assert db["payments"].docs == payments_before and len(db["achFiles"].docs) == 1
    assert len(db["paymentExecutions"].docs) == 5


def test_the_same_trace_in_a_second_file_is_absorbed_not_applied_twice(db, service):
    deliver(service, scenarios.happy_payroll())
    _, again = deliver(service, scenarios.happy_payroll(), modifier="B")

    assert again["duplicate"] is False
    assert len(again["entries"]["alreadyReceived"]) == 5 and len(again["entries"]["queued"]) == 5
    assert len(db["payments"].docs) == 5 and len(db["paymentExecutions"].docs) == 5
    assert "inbound_duplicate_absorbed" in check_results(db, payment_for(db, "716974731"))
    [position] = inbound_positions(db)
    assert position["expectedAmountCents"] == 629_625 and position["entryCount"] == 5
    assert position["achFileIds"] == sorted(f["achFileId"] for f in db["achFiles"].docs)


def test_the_same_trace_with_another_amount_is_held_and_nothing_else_changes(db, service):
    deliver(service, scenarios.happy_payroll())
    changed = [replace(scenarios.happy_payroll()[0], amount_cents=999_999),
               *scenarios.happy_payroll()[1:]]
    _, again = deliver(service, changed, modifier="B")

    [held] = again["entries"]["held"]
    assert held["cause"] == "DUPLICATE_CONFLICT" and len(db["payments"].docs) == 5
    [exception] = exceptions(db, "ACH_INBOUND_HELD")
    assert exception["detail"]["cause"] == "DUPLICATE_CONFLICT"
    assert exception["detail"]["duplicateOf"] == held["ref"] == exception["paymentId"]
    assert exception["detail"]["evidence"] == {"firstAmountCents": 125_000,
                                               "repeatedAmountCents": 999_999}
    first = payment_for(db, "716974731")
    assert first["amount"] == 1250.0 and execution_of(db, first)["status"] == "QUEUED"
    assert inbound_positions(db)[0]["expectedAmountCents"] == 629_625


# --- the decision table's holds, end to end ---------------------------------------------------

def _wrong_rdfi(parsed):
    only_entry(parsed)["receivingDfiId"] = "12345678"


def _on_us(parsed):
    only_entry(parsed)["traceNumber"] = ach_validation.build_trace_number(LEAFY_ID, 7)


def _prenote(parsed):
    only_entry(parsed)["transactionCode"] = "23"


@pytest.mark.parametrize("mutate, cause", [
    (_wrong_rdfi, "WRONG_RDFI"), (_on_us, "ON_US_ENTRY"), (_prenote, "UNSUPPORTED_ENTRY")])
def test_an_entry_that_is_not_leafys_to_apply_is_held_at_received_with_no_return_code(
        db, service, mutate, cause):
    result = process(service, [credit()], mutate)

    [payment] = db["payments"].docs
    assert result["held"] == [{"cause": cause, "ref": payment["paymentId"]}]
    assert payment["status"] == "RECEIVED" and states(db, payment) == ["DRAFT", "RECEIVED"]
    assert payment["customerId"] is None and payment["creditor"]["accountId"] is None
    assert execution_of(db, payment)["status"] == "HELD"
    [exception] = exceptions(db, "ACH_INBOUND_HELD")
    assert exception["detail"]["cause"] == cause and exception["detail"]["proposedReturnCode"] is None
    assert exception["source"] == {"stage": "1 receive", "service": "transactions-service"}


def test_an_on_us_entry_keeps_its_trace_off_the_global_unique_index(db, service):
    own_trace = ach_validation.build_trace_number(LEAFY_ID, 7)
    db["paymentExecutions"].insert_one({"paymentId": "PAY-own", "messageType": "nacha.entry",
                                        "direction": "OUTBOUND", "traceNumber": own_trace})

    result = process(service, [credit()], _on_us)

    assert result["failed"] == [] and result["held"][0]["cause"] == "ON_US_ENTRY"
    execution = execution_of(db, db["payments"].docs[0])
    assert execution["traceNumber"] is None and execution["direction"] == "INBOUND"
    assert ach_entry_store.find_by_trace(db, own_trace)["paymentId"] == "PAY-own"


def test_a_leafy_account_number_in_another_banks_file_never_resolves(db, service):
    process(service, [credit(account_number="716974731")], _wrong_rdfi)
    assert db["payments"].docs[0]["achDetails"]["receiver"]["accountType"] is None


def test_an_unknown_account_opens_a_uta_and_holds_nothing_in_suspense(db, service):
    before = copy.deepcopy([a["balance"] for a in db["accounts"].docs])

    result = process(service, [credit(account_number="000000042")])

    [payment] = db["payments"].docs
    assert result["held"][0]["cause"] == "NO_ACCOUNT"
    assert payment["status"] == "RECEIVED" and not suspense.is_held(payment)
    [uta] = exceptions(db, "UTA")
    assert uta["detail"]["reason"].startswith("No customer account carries account number 000000042")
    assert (uta["detail"]["cause"], uta["detail"]["proposedReturnCode"]) == ("NO_ACCOUNT", "R03")
    assert uta["detail"]["claimedAccountNo"] == "000000042"
    assert uta["detail"]["claimedName"] == "GRACE HOPPER"
    assert uta["source"] == {"stage": "2 validate", "service": "transactions-service"}
    assert uta["sourceSystem"] == "transactions-service"
    assert [a["balance"] for a in db["accounts"].docs] == before
    assert check_results(db, payment) == {"ach_account_resolved": "FAIL"}
    assert execution_of(db, payment)["status"] == "HELD"


def test_a_closed_account_is_a_held_proposed_r02(db, service):
    account(db, "716974731")["status"] = "CLOSED"

    process(service, [credit()])

    assert db["payments"].docs[0]["status"] == "FINAL_VALIDATED"
    [exception] = exceptions(db, "ACH_INBOUND_HELD")
    assert exception["detail"]["cause"] == "ACCOUNT_CLOSED"
    assert exception["detail"]["proposedReturnCode"] == "R02"
    assert exception["detail"]["returnDeadline"] == "2026-12-16"


def _denied_originator(parsed):
    # The simulated denied list holds names longer than the NACHA company name field (16), so a file
    # cannot carry one: the test sets the name the parser would have read from a wider field.
    parsed["batches"][0]["header"]["companyName"] = "VOSTOK HEAVY INDUSTRIES"


def test_a_restricted_account_is_held_with_a_proposed_r16(db, service):
    account(db, "828299311")["restrictions"] = [{"type": "CREDIT_BLOCK", "expiresAt": "2027-01-01"}]

    process(service, [credit(account_number="828299311")])

    [exception] = exceptions(db, "ACH_INBOUND_HELD")
    assert exception["detail"]["cause"] == "ACCOUNT_RESTRICTED"
    assert exception["detail"]["proposedReturnCode"] == "R16"
    assert exception["detail"]["evidence"]["restrictions"][0]["type"] == "CREDIT_BLOCK"


def test_a_sanctions_hit_on_the_originator_is_a_fraud_review_hold_with_a_proposed_r16(db, service):
    process(service, [credit()], _denied_originator)

    [exception] = exceptions(db, "ACH_INBOUND_HELD")
    assert exception["detail"]["cause"] == "FRAUD_REVIEW"
    assert exception["detail"]["proposedReturnCode"] == "R16"
    assert db["payments"].docs[0]["status"] == "FINAL_VALIDATED"


def test_a_savings_code_on_a_checking_account_queues_and_records_the_pending_noc(db, service):
    result = process(service, [credit(transaction_code="32")])        # 716974731 is CHECKING

    [payment] = db["payments"].docs
    execution = execution_of(db, payment)
    assert result["queued"] == [payment["paymentId"]] and execution["status"] == "QUEUED"
    assert execution["nocPending"] == {"changeCode": "C05", "originalTransactionCode": "32",
                                       "correctedTransactionCode": "22"}
    assert execution["decision"]["outcome"] == "APPLY_WITH_NOC"
    assert check_results(db, payment)["ach_txn_code_matches_account"] == "WARN"


# --- A-C3, deterministic ---------------------------------------------------------------------

def test_a_c3_the_9800_same_day_debit_holds_with_r01_the_shortfall_and_the_late_credit(db, service):
    set_available(db, "989800989", 6_300.0)
    scenario = scenarios.a_c3()
    deliver(service, scenario["credit"], window="NEXT_DAY", settles="2026-12-18")   # arrives first
    before = copy.deepcopy(account(db, "989800989")["balance"])

    _, result = deliver(service, scenario["debit"], window="SAME_DAY_1", settles="2026-12-15",
                        modifier="B")

    [held] = result["entries"]["held"]
    assert held["cause"] == "INSUFFICIENT_FUNDS"
    [exception] = exceptions(db, "ACH_INBOUND_HELD")
    detail = exception["detail"]
    assert (detail["proposedReturnCode"], detail["returnDeadline"]) == ("R01", "2026-12-16")
    evidence = detail["evidence"]
    assert (evidence["availableCents"], evidence["amountCents"], evidence["shortfallCents"]) == (
        630_000, 980_000, 350_000)
    [pending] = evidence["pendingCredits"]
    assert (pending["amountCents"], pending["settlementDate"], pending["arrivesBeforeDeadline"]) == (
        400_000, "2026-12-18", False)
    debit = next(p for p in db["payments"].docs if p["achDetails"]["direction"] == "DEBIT")
    assert debit["status"] == "FINAL_VALIDATED" and execution_of(db, debit)["status"] == "HELD"
    assert account(db, "989800989")["balance"] == before and db["transactions"].docs == []


# --- one entry never blocks the file ---------------------------------------------------------

def test_one_raising_entry_does_not_stop_the_others_and_a_redelivery_finishes_the_file(
        db, service, monkeypatch):
    real = entries.rdfi.decide

    def flaky(*, entry, **kw):
        if entry["dfiAccountNumber"] == "828299311":
            raise RuntimeError("process died mid entry")
        return real(entry=entry, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(entries.rdfi, "decide", flaky)
        built, partial = deliver(service, scenarios.happy_payroll())

    assert partial["status"] == "RECEIVED" and len(partial["entries"]["queued"]) == 4
    assert partial["entries"]["failed"] == [{"cause": "ERROR", "ref": "111222330000002"}]
    assert len(db["payments"].docs) == 4 and db["achFiles"].docs[0]["status"] == "RECEIVED"

    finished = inbound.receive(service, built.text, now=NOW)

    assert finished["duplicate"] is True and finished["status"] == "PROCESSED"
    assert len(finished["entries"]["queued"]) == 5
    assert len(finished["entries"]["alreadyReceived"]) == 4
    assert len(db["payments"].docs) == 5 and inbound_positions(db)[0]["entryCount"] == 5


def test_an_entry_that_fails_part_way_leaves_nothing_behind(db, service, monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("process died after the payment was inserted")
    monkeypatch.setattr(ach_entry_store, "advance", boom)
    for name in ("payments", "paymentExecutions", "paymentEvents", "exceptions"):
        db[name]                    # the fake only snapshots collections that exist when a transaction opens

    result = process(service, [credit()])

    assert len(result["failed"]) == 1
    for name in ("payments", "paymentExecutions", "paymentEvents", "exceptions"):
        assert db[name].docs == [], name


# --- the window's inbound net position -------------------------------------------------------

def test_two_entries_in_one_window_and_direction_make_one_position(db, service):
    deliver(service, scenarios.happy_payroll()[:2])

    [position] = inbound_positions(db)
    assert (position["window"], position["direction"], position["valueDate"]) == (
        WINDOW, "CREDIT", SETTLES)
    assert position["expectedAmountCents"] == 125_000 + 98_050 and position["entryCount"] == 2
    assert position["heldAmountCents"] == 0 and position["settlementStatus"] == "PENDING"
    assert position["outcome"] is None and position["actualAmountCents"] is None
    assert sorted(position["paymentIds"]) == sorted(p["paymentId"] for p in db["payments"].docs)


def test_the_position_is_per_direction_window_and_date_and_tracks_held_amounts(db, service):
    deliver(service, [credit(), credit(account_number="000000042", amount_cents=50_000),
                      credit(account_number="828299311", transaction_code="27", amount_cents=10_000,
                             individual_name="FRIDA KAHLO")])
    deliver(service, [credit(originator_odfi_id="22233344")], window="SAME_DAY_2", modifier="B")

    by_key = {(p["window"], p["direction"]): p for p in inbound_positions(db)}
    assert set(by_key) == {(WINDOW, "CREDIT"), (WINDOW, "DEBIT"), ("SAME_DAY_2", "CREDIT")}
    assert by_key[(WINDOW, "CREDIT")]["expectedAmountCents"] == 175_000      # held entry included
    assert by_key[(WINDOW, "CREDIT")]["heldAmountCents"] == 50_000
    assert by_key[(WINDOW, "DEBIT")]["expectedAmountCents"] == 10_000


def test_an_outbound_position_with_the_same_window_and_date_is_not_the_inbound_one(db, service):
    outbound = ach_position.net_positions(
        [{"paymentId": "PAY-out", "direction": "CREDIT", "amountCents": 100, "achFileId": "F"}],
        window=WINDOW, value_date=NOW.date(), now=NOW)[0]
    db["settlementPositions"].insert_one(outbound)

    deliver(service, scenarios.happy_payroll()[:1])

    assert len(db["settlementPositions"].docs) == 2 and "flow" not in outbound
    assert db["settlementPositions"].find_one(ach_position.position_key(
        window=WINDOW, direction="CREDIT", value_date=SETTLES))["paymentIds"] == ["PAY-out"]


def test_a_lost_race_on_the_unique_position_key_retries_as_an_update(db, service):
    """The fake has no composite unique index; this collection loses its first insert to a rival that
    creates the position, as two simultaneous arrivals would. A real run proves the index itself."""
    class Racing(FakeCollection):
        raced = False

        def insert_one(self, doc, *a, **kw):
            if not Racing.raced and doc.get("flow") == "INBOUND":
                Racing.raced = True
                rival = copy.deepcopy(doc)
                rival.update(paymentIds=["PAY-rival"], entryCount=1, expectedAmountCents=777,
                             achFileIds=["ACHF-rival"])
                super().insert_one(rival)
                raise DuplicateKeyError("E11000 idx_settlement_position_ach_net_unique")
            return super().insert_one(doc, *a, **kw)
    db["settlementPositions"] = Racing([])

    deliver(service, scenarios.happy_payroll()[:1])

    [position] = inbound_positions(db)
    assert Racing.raced
    assert position["paymentIds"] == ["PAY-rival", db["payments"].docs[0]["paymentId"]]
    assert position["expectedAmountCents"] == 777 + 125_000 and position["entryCount"] == 2


# --- A-R3, deterministic (arrival half; the posting half is in test_ach_inbound_settlement) ---

@pytest.fixture
def a_r3(db, service):
    without_rollback(db)
    return deliver(service, scenarios.a_r3())


def test_a_r3_the_411_entry_file_is_stored_received_with_411_payments_and_the_exact_gap(db, a_r3):
    _, result = a_r3

    assert result["status"] == "RECEIVED" and result["entries"]["failed"] == []
    assert len(db["payments"].docs) == 411 and len(result["entries"]["queued"]) == 411
    [file_doc] = db["achFiles"].docs
    assert file_doc["status"] == "RECEIVED"
    assert {p["kind"] for p in file_doc["problems"]} == {"CONTROL", "MALFORMED_ENTRY"}
    assert file_doc["contents"] == {"returns": 0, "nocs": 0, "entries": 411, "held": 0}
    [exception] = exceptions(db, "ACH_FILE_INCOMPLETE")
    evidence = exception["detail"]["evidence"]
    assert evidence["stated"] == {"entryCount": 412, "totalCreditCents": 241_890_000,
                                  "totalDebitCents": 0}
    assert evidence["parsed"] == {"entryCount": 411, "totalCreditCents": 239_610_000,
                                  "totalDebitCents": 0}
    assert evidence["explainedDifference"] == {"entryCount": 1, "totalCreditCents": 2_280_000,
                                               "totalDebitCents": 0}
    [malformed] = evidence["malformedEntries"]
    assert malformed["amountCents"] == 2_280_000 and malformed["line"] == 202
    assert malformed["rawRecord"].startswith("622")
    detail = exception["detail"]
    assert (detail["expectedAmount"], detail["actualAmount"], detail["discrepancyAmount"]) == (
        2_418_900.0, 2_396_100.0, 22_800.0)
    assert exception["paymentId"] == file_doc["achFileId"]
    assert exception["subjectRef"] == {"kind": "ACH_FILE", "achFileId": file_doc["achFileId"]}
    assert exception["source"] == {"stage": "1 receive", "service": "transactions-service"}
    [position] = inbound_positions(db)
    assert position["expectedAmountCents"] == 239_610_000 and position["entryCount"] == 411


def test_a_r3_the_retransmission_creates_only_the_missing_payment_and_closes_the_gap(
        db, service, a_r3):
    balances = {a["accountId"]: copy.deepcopy(a["balance"]) for a in db["accounts"].docs}
    whole = service.ach_gateway.retransmit(
        scenarios.a_r3(), window=WINDOW, settlement_date=SETTLES, now_et=NOW_ET, scenario="A-R3")

    result = inbound.receive(service, whole.text, now=NOW, delivery=whole.delivery)

    assert result["status"] == "PROCESSED" and result["problems"] == []
    assert len(result["entries"]["alreadyReceived"]) == 411
    assert len(result["entries"]["queued"]) == 412
    assert len(db["payments"].docs) == 412 and len(db["paymentExecutions"].docs) == 412
    original, retransmitted = db["achFiles"].docs
    assert retransmitted["retransmissionOf"] == original["achFileId"]
    assert original["status"] == "PROCESSED" and retransmitted["status"] == "PROCESSED"
    [exception] = exceptions(db, "ACH_FILE_INCOMPLETE")
    assert exception["status"] == "RESOLVED"
    assert exception["resolution"]["action"] == "RETRANSMISSION_RECEIVED"
    new = next(p for p in db["payments"].docs if p["amount"] == 22_800.0)
    assert new["achDetails"]["achFileId"] == retransmitted["achFileId"]
    assert {a["accountId"]: a["balance"] for a in db["accounts"].docs} == balances   # nothing posted
    [position] = inbound_positions(db)
    assert position["expectedAmountCents"] == 241_890_000 and position["entryCount"] == 412
    assert position["achFileIds"] == sorted([original["achFileId"], retransmitted["achFileId"]])


def test_a_retransmission_that_is_still_incomplete_closes_nothing(db, service, a_r3):
    again = service.ach_gateway.inbound_file(
        scenarios.a_r3(), window=WINDOW, settlement_date=SETTLES, now_et=NOW_ET, file_id_modifier="B")

    result = inbound.receive(service, again.text, now=NOW, delivery=again.delivery)

    assert result["status"] == "RECEIVED"
    assert db["achFiles"].docs[1]["retransmissionOf"] == db["achFiles"].docs[0]["achFileId"]
    assert [e["status"] for e in exceptions(db, "ACH_FILE_INCOMPLETE")] == ["OPEN", "OPEN"]
    assert db["achFiles"].docs[0]["status"] == "RECEIVED" and len(db["payments"].docs) == 411


@pytest.mark.parametrize("change", [
    {"totalCreditCents": 241_890_001},        # one cent more than the malformed entry carries
    {"entryHash": 1},                         # a hash gap the malformed entry's bank id does not explain
    {"batchCount": 2},                        # a field no malformed record can explain
])
def test_an_unexplained_gap_rejects_the_whole_file_and_applies_nothing(db, service, change):
    without_rollback(db)
    built = service.ach_gateway.inbound_file(
        scenarios.a_r3(), window=WINDOW, settlement_date=SETTLES, now_et=NOW_ET)
    text = restate_file_control(built.text, **change)

    result = inbound.receive(service, text, now=NOW, delivery=built.delivery)

    assert result["status"] == "REJECTED" and result["entries"] is None
    assert db["payments"].docs == [] and db["settlementPositions"].docs == []
    assert [e["category"] for e in db["exceptions"].docs] == ["ACH_FILE_REJECTED"]


def test_a_batch_control_gap_with_no_malformed_entry_in_it_rejects_the_file(db, service):
    built = service.ach_gateway.inbound_file(
        [credit(), credit(account_number="828299311", amount_cents=500, individual_name="X")],
        window=WINDOW, settlement_date=SETTLES, now_et=NOW_ET)
    lines = built.text.split("\n")
    batch_layout = rec.LAYOUTS[rec.BATCH_CONTROL]
    index = next(i for i, line in enumerate(lines) if line[:1] == rec.BATCH_CONTROL)
    lines[index] = encode(batch_layout, {**decode(batch_layout, lines[index]),
                                         "totalCreditCents": 125_001})[0]      # no malformed entry

    result = inbound.receive(service, "\n".join(lines), now=NOW, delivery=built.delivery)

    assert result["status"] == "REJECTED" and db["payments"].docs == []


def test_a_gap_in_a_return_file_is_never_an_incomplete_file():
    assert ach_inbound_files._is_payment_file({"entries": 1, "returns": 0, "nocs": 0})
    assert not ach_inbound_files._is_payment_file({"entries": 1, "returns": 1, "nocs": 0})
    assert not ach_inbound_files._is_payment_file({"entries": 1, "returns": 0, "nocs": 1})
    assert not ach_inbound_files._is_payment_file({"entries": 0, "returns": 0, "nocs": 0})
