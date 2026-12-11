"""ACH reconciliation (phase 4.10): entry legs, the rejected-entry states, and the WINDOW item."""

from datetime import datetime, timezone

import pytest

from services import ach_reconciliation as ach
from services.reconciliation_service import (
    CLOSED_REJECTED, DISCREPANT, LEG_MATCH, LEG_MISMATCH, LEG_NOT_APPLICABLE, LEG_PENDING,
    PENDING, RECONCILED, compute_reconciliation, reconcile_payment, reconcile_settled_payments,
)
from tests._fakedb import FakeConnection

_NOW = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
PAY, OTHER, FILE, SP = "PAY-ACH-1", "PAY-ACH-2", "ACHF-1", "SP-ACH-1"
TRACE_1, TRACE_2 = "876543210000001", "876543210000002"


def _payment(pid=PAY, *, amount=250.0, state="SETTLED"):
    return {"paymentId": pid, "rail": "ACH", "direction": "OUTBOUND", "amount": amount,
            "currency": "USD", "status": state, "lifecycle": {"currentState": state, "eventCount": 1},
            "refs": {}}


def _entry(pid=PAY, trace=TRACE_1, cents=25000, status="ACKNOWLEDGED", code="ACK"):
    return {"paymentExecutionId": f"PE-{pid}", "paymentId": pid, "messageType": "nacha.entry",
            "status": status, "amountCents": cents, "traceNumber": trace, "achFileId": FILE,
            "railStatus": {"code": code}}


def _raw(*entries):
    return {"achFileId": FILE, "purpose": "ACH_FILE", "parsed": {"batches": [{"entries": [
        {"traceNumber": t, "amountCents": c} for t, c in entries]}]}}


def _principal(pid=PAY, cents=25000, status="POSTED"):
    return {"eventId": f"LE-{pid}", "idempotencyKey": pid, "postingStatus": status,
            "debitLeg": {"glAccountCode": "2111", "amount": cents},
            "creditLeg": {"glAccountCode": "1132", "amount": cents}}


def _settlement(pid=PAY, cents=25000, status="POSTED"):
    return {"eventId": f"LE-S-{pid}", "idempotencyKey": f"{pid}-SETTLEMENT", "postingStatus": status,
            "debitLeg": {"glAccountCode": "1132", "amount": cents},
            "creditLeg": {"glAccountCode": "1121", "amount": cents}}


def _reversal(pid=PAY, cents=25000, status="POSTED"):
    return {"eventId": f"LE-R-{pid}", "idempotencyKey": f"{pid}-REV", "postingStatus": status,
            "reversalOf": "TXN-1",
            "debitLeg": {"glAccountCode": "1132", "amount": cents},
            "creditLeg": {"glAccountCode": "2111", "amount": cents}}


def _position(*, ids=(PAY,), expected=25000, actual=25000, status="SETTLED", outcome="MATCHED"):
    return {"settlementPositionId": SP, "rail": "ACH", "window": "SAME_DAY_1", "direction": "CREDIT",
            "valueDate": "2026-12-10", "paymentIds": list(ids), "expectedAmountCents": expected,
            "actualAmountCents": actual, "settlementStatus": status, "outcome": outcome}


def _settled(**over):
    c = FakeConnection()
    c.seed("payments", [_payment()])
    c.seed("paymentExecutions", [_entry()])
    c.seed("canonicalJsonStorage", [_raw((TRACE_1, 25000))])
    c.seed("settlementPositions", [_position()])
    c.seed("ledgerEvents", [_principal(), _settlement()])
    return c


# --- ENTRY, settled ------------------------------------------------------------

def test_a_settled_entry_matches_on_all_three_legs():
    check = compute_reconciliation(PAY, _settled(), "db")
    assert [leg.result for leg in check.legs] == [LEG_MATCH] * 3
    assert check.overall == RECONCILED and check.settlement_position_id == SP
    assert "876543210000001" in check.legs[0].detail


