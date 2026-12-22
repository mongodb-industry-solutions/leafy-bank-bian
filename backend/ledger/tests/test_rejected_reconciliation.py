"""Reconciliation of REJECTED payments (wire rejects plan R7, decision D4).

A rejected payment settled nothing: legs 1 and 2 expect a refusal and no position, leg 3 the
principal and its `-REV` reversal netting `1131` to zero. All legs agreeing closes the item as
CLOSED_REJECTED; the payment is never advanced to RECONCILED.
"""

from services.reconciliation_service import (
    CLOSED_REJECTED,
    DISCREPANT,
    LEG_MATCH,
    LEG_MISMATCH,
    LEG_NOT_APPLICABLE,
    LEG_PENDING,
    PENDING,
    compute_reconciliation,
    is_eligible,
    reconcile_payment,
    reconcile_settled_payments,
)
from tests._fakedb import FakeConnection
from tests.test_stage_eight import (
    _PAY,
    _execution,
    _payment_with_recon,
    _position,
    _principal_event,
    _reversal_event,
)


def _rejected_wire(**over):
    return _payment_with_recon(rail="WIRE", state="REJECTED", **over)


def _posted_then_reversed(c):
    c.seed("transactions", [{"paymentId": _PAY, "txnId": "TXN-0001"}])
    c.seed("ledgerEvents", [_principal_event(credit_code="1131"), _reversal_event()])


def test_a_wire_rejected_before_the_rail_closes_with_nothing_to_check():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire()])

    check = compute_reconciliation(_PAY, c, "db")

    assert [lg.result for lg in check.legs] == [LEG_NOT_APPLICABLE] * 3
    assert check.overall == CLOSED_REJECTED


def test_a_rail_refusal_matches_the_rejected_payment():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire()])
    c.seed("paymentExecutions", [_execution(ack_code="RJCT")])

    check = compute_reconciliation(_PAY, c, "db")

    assert check.legs[0].result == LEG_MATCH
    assert "RJCT" in check.legs[0].detail
    assert check.overall == CLOSED_REJECTED


def test_a_pacs002_record_does_not_hide_the_attempt_it_answers():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire()])
    report = {**_execution(ack_code="RJCT"), "messageType": "pacs.002", "direction": "RECEIVED"}
    c.seed("paymentExecutions", [{**_execution(ack_code="ACCC"), "messageType": "pacs.008"}, report])

    check = compute_reconciliation(_PAY, c, "db")

    assert "Rail accepted (ACCC)" in check.legs[0].detail


def test_a_settlement_stage_reject_closes_when_the_reversal_nets_clearing_to_zero():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire()])
    c.seed("paymentExecutions", [_execution()])
    _posted_then_reversed(c)

    check = compute_reconciliation(_PAY, c, "db")

    assert [lg.result for lg in check.legs] == [LEG_MATCH, LEG_NOT_APPLICABLE, LEG_MATCH]
    assert check.overall == CLOSED_REJECTED


def test_a_posting_without_its_reversal_waits_for_the_ledger():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire()])
    c.seed("transactions", [{"paymentId": _PAY}])
    c.seed("ledgerEvents", [_principal_event(credit_code="1131")])

    check = compute_reconciliation(_PAY, c, "db")

    assert check.legs[2].result == LEG_PENDING
    assert check.overall == PENDING


def test_a_reversal_that_does_not_net_to_zero_is_a_mismatch():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire()])
    c.seed("transactions", [{"paymentId": _PAY}])
    c.seed("ledgerEvents", [_principal_event(credit_code="1131"),
                            _reversal_event(amount_minors=1_000_000)])

    check = compute_reconciliation(_PAY, c, "db")

    assert check.legs[2].result == LEG_MISMATCH
    assert check.overall == DISCREPANT


def test_a_settlement_position_on_a_rejected_payment_is_a_mismatch():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire()])
    c.seed("settlementPositions", [_position()])

    check = compute_reconciliation(_PAY, c, "db")

    assert check.legs[1].result == LEG_MISMATCH
    assert check.overall == DISCREPANT


def test_an_inbound_reject_matches_its_transmitted_rjct():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire(direction="INBOUND")])
    c.seed("canonicalJsonStorage", [{"paymentId": _PAY, "purpose": "STATUS_RESPONSE",
                                      "statusCode": "RJCT"}])

    check = compute_reconciliation(_PAY, c, "db")

    assert check.legs[0].result == LEG_MATCH
    assert check.overall == CLOSED_REJECTED


def test_an_inbound_accp_on_a_rejected_payment_is_a_mismatch():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire(direction="INBOUND")])
    c.seed("canonicalJsonStorage", [{"paymentId": _PAY, "purpose": "STATUS_RESPONSE",
                                      "statusCode": "ACCP"}])

    assert compute_reconciliation(_PAY, c, "db").overall == DISCREPANT


def test_the_sweep_closes_the_item_once_and_never_reconciles_the_payment():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire()])
    c.seed("paymentExecutions", [_execution(ack_code="RJCT")])

    first = reconcile_settled_payments(c, "db")
    second = reconcile_settled_payments(c, "db")

    assert first["closedRejected"] == 1 and first["reconciled"] == 0
    assert second["eligible"] == 0, "the closed item takes the payment out of the sweep"
    [payment] = c.get_collection("db", "payments").docs
    assert payment["status"] == "REJECTED"
    assert payment["lifecycle"]["currentState"] == "REJECTED"
    assert payment["refs"]["reconciliationItemId"]
    [item] = c.get_collection("db", "reconciliationItems").docs
    assert item["overallResult"] == "CLOSED_REJECTED"
    assert c.get_collection("db", "paymentEvents").docs == []


def test_a_pending_rejected_payment_is_retried_next_cycle():
    c = FakeConnection()
    c.seed("payments", [_rejected_wire()])
    c.seed("transactions", [{"paymentId": _PAY}])
    c.seed("ledgerEvents", [_principal_event(credit_code="1131")])

    assert reconcile_settled_payments(c, "db")["pending"] == 1
    assert reconcile_settled_payments(c, "db")["eligible"] == 1


def test_a_single_rejected_payment_can_be_rechecked_on_demand():
    c = FakeConnection()
    payment = _rejected_wire()
    c.seed("payments", [payment])

    assert is_eligible(payment)
    check, outcome = reconcile_payment(_PAY, c, "db")

    assert outcome == CLOSED_REJECTED and check.overall == CLOSED_REJECTED
