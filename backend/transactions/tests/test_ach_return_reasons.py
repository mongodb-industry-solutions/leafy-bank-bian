"""ACH return and change code catalogs (phase 5, item 5.1)."""

import pytest

from contexts.payment_orchestration.domain import ach_windows
from contexts.payment_rail.domain import ach_return_reasons as r


def test_a_credit_can_come_back_as_no_account_or_closed():
    for code in ("R02", "R03"):
        for sec in ("PPD", "CCD"):
            assert r.resolve_return(code, "CREDIT", sec).code == code


def test_insufficient_funds_returns_a_debit_only():
    assert r.resolve_return("R01", "DEBIT", "CCD").text == "Insufficient funds"
    with pytest.raises(r.ReturnReasonError, match="cannot return an ACH credit"):
        r.resolve_return("R01", "CREDIT", "PPD")


@pytest.mark.parametrize("code", ["R05", "R07", "R10", "R11"])
def test_consumer_unauthorized_codes_are_ppd_debits_only(code):
    assert r.resolve_return(code, "DEBIT", "PPD").initiator == "RDFI"
    with pytest.raises(r.ReturnReasonError, match="cannot return a CCD entry"):
        r.resolve_return(code, "DEBIT", "CCD")
    with pytest.raises(r.ReturnReasonError, match="credit"):
        r.resolve_return(code, "CREDIT", "PPD")


def test_the_corporate_unauthorized_code_is_a_ccd_debit_only():
    assert r.resolve_return("R29", "DEBIT", "CCD").code == "R29"
    with pytest.raises(r.ReturnReasonError, match="cannot return a PPD entry"):
        r.resolve_return("R29", "DEBIT", "PPD")


@pytest.mark.parametrize("direction", ["CREDIT", "DEBIT"])
@pytest.mark.parametrize("sec_code", ["PPD", "CCD"])
def test_account_frozen_returns_either_direction_and_either_sec_code(direction, sec_code):
    reason = r.resolve_return("R16", direction, sec_code)
    assert reason.code == "R16" and reason.initiator == "RDFI"
    assert r.return_text("R16").startswith("Account frozen")


@pytest.mark.parametrize("code", [None, "", "R99", "AC04", 3])
def test_an_unknown_code_is_refused_and_lists_the_valid_ones(code):
    with pytest.raises(r.ReturnReasonError, match="R01"):
        r.resolve_return(code, "CREDIT", "PPD")


def test_every_return_code_the_catalog_knows_has_a_deadline_class():
    # the catalog and the deadline table must agree on the long-window codes
    for code in ach_windows.LONG_RETURN_CODES:
        assert code in r.return_codes()


def test_return_text_is_none_for_an_unknown_code():
    assert r.return_text("R03") == "No account / unable to locate account"
    assert r.return_text("R99") is None


# --- NOC ---------------------------------------------------------------------------------

def test_change_codes_name_the_fields_they_correct():
    assert r.corrected_fields("C01") == ("accountNumber",)
    assert r.corrected_fields("C02") == ("routingNumber",)
    assert r.corrected_fields("C03") == ("routingNumber", "accountNumber")
    assert r.corrected_fields("C05") == ("transactionCode",)


def test_corrected_data_is_29_characters_and_round_trips():
    for code, values in [
        ("C01", {"accountNumber": "987654321"}),
        ("C02", {"routingNumber": "111222337"}),
        ("C03", {"routingNumber": "111222337", "accountNumber": "123456789"}),
        ("C05", {"transactionCode": "32"}),
    ]:
        data = r.format_corrected_data(code, values)
        assert len(data) == r.CORRECTED_DATA_WIDTH
        assert r.parse_corrected_data(code, data) == values


def test_c03_puts_the_routing_number_before_the_account_number():
    data = r.format_corrected_data("C03", {"routingNumber": "111222337", "accountNumber": "55"})
    assert data[:9] == "111222337" and data[9:11] == "55"


def test_corrected_data_missing_or_too_long_is_refused():
    with pytest.raises(r.ChangeCodeError, match="needs accountNumber"):
        r.format_corrected_data("C01", {})
    with pytest.raises(r.ChangeCodeError, match="at most 17"):
        r.format_corrected_data("C01", {"accountNumber": "1" * 18})
    with pytest.raises(r.ChangeCodeError, match="no accountNumber"):
        r.parse_corrected_data("C03", "111222337" + " " * 20)


def test_an_unknown_change_code_is_refused():
    with pytest.raises(r.ChangeCodeError, match="C01"):
        r.corrected_fields("C99")
    assert r.change_text("C01") == "Incorrect account number"
    assert r.change_text("C99") is None