def test_the_net_position_is_found_by_membership_not_by_payment_id():
    c = _settled()
    c.collections["settlementPositions"].docs[0]["paymentIds"] = [OTHER, PAY]
    assert compute_reconciliation(PAY, c, "db").legs[1].result == LEG_MATCH


def test_an_entry_the_operator_has_not_acknowledged_is_pending():
    c = _settled()
    c.collections["paymentExecutions"].docs[0]["status"] = "TRANSMITTED"
    assert compute_reconciliation(PAY, c, "db").legs[0].result == LEG_PENDING


def test_a_trace_number_missing_from_the_stored_file_is_a_discrepancy():
    c = _settled()
    c.collections["canonicalJsonStorage"].docs[0] = _raw(("999999999999999", 25000))
    check = compute_reconciliation(PAY, c, "db")
    assert check.legs[0].result == LEG_MISMATCH and "not in file" in check.legs[0].detail
    assert check.overall == DISCREPANT


def test_a_file_amount_that_differs_from_the_instruction_is_a_discrepancy():
    c = _settled()
    c.collections["canonicalJsonStorage"].docs[0] = _raw((TRACE_1, 24000))
    assert compute_reconciliation(PAY, c, "db").legs[0].result == LEG_MISMATCH


def test_an_unsettled_window_leaves_the_entry_pending_awaiting_advice():
    c = _settled()
    c.collections["settlementPositions"].docs[0].update(settlementStatus="PENDING", outcome="DELAYED")
    leg = compute_reconciliation(PAY, c, "db").legs[1]
    assert leg.result == LEG_PENDING and leg.reason == ach.REASON_AWAITING_ADVICE


def test_a_settlement_posting_for_the_wrong_amount_is_a_discrepancy():
    c = _settled()
    c.collections["ledgerEvents"].docs[1] = _settlement(cents=24000)
    assert compute_reconciliation(PAY, c, "db").legs[1].result == LEG_MISMATCH


def test_clearing_that_does_not_net_to_zero_is_a_discrepancy():
    c = _settled()
    c.collections["ledgerEvents"].docs[1]["debitLeg"]["glAccountCode"] = "1131"
    assert compute_reconciliation(PAY, c, "db").legs[2].result == LEG_MISMATCH


def test_the_sweep_reconciles_an_ach_entry_and_stamps_an_entry_level_item():
    c = _settled()
    c.collections["payments"].docs[0]["lifecycle"]["reconciliationStatus"] = None
    result = reconcile_settled_payments(c, "db", now=_NOW)
    assert result["reconciled"] == 1
    (item,) = c.collections["reconciliationItems"].docs
    assert item["level"] == "ENTRY" and item["subjectKey"] == PAY and item["overallResult"] == RECONCILED


# --- ENTRY, rejected -----------------------------------------------------------

def _rejected(*, reversed_=False, posted=True):
    c = FakeConnection()
    c.seed("payments", [_payment(state="REJECTED")])
    c.seed("paymentExecutions", [_entry(status="REJECTED", code="NOROUTE")])
    c.seed("settlementPositions", [_position(ids=(PAY, OTHER), expected=55000, actual=25000)])
    events = [_principal()] if posted else []
    if reversed_:
        events.append(_reversal())
    c.seed("ledgerEvents", events)
    return c


def test_a_rejected_entry_waits_for_the_approved_reversal():
    check = compute_reconciliation(PAY, _rejected(), "db")
    assert check.legs[0].result == LEG_MATCH
    assert check.legs[1].result == LEG_NOT_APPLICABLE
    assert check.legs[2].result == LEG_PENDING and check.legs[2].reason == ach.REASON_AWAITING_REVERSAL_APPROVAL
    assert check.overall == PENDING


def test_a_rejected_and_reversed_entry_closes_as_closed_rejected():
    check = compute_reconciliation(PAY, _rejected(reversed_=True), "db")
    assert check.legs[2].result == LEG_MATCH and check.overall == CLOSED_REJECTED


