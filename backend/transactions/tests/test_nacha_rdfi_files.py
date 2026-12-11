"""ACH phase 6.2: NACHA files with Leafy as the sender (the RDFI), still built by the same writer."""

from datetime import datetime
from pathlib import Path

import pytest

from contexts.payment_rail.adapters import simulated_fedach as fed
from contexts.payment_rail.domain import ach_return_reasons as reasons
from contexts.payment_rail.domain import ach_validation
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.domain.nacha_writer import write
from contexts.payment_rail.ports.ach_gateway import AchNocItem, AchReturnItem

NOW = datetime(2026, 12, 15, 14, 5)
LEAFY_ID, ORIGINATOR_BANK_ID = "87654321", "11122233"
ORIGINAL_TRACE = f"{ORIGINATOR_BANK_ID}0000007"
SAMPLE = (Path(__file__).resolve().parent / "fixtures/sample_nacha_ppd_ccd.ach").read_text()


def _return(**kw):
    base = dict(original_trace_number=ORIGINAL_TRACE, return_code="R01", amount_cents=980_000,
                original_transaction_code="27", sec_code="PPD",
                receiving_routing_number="876543212", account_number="989800989",
                individual_name="CLAUDE MONET", individual_id="ACCT77120",
                company_name="CITY POWER", company_id="1555000111")
    return AchReturnItem(**{**base, **kw})


def _noc(**kw):
    base = dict(original_trace_number=ORIGINAL_TRACE, change_code="C05",
                corrected={"transactionCode": "32"}, original_transaction_code="22",
                sec_code="PPD", receiving_routing_number="876543212",
                account_number="212100310", individual_name="GRACE HOPPER",
                company_name="ABC MFG INC", company_id="1123456789")
    return AchNocItem(**{**base, **kw})


def _entries(parsed):
    return [e for b in parsed["batches"] for e in b["entries"]]


def test_a_leafy_sent_return_file_has_leafy_as_origin_and_odfi():
    written = fed.rdfi_return_file([_return()], now_et=NOW)
    parsed = written["parsed"]
    assert parsed["malformed"] == [] and parsed["structuralErrors"] == []
    header = parsed["fileHeader"]
    assert header["immediateOrigin"].strip() == "876543212"          # Leafy
    assert header["immediateDestination"].strip() == "123456780"     # the operator
    (batch,) = parsed["batches"]
    assert batch["header"]["odfiIdentification"] == LEAFY_ID
    (entry,) = batch["entries"]
    assert entry["receivingDfiId"] == ORIGINATOR_BANK_ID            # the original ODFI
    assert entry["checkDigit"] == "7"
    assert entry["transactionCode"] == "26" and entry["amountCents"] == 980_000
    assert entry["traceNumber"] == f"{LEAFY_ID}0000001"


def test_the_return_addenda_names_the_original_trace_and_leafy_as_the_original_rdfi():
    (entry,) = _entries(fed.rdfi_return_file([_return()], now_et=NOW)["parsed"])
    (addenda,) = entry["addenda"]
    assert addenda["addendaTypeCode"] == "99" and addenda["returnReasonCode"] == "R01"
    assert addenda["originalTraceNumber"] == ORIGINAL_TRACE
    assert addenda["originalReceivingDfiId"] == LEAFY_ID
    assert addenda["addendaInformation"] == "Insufficient funds"
    assert addenda["traceNumber"] == entry["traceNumber"]


def test_a_leafy_sent_return_file_round_trips_and_its_controls_tie():
    written = fed.rdfi_return_file([_return(), _return(
        original_trace_number=f"{ORIGINATOR_BANK_ID}0000008", return_code="R10",
        amount_cents=5_000)], now_et=NOW)
    assert parse(written["text"]) == written["parsed"]
    assert written["parsed"]["controlDiscrepancies"] == []
    assert written["parsed"]["fileControl"]["totalCreditCents"] == 0
    assert written["parsed"]["fileControl"]["totalDebitCents"] == 985_000
    assert all(len(line) == 94 for line in written["text"].splitlines())


def test_a_leafy_sent_noc_file_carries_the_corrected_transaction_code():
    written = fed.rdfi_noc_file([_noc()], now_et=NOW)
    parsed = written["parsed"]
    assert parse(written["text"]) == parsed and parsed["controlDiscrepancies"] == []
    (batch,) = parsed["batches"]
    assert batch["header"]["odfiIdentification"] == LEAFY_ID
    (entry,) = batch["entries"]
    assert entry["amountCents"] == 0 and entry["transactionCode"] == "21"
    assert entry["receivingDfiId"] == ORIGINATOR_BANK_ID
    (addenda,) = entry["addenda"]
    assert addenda["addendaTypeCode"] == "98" and addenda["changeCode"] == "C05"
    assert addenda["originalTraceNumber"] == ORIGINAL_TRACE
    assert addenda["originalReceivingDfiId"] == LEAFY_ID
    assert reasons.parse_corrected_data("C05", addenda["correctedData"]) == {
        "transactionCode": "32"}


