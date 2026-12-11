"""ACH phase 6.3: the simulated operator delivers payment files to Leafy, advises, retransmits."""

import itertools
from datetime import datetime

import pytest

from contexts.payment_rail.adapters import ach_inbound_scenarios as scenarios
from contexts.payment_rail.adapters import simulated_fedach as fed
from contexts.payment_rail.domain import nacha_controls
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.ports.ach_gateway import (
    AchGatewayUnavailable, AchInboundEntry, NullAchGateway)

NOW = datetime(2026, 12, 15, 9, 30)
DELIVERY = dict(window="SAME_DAY_1", settlement_date="2026-12-15", now_et=NOW)
operator = fed.SimulatedFedAch()


def _entries(parsed):
    return [e for b in parsed["batches"] for e in b["entries"]]


def _file(entries, **kw):
    return operator.inbound_file(entries, **{**DELIVERY, **kw})


def _file_gaps(parsed):
    return [d for d in parsed["controlDiscrepancies"] if d["scope"] == "FILE"]


# --- delivery ------------------------------------------------------------------------

def test_the_delivery_envelope_carries_the_window_and_settlement_date():
    delivered = _file(scenarios.happy_payroll())
    assert delivered.delivery == {"window": "SAME_DAY_1", "settlementDate": "2026-12-15"}


def test_the_file_runs_from_the_operator_to_leafy():
    header = parse(_file(scenarios.happy_payroll()).text)["fileHeader"]
    assert header["immediateOrigin"].strip() == "123456780"
    assert header["immediateDestination"].strip() == "876543212"
    assert (header["fileCreationDate"], header["fileCreationTime"]) == ("261215", "0930")
    assert header["fileIdModifier"] == "A"


def test_the_scenario_name_rides_in_the_header_reference_code():
    assert parse(_file(scenarios.happy_payroll(), scenario="PAYROLL").text)[
        "fileHeader"]["referenceCode"] == "PAYROLL"


def test_an_empty_file_is_refused():
    with pytest.raises(ValueError):
        _file([])


# --- scenario fixtures: files parse back, controls tie ------------------------------------

def test_happy_payroll_parses_back_and_ties_out():
    parsed = parse(_file(scenarios.happy_payroll()).text)
    assert parsed["malformed"] == [] and parsed["structuralErrors"] == []
    assert parsed["controlDiscrepancies"] == []
    entries = _entries(parsed)
    assert len(entries) == 5 and {e["transactionCode"] for e in entries} == {"22", "32"}
    assert parsed["fileControl"]["totalCreditCents"] == 629_625
    assert {e["receivingDfiId"] for e in entries} == {"87654321"}      # every entry is to Leafy


def test_ccd_debit_is_the_pdf_samples_4850_dollar_debit():
    parsed = parse(_file(scenarios.ccd_debit()).text)
    assert parsed["controlDiscrepancies"] == []
    (batch,) = parsed["batches"]
    assert batch["header"]["standardEntryClass"] == "CCD"
    (entry,) = batch["entries"]
    assert (entry["transactionCode"], entry["amountCents"]) == ("27", 485_000)
    assert entry["dfiAccountNumber"] == "310028841"
    assert parsed["fileControl"]["totalDebitCents"] == 485_000


def test_a_c3_has_a_same_day_debit_and_a_later_credit_on_one_account():
    case = scenarios.a_c3()
    debit = parse(_file(case["debit"]).text)
    credit = parse(_file(case["credit"], window="NEXT_DAY", settlement_date="2026-12-16").text)
    assert debit["controlDiscrepancies"] == [] and credit["controlDiscrepancies"] == []
    (d,), (c,) = _entries(debit), _entries(credit)
    assert (d["transactionCode"], d["amountCents"]) == ("27", 980_000)
    assert (c["transactionCode"], c["amountCents"]) == ("22", 400_000)
    assert d["dfiAccountNumber"] == c["dfiAccountNumber"] == "989800989"


def test_every_scenario_entry_has_a_valid_trace_under_its_originating_bank():
    for entries in (scenarios.happy_payroll(), scenarios.ccd_debit(), scenarios.a_c3()["debit"]):
        parsed = parse(_file(entries).text)
        for batch in parsed["batches"]:
            for entry in batch["entries"]:
                assert entry["traceNumber"].startswith(batch["header"]["odfiIdentification"])
                assert len(entry["traceNumber"]) == 15


def test_scenarios_use_their_own_originating_banks_so_traces_never_collide():
    banks = [{e.originator_odfi_id for e in entries} for entries in (
        scenarios.happy_payroll(), scenarios.ccd_debit(), scenarios.a_c3()["debit"],
        scenarios.a_c3()["credit"], scenarios.a_r3())]
    assert len(set().union(*banks)) == len(banks) and all(len(b) == 1 for b in banks)


# --- A-R3 -----------------------------------------------------------------------------

def _a_r3():
    return _file(scenarios.a_r3(), window="NEXT_DAY", settlement_date="2026-12-16",
                 scenario="A-R3")


def test_a_r3_states_412_entries_and_2418900_dollars_but_parses_411_and_2396100():
    parsed = parse(_a_r3().text)
    stated = parsed["fileControl"]
    assert (stated["entryAddendaCount"], stated["totalCreditCents"]) == (412, 241_890_000)
    entries = _entries(parsed)
    assert len(entries) == 411 and sum(e["amountCents"] for e in entries) == 239_610_000