def test_a_rejected_entry_whose_reversal_leaves_clearing_unbalanced_is_a_discrepancy():
    c = _rejected(reversed_=True)
    c.collections["ledgerEvents"].docs[1]["debitLeg"]["amount"] = 20000
    assert compute_reconciliation(PAY, c, "db").overall == DISCREPANT


def test_the_sweep_closes_a_rejected_ach_entry_once_it_is_reversed():
    c = _rejected(reversed_=True)
    _, outcome = reconcile_payment(PAY, c, "db", now=_NOW)
    assert outcome == CLOSED_REJECTED
    assert c.collections["payments"].docs[0]["refs"]["reconciliationItemId"]


# --- WINDOW --------------------------------------------------------------------

def _window(*, expected, actual, rejected_ids=(), settled_ids=(PAY,), outcome="MATCHED",
            status="SETTLED", cents=None):
    c = FakeConnection()
    entries = [_entry(pid=p, trace=f"87654321000000{i}", status="REJECTED", code="NOROUTE", cents=(cents or {}).get(p, 30000))
               for i, p in enumerate(rejected_ids, start=5)]
    entries += [_entry(pid=p, cents=(cents or {}).get(p, 25000)) for p in settled_ids]
    c.seed("paymentExecutions", entries)
    c.seed("settlementPositions", [_position(ids=[*settled_ids, *rejected_ids], expected=expected,
                                            actual=actual, status=status, outcome=outcome)])
    c.seed("ledgerEvents", [_settlement(p, (cents or {}).get(p, 25000)) for p in settled_ids])
    return c


def _check(c):
    return ach.compute_window(c.collections["settlementPositions"].docs[0], c, "db")


def test_a_matched_window_reconciles():
    got = _check(_window(expected=25000, actual=25000))
    assert got["overallResult"] == RECONCILED and got["unexplainedCents"] == 0


def test_a_gap_equal_to_the_rejected_entries_is_explained_and_named_not_a_discrepancy():
    got = _check(_window(expected=55000, actual=25000, rejected_ids=(OTHER,)))
    assert got["overallResult"] == RECONCILED
    assert got["rejectedAmountCents"] == 30000 and got["explainedGapCents"] == 30000
    assert got["unexplainedCents"] == 0
    assert "rejected by the operator" in got["legs"][0].detail


def test_any_other_gap_is_discrepant_with_the_unexplained_amount_and_no_fee_label():
    got = _check(_window(expected=55000, actual=24000, rejected_ids=(OTHER,)))
    assert got["overallResult"] == DISCREPANT and got["unexplainedCents"] == 1000
    detail = got["legs"][0].detail
    assert "1000 cents unexplained" in detail and "fee" in detail and "Not attributed" in detail


def test_a_window_without_advice_is_pending():
    got = _check(_window(expected=25000, actual=None, status="PENDING", outcome="DELAYED"))
    assert got["overallResult"] == PENDING and got["legs"][0].reason == ach.REASON_AWAITING_ADVICE


def test_an_advice_that_the_ledger_does_not_support_is_a_discrepancy():
    c = _window(expected=25000, actual=25000)
    c.collections["ledgerEvents"].docs[0]["debitLeg"]["amount"] = 20000
    assert _check(c)["overallResult"] == DISCREPANT


def test_settlement_events_still_to_post_leave_the_window_pending():
    c = _window(expected=25000, actual=25000)
    c.collections["ledgerEvents"].docs[0]["postingStatus"] = "PENDING"
    assert _check(c)["overallResult"] == PENDING


def test_an_exception_advice_settles_nothing_and_reconciles_to_zero_postings():
    c = _window(expected=25000, actual=0, outcome="EXCEPTION", status="EXCEPTION")
    c.collections["ledgerEvents"].docs.clear()
    got = _check(c)
    assert got["legs"][1].result == LEG_MATCH
    assert got["unexplainedCents"] == 25000 and got["overallResult"] == DISCREPANT


