"""Reconciliation of RETURNED payments (wire returns plan D8).

The original's PRIMARY position and the return's RETURN position match and net to zero; the four
ledger events post and clearing nets to zero. All legs agreeing closes the ORIGINAL's item as
CLOSED_RETURNED and moves the RETURN payment to RECONCILED; the original stays RETURNED.
"""

from services.reconciliation_service import (
    CLOSED_RETURNED,
    DISCREPANT,
    LEG_MATCH,
    LEG_MISMATCH,
    LEG_PENDING,
    PENDING,
    compute_reconciliation,
    is_eligible,
    reconcile_payment,
    reconcile_settled_payments,
)
from tests._fakedb import FakeConnection
from tests.test_stage_eight import (
    _MIN,
    _PAY,
    _execution,
    _payment_with_recon,
    _position,
    _principal_event,
    _settlement_event,
)

_RET = "PAY-200045"


def _original(**over):
    return _payment_with_recon(
        rail="WIRE", state="RETURNED", refs={"returnPaymentId": _RET, "journalEntryId": None}, **over)


def _return_payment(state="SETTLED"):
    p = _payment_with_recon(rail="WIRE", state=state, returnOf={"paymentId": _PAY})
    p["paymentId"] = _RET
    p["direction"] = "INBOUND"
    return p


def _pacs004(amount=25000.0):
    return {**_execution(amount=amount), "paymentId": _RET, "messageType": "pacs.004",
            "direction": "RECEIVED", "reasonCode": "AC04"}


def _return_position(gross=25000.0, status="SETTLED"):
    return {**_position(gross=gross, status=status), "settlementPositionId": "SP-RET",
            "paymentId": _RET, "leg": "RETURN", "originalPaymentId": _PAY}


def _events(**over):
    ret_principal = {**_principal_event(), "eventId": "LE-R1", "idempotencyKey": _RET,
                     "debitLeg": {"glAccountCode": "1131", "amount": _MIN, "currency": "USD"},
                     "creditLeg": {"glAccountCode": "2111", "amount": _MIN, "currency": "USD"}}
    ret_settle = {"eventId": "LE-R2", "idempotencyKey": f"{_RET}-SETTLEMENT", "postingStatus": "POSTED",
                  "debitLeg": {"glAccountCode": "1111", "amount": _MIN, "currency": "USD"},
                  "creditLeg": {"glAccountCode": "1131", "amount": _MIN, "currency": "USD"}}
    events = [_principal_event(credit_code="1131"), _settlement_event(), ret_principal, ret_settle]
    return [e for e in events if e["idempotencyKey"] not in over.get("drop", ())]


def _wire(drop=(), position_status="SETTLED", with_pacs=True, with_reverse=True, **ledger):
    c = FakeConnection()
    c.seed("payments", [_original(), _return_payment()])
    c.seed("paymentExecutions", [_pacs004()] if with_pacs else [])
    c.seed("settlementPositions", [_position()] + ([_return_position(status=position_status)]
                                                   if with_reverse else []))
    c.seed("ledgerEvents", _events(drop=drop))
    return c


def test_a_returned_wire_closes_when_both_legs_agree_and_clearing_nets_to_zero():
    c = _wire()

    check = compute_reconciliation(_PAY, c, "db")

    assert [lg.result for lg in check.legs] == [LEG_MATCH] * 3
    assert check.overall == CLOSED_RETURNED


def test_a_missing_return_event_waits_for_the_ledger():
    c = _wire(drop=(f"{_RET}-SETTLEMENT",))

    check = compute_reconciliation(_PAY, c, "db")

    assert check.legs[2].result == LEG_PENDING
    assert check.overall == PENDING


def test_a_reverse_position_for_a_different_amount_is_a_mismatch():
    c = _wire()
    c.get_collection("db", "settlementPositions").docs[1]["actualAmount"] = 100.0

    check = compute_reconciliation(_PAY, c, "db")

    assert check.legs[1].result == LEG_MISMATCH
    assert check.overall == DISCREPANT


def test_a_return_without_its_reverse_position_is_pending():
    c = _wire(with_reverse=False)

    assert compute_reconciliation(_PAY, c, "db").legs[1].result == LEG_PENDING


