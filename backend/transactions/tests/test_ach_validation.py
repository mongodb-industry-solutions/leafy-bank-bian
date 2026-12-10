"""ACH entry validation rules (phase 2, item 2.6)."""

from datetime import date

import pytest

from contexts.payment_rail.domain import ach_validation as v
from contexts.payment_rail.domain.nacha_parser import parse
from tests.test_nacha_core import SAMPLE


def _codes(issues):
    return [i.code for i in issues]


# --- routing numbers --------------------------------------------------------------

def test_the_four_routing_numbers_in_the_sample_file_pass_the_checksum():
    parsed = parse(SAMPLE)
    header = parsed["fileHeader"]
    numbers = [header["immediateDestination"].strip(), header["immediateOrigin"].strip()]
    numbers += [e["receivingDfiId"] + e["checkDigit"]
                for b in parsed["batches"] for e in b["entries"]]
    assert sorted(set(numbers)) == ["111222337", "123456780", "223344556", "876543212"]
    for number in numbers:
        assert v.routing_number_issues(number) == []


@pytest.mark.parametrize("routing", ["111222337", "123456780"])
def test_a_changed_digit_fails_the_checksum(routing):
    changed = routing[:4] + str((int(routing[4]) + 1) % 10) + routing[5:]
    assert _codes(v.routing_number_issues(changed)) == ["ROUTING_CHECKSUM"]


@pytest.mark.parametrize("routing", ["12345678", "1234567890", "12345678A", "", "         "])
def test_a_routing_number_must_be_nine_digits(routing):
    assert _codes(v.routing_number_issues(routing)) == ["ROUTING_FORMAT"]


# --- transaction code against account type and direction --------------------------

@pytest.mark.parametrize("account_type, direction, code", [
    ("CHECKING", "CREDIT", "22"), ("CHECKING", "DEBIT", "27"),
    ("SAVINGS", "CREDIT", "32"), ("SAVINGS", "DEBIT", "37"),
])
def test_the_four_origination_codes(account_type, direction, code):
    assert v.transaction_code(account_type, direction) == code
    assert v.transaction_code_issues(code, account_type, direction) == []


@pytest.mark.parametrize("code, account_type, direction, expected", [
    ("22", "SAVINGS", "CREDIT", ["TXN_CODE_ACCOUNT_TYPE"]),
    ("32", "CHECKING", "CREDIT", ["TXN_CODE_ACCOUNT_TYPE"]),
    ("27", "CHECKING", "CREDIT", ["TXN_CODE_DIRECTION"]),
    ("22", "CHECKING", "DEBIT", ["TXN_CODE_DIRECTION"]),
    ("37", "CHECKING", "CREDIT", ["TXN_CODE_ACCOUNT_TYPE", "TXN_CODE_DIRECTION"]),
    ("22", "MONEY_MARKET", "CREDIT", ["TXN_CODE_ACCOUNT_TYPE"]),
    ("23", "CHECKING", "CREDIT", ["TXN_CODE_UNSUPPORTED"]),
    ("99", "CHECKING", "CREDIT", ["TXN_CODE_UNSUPPORTED"]),
])
def test_a_code_that_disagrees_with_account_type_or_direction_is_refused(
        code, account_type, direction, expected):
    assert _codes(v.transaction_code_issues(code, account_type, direction)) == expected


def test_no_transaction_code_exists_for_an_unknown_account_type():
    with pytest.raises(ValueError):
        v.transaction_code("MONEY_MARKET", "CREDIT")


# --- SEC code against receiver type ---------------------------------------------------

def test_sec_is_derived_from_the_receiver_account_type():
    assert v.sec_code_for("CONSUMER") == "PPD"
    assert v.sec_code_for("BUSINESS") == "CCD"
    with pytest.raises(ValueError):
        v.sec_code_for("GOVERNMENT")


@pytest.mark.parametrize("sec, receiver, expected", [
    ("PPD", "CONSUMER", []), ("CCD", "BUSINESS", []),
    ("CCD", "CONSUMER", ["SEC_RECEIVER_MISMATCH"]),
    ("PPD", "BUSINESS", ["SEC_RECEIVER_MISMATCH"]),
    ("WEB", "CONSUMER", ["SEC_UNSUPPORTED"]), ("TEL", "CONSUMER", ["SEC_UNSUPPORTED"]),
    ("IAT", "BUSINESS", ["SEC_UNSUPPORTED"]),
    ("PPD", "GOVERNMENT", ["RECEIVER_TYPE_UNKNOWN"]),
])
def test_sec_must_be_ppd_or_ccd_and_match_the_receiver(sec, receiver, expected):
    assert _codes(v.sec_code_issues(sec, receiver)) == expected


def test_sec_says_nothing_about_credit_or_debit():
    """PPD and CCD identify the account class; either can be a credit or a debit."""
    for direction in ("CREDIT", "DEBIT"):
        assert v.sec_code_issues("PPD", "CONSUMER") == []
        assert v.transaction_code_issues(v.transaction_code("CHECKING", direction),
                                         "CHECKING", direction) == []


# --- trace numbers --------------------------------------------------------------------

def test_a_trace_number_is_the_odfi_id_and_a_seven_digit_sequence():
    assert v.build_trace_number("87654321", 3) == "876543210000003"
    assert v.parse_trace_number("876543210000003") == ("87654321", 3)
    assert v.parse_trace_number(v.build_trace_number("87654321", 9_999_999)) == (
        "87654321", 9_999_999)


@pytest.mark.parametrize("odfi, sequence", [("8765432", 1), ("87654321", -1),
                                            ("87654321", 10_000_000), ("8765432A", 1)])
def test_a_trace_number_that_does_not_fit_is_refused(odfi, sequence):
    with pytest.raises(ValueError):
        v.build_trace_number(odfi, sequence)


def test_a_malformed_trace_number_does_not_parse():
    for bad in ("87654321000000", "87654321000000X", ""):
        with pytest.raises(ValueError):
            v.parse_trace_number(bad)


# --- effective date -----------------------------------------------------------------------

THURSDAY = date(2026, 12, 10)


@pytest.mark.parametrize("effective, today, expected", [
    (date(2026, 12, 11), THURSDAY, []),                                  # next banking day
    (THURSDAY, THURSDAY, []),                                            # today
    (date(2026, 12, 9), THURSDAY, []),                                   # past: same-day eligible
    (date(2026, 12, 5), THURSDAY, []),                                   # a past weekend is not checked
    (date(2026, 12, 12), THURSDAY, ["EFFECTIVE_DATE_NOT_BANKING_DAY"]),  # Saturday
    (date(2026, 12, 25), THURSDAY, ["EFFECTIVE_DATE_NOT_BANKING_DAY"]),  # Christmas
])
def test_the_effective_date_rules(effective, today, expected):
    assert _codes(v.effective_date_issues(effective, today)) == expected