def test_entries_to_different_originating_banks_go_in_separate_batches_with_one_trace_run():
    written = fed.rdfi_return_file([_return(), _return(
        original_trace_number="22334455" + "0000001", company_id="1987654321")], now_et=NOW)
    batches = written["parsed"]["batches"]
    assert [b["header"]["odfiIdentification"] for b in batches] == [LEAFY_ID, LEAFY_ID]
    assert sorted(e["traceNumber"] for e in _entries(written["parsed"])) == [
        f"{LEAFY_ID}0000001", f"{LEAFY_ID}0000002"]
    assert parse(written["text"]) == written["parsed"]


def test_the_caller_can_start_the_trace_run_where_its_counter_stands():
    (entry,) = _entries(fed.rdfi_return_file([_return()], now_et=NOW, first_sequence=41)["parsed"])
    assert entry["traceNumber"] == f"{LEAFY_ID}0000041"


def test_a_leafy_sent_file_is_deterministic():
    assert (fed.rdfi_return_file([_return()], now_et=NOW)["text"]
            == fed.rdfi_return_file([_return()], now_et=NOW)["text"])


def test_leafy_sends_only_c05():
    with pytest.raises(reasons.ChangeCodeError):
        fed.rdfi_noc_file([_noc(change_code="C01", corrected={"accountNumber": "555566667"})],
                          now_et=NOW)


def test_an_empty_leafy_sent_file_is_refused():
    with pytest.raises(ValueError):
        fed.rdfi_return_file([], now_et=NOW)


def test_the_operator_side_files_are_unchanged():
    """The ODFI-side shape: the operator speaks for the receiving bank, the entry returns to Leafy."""
    item = _return(original_trace_number=f"{LEAFY_ID}0000001", receiving_routing_number="111222337")
    parsed = parse(fed.SimulatedFedAch().return_file([item], now_et=NOW))
    assert parsed["fileHeader"]["immediateDestination"].strip() == "876543212"
    (batch,) = parsed["batches"]
    assert batch["header"]["odfiIdentification"] == ORIGINATOR_BANK_ID
    assert batch["entries"][0]["receivingDfiId"] == LEAFY_ID
    assert batch["entries"][0]["addenda"][0]["originalReceivingDfiId"] == ORIGINATOR_BANK_ID


def test_the_phase_two_sample_still_round_trips_byte_for_byte():
    parsed = parse(SAMPLE)
    again = write({"fileHeader": parsed["fileHeader"], "batches": [
        {"header": b["header"], "entries": b["entries"]} for b in parsed["batches"]]})
    assert again["text"] == SAMPLE


def test_the_header_builder_is_neutral_about_who_sends():
    batches = parse(SAMPLE)["batches"]
    clean = [{"header": b["header"], "entries": b["entries"]} for b in batches]
    leafy, operator = ("876543212", "LEAFY BANK"), ("123456780", "ACH OPERATOR")
    out = fed.build_file(leafy, operator, clean, datetime(2026, 12, 3, 15, 30))
    assert out["parsed"]["fileHeader"]["immediateOrigin"].strip() == "876543212"
    back = fed.build_file(operator, leafy, clean, datetime(2026, 12, 3, 15, 30))
    assert back["parsed"]["fileHeader"]["immediateOrigin"].strip() == "123456780"


# --- helpers -----------------------------------------------------------------------

def test_the_rdfi_return_text_fits_the_addenda_field():
    assert reasons.rdfi_return_text("R01") == "Insufficient funds"
    for code in reasons.return_codes():
        assert 0 < len(reasons.rdfi_return_text(code)) <= reasons.RETURN_TEXT_WIDTH
    with pytest.raises(reasons.ReturnReasonError):
        reasons.rdfi_return_text("R99")


def test_the_rdfi_noc_corrected_data_reuses_the_catalog_format():
    data = reasons.rdfi_noc_corrected_data("C05", {"transactionCode": "32"})
    assert data == reasons.format_corrected_data("C05", {"transactionCode": "32"})
    assert len(data) == reasons.CORRECTED_DATA_WIDTH and data.startswith("32")
    with pytest.raises(reasons.ChangeCodeError):
        reasons.rdfi_noc_corrected_data("C01", {"accountNumber": "123"})
    with pytest.raises(reasons.ChangeCodeError):
        reasons.rdfi_noc_corrected_data("C05", {})


@pytest.mark.parametrize("odfi_id, digit", [
    ("87654321", "2"), ("11122233", "7"), ("22334455", "6"), ("12345678", "0")])
def test_the_routing_check_digit_completes_the_routing_numbers_in_the_directory(odfi_id, digit):
    assert ach_validation.routing_check_digit(odfi_id) == digit
    assert ach_validation.routing_number_issues(odfi_id + digit) == []


def test_the_routing_check_digit_needs_eight_digits():
    with pytest.raises(ValueError):
        ach_validation.routing_check_digit("1234")
