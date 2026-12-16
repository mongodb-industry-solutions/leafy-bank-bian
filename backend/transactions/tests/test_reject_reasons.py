"""Reject reason catalog (wire rejects plan R1): codes, text, initiator, applicability."""

import pytest

from contexts.financial_gateway.domain import pacs002
from contexts.payment_order_initiation.domain import reject_reasons as rr
from contexts.payment_order_initiation.domain.reject_reasons import (
    BANK_VALIDATION, DOMESTIC, INCOMING, INTERNATIONAL, NETWORK_OR_INTERMEDIARY,
    OUTGOING, OWN_COMPLIANCE, RECEIVING_BANK, RejectReasonError, resolve,
)


def test_catalog_holds_the_pdf_four_plus_the_codes_already_emitted():
    assert set(rr.codes()) == {"AC03", "RC01", "RR03", "RR04", "AC01", "AC04", "FF01"}


@pytest.mark.parametrize("code,direction,wire_type,initiator", [
    ("AC03", INCOMING, INTERNATIONAL, BANK_VALIDATION),
    ("RC01", OUTGOING, INTERNATIONAL, NETWORK_OR_INTERMEDIARY),
    ("RC01", OUTGOING, DOMESTIC, NETWORK_OR_INTERMEDIARY),
    ("RR03", INCOMING, INTERNATIONAL, BANK_VALIDATION),
    ("RR04", OUTGOING, DOMESTIC, OWN_COMPLIANCE),
    ("RR04", OUTGOING, INTERNATIONAL, OWN_COMPLIANCE),
    ("RR04", INCOMING, INTERNATIONAL, OWN_COMPLIANCE),
    ("AC01", INCOMING, DOMESTIC, BANK_VALIDATION),
    ("AC04", INCOMING, INTERNATIONAL, BANK_VALIDATION),
    ("FF01", OUTGOING, DOMESTIC, NETWORK_OR_INTERMEDIARY),
])
def test_resolve_returns_code_text_and_initiator(code, direction, wire_type, initiator):
    reason = resolve(code, direction, wire_type)
    assert reason.code == code
    assert reason.initiator == initiator
    assert reason.text


@pytest.mark.parametrize("code", [None, "", "XX99", "ac03", 3])
def test_unknown_code_is_refused(code):
    with pytest.raises(RejectReasonError, match="Unknown reject reason code"):
        resolve(code, OUTGOING, INTERNATIONAL)


@pytest.mark.parametrize("code", ["AC03", "RR03"])
def test_outgoing_cannot_be_rejected_by_the_receiving_bank(code):
    with pytest.raises(RejectReasonError, match="return after settlement"):
        resolve(code, OUTGOING, DOMESTIC)
    with pytest.raises(RejectReasonError, match="cannot reject"):
        resolve(code, OUTGOING, INTERNATIONAL)


@pytest.mark.parametrize("code", ["AC03", "RR03"])
def test_incoming_validation_rejects_are_cross_border_only(code):
    assert resolve(code, INCOMING, INTERNATIONAL).initiator == BANK_VALIDATION
    with pytest.raises(RejectReasonError, match="cannot reject"):
        resolve(code, INCOMING, DOMESTIC)


@pytest.mark.parametrize("code,direction", [
    ("RC01", INCOMING),
    ("FF01", INCOMING),
    ("AC01", OUTGOING),
    ("AC04", OUTGOING),
])
def test_code_that_does_not_apply_to_the_direction_is_refused(code, direction):
    with pytest.raises(RejectReasonError, match="cannot reject"):
        resolve(code, direction, INTERNATIONAL)


def test_codes_for_lists_what_a_selector_may_offer():
    assert set(rr.codes_for(OUTGOING, DOMESTIC)) == {"RC01", "RR04", "FF01"}
    assert set(rr.codes_for(OUTGOING, INTERNATIONAL)) == {"RC01", "RR04", "FF01"}
    assert set(rr.codes_for(INCOMING, DOMESTIC)) == {"RR04", "AC01", "AC04"}
    assert set(rr.codes_for(INCOMING, INTERNATIONAL)) == {"AC03", "RR03", "RR04", "AC01", "AC04"}


def test_leafy_validation_rc01_is_raised_by_our_own_bank():
    reason = rr.leafy_validation_rc01()
    assert (reason.code, reason.initiator) == ("RC01", BANK_VALIDATION)
    assert reason.text == resolve("RC01", OUTGOING, DOMESTIC).text


def test_catalog_agrees_with_the_inbound_pacs002_reason_text():
    for code, text in pacs002.REASON_TEXT.items():
        if code in ("AC01", "AC04"):
            assert resolve(code, INCOMING, DOMESTIC).text == text
