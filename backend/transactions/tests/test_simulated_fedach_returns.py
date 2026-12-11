"""The simulated operator's return and NOC files (ACH phase 5, item 5.3)."""

from datetime import datetime

import pytest

from contexts.payment_rail.adapters import simulated_fedach as fed
from contexts.payment_rail.domain import ach_return_reasons as reasons
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.ports.ach_gateway import (
    AchGatewayUnavailable, AchNocItem, AchReturnItem, NullAchGateway)

NOW = datetime(2026, 12, 15, 6, 0)
gateway = fed.SimulatedFedAch()


def _return(trace="876543210000001", code="R03", cents=140_000, **kw):
    base = dict(original_trace_number=trace, return_code=code, amount_cents=cents,
                original_transaction_code="22", sec_code="PPD",
                receiving_routing_number="111222337", account_number="123456789",
                individual_name="JANE DOE", individual_id="EMP00123",
                company_name="ABC MFG INC", company_id="1123456789")
    return AchReturnItem(**{**base, **kw})


def _noc(trace="876543210000001", code="C01", corrected=None, **kw):
    base = dict(original_trace_number=trace, change_code=code,
                corrected=corrected or {"accountNumber": "555566667"},
                original_transaction_code="22", sec_code="PPD",
                receiving_routing_number="111222337", account_number="123456789",
                individual_name="JANE DOE", company_name="ABC MFG INC", company_id="1123456789")
    return AchNocItem(**{**base, **kw})


def _entries(parsed):
    return [e for b in parsed["batches"] for e in b["entries"]]


def test_a_return_file_parses_clean_and_names_the_original_entry():
    parsed = parse(gateway.return_file([_return()], now_et=NOW))
    assert parsed["malformed"] == [] and parsed["structuralErrors"] == []
    assert parsed["controlDiscrepancies"] == []
    (entry,) = _entries(parsed)
    assert entry["transactionCode"] == "21" and entry["amountCents"] == 140_000
    assert entry["receivingDfiId"] == "87654321"                    # back to Leafy
    assert entry["addenda"][0]["returnReasonCode"] == "R03"
    assert entry["addenda"][0]["originalTraceNumber"] == "876543210000001"
    assert parsed["fileHeader"]["immediateDestination"].strip() == "876543212"


def test_the_return_entry_code_follows_the_original():
    parsed = parse(gateway.return_file(
        [_return(original_transaction_code="27", code="R01", sec_code="CCD")], now_et=NOW))
    assert _entries(parsed)[0]["transactionCode"] == "26"


def test_an_orphan_trace_number_survives_into_the_file():
    orphan = "999999990000042"
    parsed = parse(gateway.return_file([_return(trace=orphan)], now_et=NOW))
    assert _entries(parsed)[0]["addenda"][0]["originalTraceNumber"] == orphan


def test_items_batch_by_sec_company_and_receiving_bank_with_ties():
    parsed = parse(gateway.return_file([
        _return(trace="876543210000001"),
        _return(trace="876543210000002", cents=5_000),
        _return(trace="876543210000003", sec_code="CCD", original_transaction_code="22",
                company_id="1987654321", receiving_routing_number="223344556"),
    ], now_et=NOW))
    assert len(parsed["batches"]) == 2
    assert sorted(len(b["entries"]) for b in parsed["batches"]) == [1, 2]
    assert parsed["controlDiscrepancies"] == []
    traces = [e["traceNumber"] for e in _entries(parsed)]
    assert len(set(traces)) == 3 and all(len(t) == 15 for t in traces)


def test_a_noc_file_carries_zero_dollar_entries_and_corrected_data():
    parsed = parse(gateway.noc_file([_noc()], now_et=NOW))
    assert parsed["malformed"] == [] and parsed["controlDiscrepancies"] == []
    (entry,) = _entries(parsed)
    assert entry["amountCents"] == 0
    addenda = entry["addenda"][0]
    assert addenda["changeCode"] == "C01"
    assert reasons.parse_corrected_data("C01", addenda["correctedData"]) == {
        "accountNumber": "555566667"}


def test_the_same_items_and_time_give_the_same_bytes():
    assert gateway.return_file([_return()], now_et=NOW) == gateway.return_file([_return()], now_et=NOW)


def test_an_empty_file_is_refused():
    with pytest.raises(ValueError, match="at least one item"):
        gateway.return_file([], now_et=NOW)


def test_the_null_gateway_cannot_produce_return_or_noc_files():
    for call in (lambda: NullAchGateway().return_file([_return()], now_et=NOW),
                 lambda: NullAchGateway().noc_file([_noc()], now_et=NOW)):
        with pytest.raises(AchGatewayUnavailable):
            call()