def test_the_window_sweep_writes_one_window_item_and_refreshes_it():
    c = _window(expected=25000, actual=24000)
    first = ach.reconcile_ach_windows(c, "db", now=_NOW)
    second = ach.reconcile_ach_windows(c, "db", now=_NOW)
    assert first["discrepant"] == 1 and second["discrepant"] == 1
    (item,) = c.collections["reconciliationItems"].docs
    assert item["level"] == "WINDOW" and item["subjectKey"] == SP
    assert item["unexplainedCents"] == 1000 and item["overallResult"] == DISCREPANT


def test_a_reconciled_window_item_is_history_and_is_not_rewritten():
    c = _window(expected=25000, actual=25000)
    ach.reconcile_ach_windows(c, "db", now=_NOW)
    again = ach.reconcile_ach_windows(c, "db", now=_NOW)
    assert again["checked"] == 0 and len(c.collections["reconciliationItems"].docs) == 1


# --- ENTRY, returned (phase 5.7) ------------------------------------------------

from services.reconciliation_service import CLOSED_RETURNED  # noqa: E402


def _returned_return(pid=PAY, trace=TRACE_1, cents=25000):
    return {"paymentExecutionId": f"PE-R-{pid}", "paymentId": pid, "messageType": "nacha.return",
            "originalTraceNumber": trace, "returnReasonCode": "R03", "amountCents": cents}


def _settled_reversal(pid=PAY, cents=25000, status="POSTED"):
    return {"eventId": f"LE-R-{pid}", "idempotencyKey": f"{pid}-REV", "postingStatus": status,
            "reversalOf": "TXN-1",
            "debitLeg": {"glAccountCode": "1121", "amount": cents},
            "creditLeg": {"glAccountCode": "2111", "amount": cents}}


def _returned(*, reversal=None, returned=True, entry_status="ACKNOWLEDGED"):
    c = FakeConnection()
    c.seed("payments", [_payment(state="RETURNED")])
    c.seed("paymentExecutions", [_entry(status=entry_status)] + ([_returned_return()] if returned else []))
    c.seed("canonicalJsonStorage", [_raw((TRACE_1, 25000))])
    c.seed("settlementPositions", [_position()])
    c.seed("ledgerEvents", [_principal(), _settlement()] + ([reversal] if reversal else []))
    return c


def test_a_returned_entry_waits_for_the_approved_reversal():
    check = compute_reconciliation(PAY, _returned(), "db")
    assert [leg.result for leg in check.legs] == [LEG_MATCH, LEG_MATCH, LEG_PENDING]
    assert check.legs[2].reason == "AWAITING_REVERSAL_APPROVAL" and check.overall == PENDING


def test_a_returned_and_reversed_entry_closes_as_closed_returned_not_reconciled():
    check = compute_reconciliation(PAY, _returned(reversal=_settled_reversal()), "db")
    assert [leg.result for leg in check.legs] == [LEG_MATCH] * 3
    assert check.overall == CLOSED_RETURNED
    assert "zero" in check.legs[2].detail


def test_a_reversal_that_debited_clearing_instead_of_the_settlement_account_is_a_discrepancy():
    check = compute_reconciliation(PAY, _returned(reversal=_reversal()), "db")   # Dr 1132, not 1121
    assert check.legs[2].result == LEG_MISMATCH and check.overall == DISCREPANT
    assert "1132" in check.legs[2].detail and "1121" in check.legs[2].detail


def test_a_returned_payment_with_no_return_record_is_a_discrepancy():
    check = compute_reconciliation(PAY, _returned(returned=False, reversal=_settled_reversal()), "db")
    assert check.legs[0].result == LEG_MISMATCH and check.overall == DISCREPANT


def test_a_return_for_a_different_amount_is_a_discrepancy():
    c = _returned(reversal=_settled_reversal())
    c.get_collection("db", "paymentExecutions").docs[1]["amountCents"] = 100
    assert compute_reconciliation(PAY, c, "db").legs[0].result == LEG_MISMATCH