def test_a_r3_malformed_entry_survives_with_its_amount():
    parsed = parse(_a_r3().text)
    (held,) = parsed["malformed"]
    assert held["amountCents"] == 2_280_000 and held["transactionCode"] == "22"
    assert held["receivingDfiId"] == "87654321" and len(held["rawRecord"]) == 94
    assert parsed["structuralErrors"] == []


def test_a_r3_gap_is_exactly_the_malformed_entry():
    parsed = parse(_a_r3().text)
    gaps = _file_gaps(parsed)
    by_field = {d["field"]: d["difference"] for d in gaps}
    assert by_field["entryAddendaCount"] == 1 and by_field["totalCreditCents"] == 2_280_000
    assert nacha_controls.gap_explained_by(gaps, parsed["malformed"]) is True


def test_a_r3_entries_are_not_all_the_same_amount_but_all_are_credits_to_leafy():
    intended = scenarios.a_r3()
    assert len(intended) == 412 and sum(e.malformed for e in intended) == 1
    assert intended[scenarios.A_R3_MALFORMED_POSITION - 1].malformed
    assert {e.transaction_code for e in intended} == {"22"}
    assert sum(e.amount_cents for e in intended) == scenarios.A_R3_STATED_CREDIT_CENTS


# --- retransmission ----------------------------------------------------------------------

def test_a_retransmission_is_the_complete_file_with_the_same_header_key_and_new_bytes():
    first = _a_r3()
    again = operator.retransmit(scenarios.a_r3(), window="NEXT_DAY", settlement_date="2026-12-16",
                                now_et=NOW, scenario="A-R3")
    assert again.text != first.text
    assert again.delivery == first.delivery
    new, old = parse(again.text), parse(first.text)
    assert new["malformed"] == [] and new["controlDiscrepancies"] == []
    assert len(_entries(new)) == 412
    for key in ("immediateOrigin", "fileCreationDate", "fileCreationTime"):
        assert new["fileHeader"][key] == old["fileHeader"][key]
    assert new["fileHeader"]["fileIdModifier"] == "B"


def test_a_retransmission_carries_the_same_trace_numbers_as_the_original():
    old = parse(_a_r3().text)
    new = parse(operator.retransmit(scenarios.a_r3(), window="NEXT_DAY",
                                    settlement_date="2026-12-16", now_et=NOW).text)
    old_traces = {e["traceNumber"] for e in _entries(old)}
    new_traces = {e["traceNumber"] for e in _entries(new)}
    assert old_traces < new_traces and len(new_traces - old_traces) == 1
    assert (new_traces - old_traces) == {held["rawRecord"][-15:] for held in old["malformed"]}


def test_a_retransmission_hash_differs_from_the_original():
    import hashlib
    first = _a_r3().text
    again = operator.retransmit(scenarios.a_r3(), window="NEXT_DAY", settlement_date="2026-12-16",
                                now_et=NOW).text
    assert hashlib.sha256(first.encode()).hexdigest() != hashlib.sha256(again.encode()).hexdigest()


# --- determinism -------------------------------------------------------------------------

@pytest.mark.parametrize("build", [
    scenarios.happy_payroll, scenarios.ccd_debit, scenarios.a_r3,
    lambda: scenarios.a_c3()["debit"]])
def test_output_is_byte_deterministic(build):
    assert _file(build()).text == _file(build()).text


# --- advice ------------------------------------------------------------------------------

def _advice(outcome, **kw):
    return operator.inbound_advice(window="SAME_DAY_1", direction="CREDIT",
                                   settlement_date="2026-12-15", expected_cents=1_000_000,
                                   outcome=outcome, **kw)


@pytest.mark.parametrize("window, direction", list(itertools.product(
    ("SAME_DAY_1", "SAME_DAY_2", "SAME_DAY_3", "NEXT_DAY"), ("CREDIT", "DEBIT"))))
def test_every_window_and_direction_gets_all_four_outcomes(window, direction):
    def advise(outcome, short=0):
        return operator.inbound_advice(window=window, direction=direction,
                                       settlement_date="2026-12-15", expected_cents=500_000,
                                       outcome=outcome, short_by_cents=short)
    matched = advise(fed.MATCHED)
    assert (matched.actual_cents, matched.outcome) == (500_000, fed.MATCHED)
    assert (matched.window, matched.direction, matched.settlement_date) == (
        window, direction, "2026-12-15")
    assert advise(fed.UNMATCHED, 1_500).actual_cents == 498_500
    assert advise(fed.EXCEPTION).actual_cents == 0
    assert advise(fed.DELAYED) is None


def test_an_inbound_advice_is_labelled_inbound_and_simulated():
    advice = _advice(fed.MATCHED)
    assert advice.advice_ref == "ADV-IN-SAME_DAY_1-CREDIT-2026-12-15" and advice.simulated


def test_an_unknown_outcome_is_refused():
    with pytest.raises(ValueError):
        _advice("LATE")


def test_unmatched_cannot_settle_below_zero():
    assert _advice(fed.UNMATCHED, short_by_cents=5_000_000).actual_cents == 0


# --- the null gateway --------------------------------------------------------------------

def test_the_null_gateway_refuses_inbound_files_and_sends_no_advice():
    null = NullAchGateway()
    entry = AchInboundEntry("11122233", "X", "1", "PPD", "22", "123456789", 100)
    with pytest.raises(AchGatewayUnavailable):
        null.inbound_file([entry], **DELIVERY)
    with pytest.raises(AchGatewayUnavailable):
        null.retransmit([entry], **DELIVERY)
    assert null.inbound_advice(window="SAME_DAY_1", outcome=fed.MATCHED) is None