def test_a_pacs004_for_another_amount_is_a_mismatch():
    c = _wire()
    c.get_collection("db", "paymentExecutions").docs[0]["amount"] = 1.0

    assert compute_reconciliation(_PAY, c, "db").legs[0].result == LEG_MISMATCH


def test_the_sweep_closes_the_original_and_reconciles_the_return_payment():
    c = _wire()

    result = reconcile_settled_payments(c, "db")

    assert result["closedReturned"] == 1 and result["reconciled"] == 0 and result["eligible"] == 1
    payments = {p["paymentId"]: p for p in c.get_collection("db", "payments").docs}
    assert payments[_PAY]["lifecycle"]["currentState"] == "RETURNED"
    assert payments[_PAY]["lifecycle"]["reconciliationStatus"] == CLOSED_RETURNED
    assert payments[_RET]["lifecycle"]["currentState"] == "RECONCILED"
    items = c.get_collection("db", "reconciliationItems").docs
    assert len(items) == 1 and items[0]["overallResult"] == CLOSED_RETURNED
    assert items[0]["paymentId"] == _PAY
    # closed: the next sweep leaves both alone
    assert reconcile_settled_payments(c, "db")["eligible"] == 0


def test_a_return_payment_is_never_swept_or_reconciled_on_its_own():
    c = FakeConnection()
    c.seed("payments", [_return_payment()])
    assert is_eligible(c.get_collection("db", "payments").docs[0]) is False
    assert reconcile_settled_payments(c, "db")["eligible"] == 0


def test_reconciling_the_return_id_checks_its_original():
    c = _wire()

    check, outcome = reconcile_payment(_RET, c, "db")

    assert outcome == CLOSED_RETURNED and check.payment_id == _PAY


def test_a_returned_payment_without_a_return_is_not_swept():
    c = FakeConnection()
    c.seed("payments", [_payment_with_recon(rail="WIRE", state="RETURNED")])
    assert reconcile_settled_payments(c, "db")["eligible"] == 0


# --- incoming: funds held in suspense, then returned ---------------------------

def _incoming_wire(drop=()):
    c = FakeConnection()
    original = _payment_with_recon(
        rail="WIRE", state="RETURNED", refs={"returnPaymentId": _RET},
        suspense={"status": "RELEASED", "amount": 25000.0, "currency": "USD"})
    ret = _return_payment()
    ret["returnOf"] = {"paymentId": _PAY, "suspenseRelease": True}
    ret["direction"] = "OUTBOUND"
    hold = {"eventId": "LE-H", "idempotencyKey": f"{_PAY}-SUSP", "postingStatus": "POSTED",
            "debitLeg": {"glAccountCode": "1111", "amount": _MIN, "currency": "USD"},
            "creditLeg": {"glAccountCode": "2411", "amount": _MIN, "currency": "USD"}}
    release = {"eventId": "LE-R", "idempotencyKey": _RET, "postingStatus": "POSTED",
               "debitLeg": {"glAccountCode": "2411", "amount": _MIN, "currency": "USD"},
               "creditLeg": {"glAccountCode": "1111", "amount": _MIN, "currency": "USD"}}
    c.seed("payments", [original, ret])
    c.seed("paymentExecutions", [{**_pacs004(), "direction": "SENT"}])
    c.seed("settlementPositions", [_return_position()])
    c.seed("ledgerEvents", [e for e in (hold, release) if e["idempotencyKey"] not in drop])
    return c


def test_an_incoming_return_closes_when_the_suspense_nets_to_zero():
    check = compute_reconciliation(_PAY, _incoming_wire(), "db")

    assert [lg.result for lg in check.legs] == [LEG_MATCH] * 3
    assert check.overall == CLOSED_RETURNED


def test_an_incoming_return_waits_for_the_release_event():
    check = compute_reconciliation(_PAY, _incoming_wire(drop=(_RET,)), "db")

    assert check.legs[2].result == LEG_PENDING and check.overall == PENDING


def test_an_incoming_return_for_another_amount_than_held_is_a_mismatch():
    c = _incoming_wire()
    c.get_collection("db", "settlementPositions").docs[0]["actualAmount"] = 1.0

    assert compute_reconciliation(_PAY, c, "db").legs[1].result == LEG_MISMATCH
