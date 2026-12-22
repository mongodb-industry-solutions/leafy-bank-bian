"""`compensation.reject_and_reverse` (wire rejects plan R4): REJECTED plus the reversing entry.

An external wire stays IN_PROGRESS after stage 5 with the debtor debited and `1131` holding.
A settlement-stage reject must restore both and record the rejection in one transaction.
"""

import pytest

from contexts.payment_order_initiation.domain import lifecycle as L
from contexts.payment_order_initiation.domain import reject_reasons as rr
from process import compensation
from tests.test_payments_service import (  # noqa: F401 - fixtures are used by name
    _initiate,
    _initiate_external,
    db,
    service,
)
from tests.test_stage_nine import _collections_from, _db_payment


def _balances(db, original):
    return tuple(
        db["accounts"].find_one({"accountId": original[side]["accountId"]})["balance"]["current"]
        for side in ("payer", "payee")
    )


def _reject(db, payment, **over):
    kwargs = dict(
        reason="Receiving bank refused the credit", reason_code="AC03",
        initiator=rr.RECEIVING_BANK, originating_stage="7 settle")
    return compensation.reject_and_reverse(
        _collections_from(db), payment, **{**kwargs, **over})


def test_reject_and_reverse_restores_balances_and_records_the_rejection(service, db):  # noqa: F811
    _initiate_external(service)
    payment = _db_payment(db)
    original = db["transactions"].find_one({"paymentId": payment["paymentId"]})
    debited, held = _balances(db, original)
    assert held == original["amount"] and debited == 10_000.0 - original["amount"]

    updated = _reject(db, payment)

    assert _balances(db, original) == (10_000.0, 0.0)
    assert updated["status"] == "REJECTED"
    assert updated["rejection"]["reasonCode"] == "AC03"
    assert updated["rejection"]["initiator"] == rr.RECEIVING_BANK
    reversals = [t for t in db["transactions"].docs if t.get("reversalOf")]
    assert len(reversals) == 1
    assert reversals[0]["reversalOf"] == original["txnId"]
    assert reversals[0]["feeAmount"] == 0.0
    stored = db["payments"].find_one({"_id": payment["_id"]})
    assert stored["rejection"]["eventId"]
    evidence = [c for c in db["paymentEvents"].docs
                if c["kind"] == "CHECK" and c["name"] == "compensation_posted"]
    assert len(evidence) == 1


def test_a_second_call_is_a_no_op(service, db):  # noqa: F811
    _initiate_external(service)
    payment = _db_payment(db)
    original = db["transactions"].find_one({"paymentId": payment["paymentId"]})
    assert _reject(db, payment) is not None
    events_before = len(db["paymentEvents"].docs)

    assert _reject(db, payment) is None

    assert _balances(db, original) == (10_000.0, 0.0)
    assert len([t for t in db["transactions"].docs if t.get("reversalOf")]) == 1
    assert len(db["paymentEvents"].docs) == events_before


def test_a_settled_payment_is_neither_rejected_nor_reversed(service, db):  # noqa: F811
    _initiate(service)  # INTERNAL settles inside stage 5
    payment = _db_payment(db)
    assert payment["status"] == "SETTLED"
    transactions_before = len(db["transactions"].docs)

    assert _reject(db, payment) is None

    assert db["payments"].find_one({"_id": payment["_id"]})["status"] == "SETTLED"
    assert "rejection" not in db["payments"].find_one({"_id": payment["_id"]})
    assert len(db["transactions"].docs) == transactions_before


def test_a_failed_reversal_leaves_the_payment_unrejected(service, db):  # noqa: F811
    _initiate_external(service)
    payment = _db_payment(db)
    db["transactions"].docs.clear()  # no boundary document: the reverse cannot happen

    with pytest.raises(ValueError, match="no transactions doc"):
        _reject(db, payment)

    stored = db["payments"].find_one({"_id": payment["_id"]})
    assert stored["status"] == "IN_PROGRESS"
    assert "rejection" not in stored
    assert [e for e in db["paymentEvents"].docs
            if e["kind"] == "EVENT" and e["state"] == "REJECTED"] == []


def test_the_operator_return_of_funds_still_moves_the_money_once(service, db):  # noqa: F811
    """`return_of_funds` now shares `reverse_posting`; a reversal made by either path blocks
    the other, so one payment is never reversed twice."""
    _initiate_external(service)
    payment = _db_payment(db)
    assert _reject(db, payment) is not None
    colls = _collections_from(db)
    exception = {"_id": "x", "exceptionId": "EXC-1", "status": "OPEN"}
    db["exceptions"].insert_one(exception)

    with pytest.raises(compensation.ReversalExists):
        compensation.return_of_funds(colls, payment, exception)