def test_the_sweep_closes_a_returned_ach_entry_once_it_is_reversed():
    c = _returned(reversal=_settled_reversal())
    result = reconcile_settled_payments(c, "db", now=_NOW)
    stored = c.get_collection("db", "payments").docs[0]
    assert result["closedReturned"] == 1
    assert stored["lifecycle"]["reconciliationStatus"] == "CLOSED_RETURNED"
    assert stored["status"] == "RETURNED"                       # terminal, never RECONCILED
    assert stored["refs"]["returnReconciliationItemId"]
    again = reconcile_settled_payments(c, "db", now=_NOW)
    assert again["closedReturned"] == 0                         # closed items leave the sweep


def test_the_sweep_leaves_an_unreversed_return_pending():
    c = _returned()
    result = reconcile_settled_payments(c, "db", now=_NOW)
    assert result["closedReturned"] == 0 and result["pending"] == 1


# --- outgoing DEBITS (phase 5.11 to 5.13) ----------------------------------------

def _debit_payment(state="SETTLED"):
    return {**_payment(state=state), "achDetails": {"direction": "DEBIT"}}


def _debit_events(*extra):
    principal = {"eventId": "LE-D", "idempotencyKey": PAY, "postingStatus": "POSTED",
                 "debitLeg": {"glAccountCode": "1132", "amount": 25000},
                 "creditLeg": {"glAccountCode": "2111", "amount": 25000}}
    settlement = {"eventId": "LE-DS", "idempotencyKey": f"{PAY}-SETTLEMENT", "postingStatus": "POSTED",
                  "debitLeg": {"glAccountCode": "1121", "amount": 25000},
                  "creditLeg": {"glAccountCode": "1132", "amount": 25000}}
    return [principal, settlement, *extra]


def _debit_conn(state="SETTLED", extra=(), executions=None):
    c = FakeConnection()
    c.seed("payments", [_debit_payment(state)])
    c.seed("paymentExecutions", executions or [_entry()])
    c.seed("canonicalJsonStorage", [_raw((TRACE_1, 25000))])
    c.seed("settlementPositions", [{**_position(), "direction": "DEBIT"}])
    c.seed("ledgerEvents", _debit_events(*extra))
    return c


def test_a_settled_debit_reconciles_with_clearing_netting_to_zero():
    check = compute_reconciliation(PAY, _debit_conn(), "db")
    assert [leg.result for leg in check.legs] == [LEG_MATCH] * 3 and check.overall == RECONCILED
    assert "1132" in check.legs[2].detail


def test_a_returned_debit_closes_after_the_clawback_reversal():
    reversal = {"eventId": "LE-DR", "idempotencyKey": f"{PAY}-REV", "postingStatus": "POSTED",
                "reversalOf": "TXN-1",
                "debitLeg": {"glAccountCode": "2111", "amount": 25000},
                "creditLeg": {"glAccountCode": "1121", "amount": 25000}}
    ret = _returned_return()
    pending = compute_reconciliation(PAY, _debit_conn("RETURNED", (), [_entry(), ret]), "db")
    assert pending.legs[2].reason == "AWAITING_REVERSAL_APPROVAL" and pending.overall == PENDING
    closed = compute_reconciliation(PAY, _debit_conn("RETURNED", (reversal,), [_entry(), ret]), "db")
    assert [leg.result for leg in closed.legs] == [LEG_MATCH] * 3 and closed.overall == CLOSED_RETURNED


def test_a_rejected_debit_moved_no_money_and_closes_as_closed_rejected():
    c = FakeConnection()
    c.seed("payments", [_debit_payment("REJECTED")])
    c.seed("paymentExecutions", [_entry(status="REJECTED", code="NOROUTE")])
    c.seed("settlementPositions", [{**_position(), "direction": "DEBIT"}])
    c.seed("ledgerEvents", [])
    check = compute_reconciliation(PAY, c, "db")
    assert check.legs[2].result == LEG_NOT_APPLICABLE and check.overall == CLOSED_REJECTED
