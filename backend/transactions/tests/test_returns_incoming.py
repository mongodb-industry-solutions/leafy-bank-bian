"""Incoming wires that cannot be applied: held in suspense, then returned or repaired (plan D5)."""

import pytest

from contexts.financial_gateway.application import suspense
from contexts.payment_settlement import returns
from tests.test_payments_service import (  # noqa: F401 - fixtures are used by name
    CREDITOR,
    _CLEARING_WIRE,
    db,
    service,
)
from tests.test_stage_ten import _held, _payment_doc

_NOSTRO = {**_CLEARING_WIRE, "accountId": suspense.NOSTRO_ACCOUNT_ID, "accountNumber": "1111-WIRE-NOSTRO",
           "gl": {"accountCode": "1111"}, "balance": {**_CLEARING_WIRE["balance"]}}
_SUSPENSE = {**_CLEARING_WIRE, "accountId": suspense.SUSPENSE_ACCOUNT_ID,
             "accountNumber": "2411-WIRE-SUSPENSE", "type": "GL_ACCOUNT",
             "gl": {"accountCode": "2411"}, "balance": {**_CLEARING_WIRE["balance"]}}


@pytest.fixture
def seeded(db):  # noqa: F811
    db["accounts"].insert_one(dict(_NOSTRO))
    db["accounts"].insert_one(dict(_SUSPENSE))
    return db


def _balance(db, account_id):
    return db["accounts"].find_one({"accountId": account_id})["balance"]["current"]


def _susp_txns(db):
    return [t for t in db["transactions"].docs if t.get("suspense")]


def test_an_unapplied_payment_is_held_in_suspense_when_the_uta_opens(service, seeded):  # noqa: F811
    payment, exception = _held(service, seeded)

    held = payment["suspense"]
    assert held["status"] == "HELD" and held["holdRef"] == f"{payment['paymentId']}-SUSP"
    assert _balance(seeded, suspense.SUSPENSE_ACCOUNT_ID) == held["amount"]
    txns = _susp_txns(seeded)
    assert len(txns) == 1 and txns[0]["suspense"] == "HOLD"
    assert txns[0]["paymentId"] == held["holdRef"]
    assert txns[0]["payer"]["accountId"] == suspense.NOSTRO_ACCOUNT_ID    # Dr 1111
    assert txns[0]["payee"]["accountId"] == suspense.SUSPENSE_ACCOUNT_ID  # Cr 2411
    assert [t for t in seeded["transactions"].docs if t["paymentId"] == payment["paymentId"]] == []


def test_an_unseeded_deployment_keeps_todays_behaviour(service, db):  # noqa: F811
    payment, _ = _held(service, db)

    assert "suspense" not in payment
    assert _susp_txns(db) == []
    assert any(e["kind"] == "CHECK" and e["name"] == "suspense_hold_skipped"
               for e in db["paymentEvents"].docs)


def test_returning_a_held_payment_pays_the_funds_out_of_suspense(service, seeded):  # noqa: F811
    payment, exception = _held(service, seeded)
    amount = payment["suspense"]["amount"]

    ret = service.return_payment(payment["paymentId"], reason_code="AC04")

    original = _payment_doc(seeded, payment["paymentId"])
    assert original["status"] == "RETURNED"
    assert original["return"]["paymentId"] == ret["paymentId"]
    assert original["return"]["initiator"] == "OWN_BANK"
    assert original["suspense"]["status"] == "RELEASED"
    assert ret["direction"] == "OUTBOUND" and ret["lifecycle"]["currentState"] == "SETTLED"
    assert ret["returnOf"]["suspenseRelease"] is True
    assert ret["amount"] == amount
    assert _balance(seeded, suspense.SUSPENSE_ACCOUNT_ID) == 0
    release = [t for t in _susp_txns(seeded) if t["suspense"] == "RELEASE"]
    assert len(release) == 1 and release[0]["paymentId"] == ret["paymentId"]
    assert release[0]["payer"]["accountId"] == suspense.SUSPENSE_ACCOUNT_ID   # Dr 2411
    assert release[0]["payee"]["accountId"] == suspense.NOSTRO_ACCOUNT_ID     # Cr 1111
    position = [p for p in seeded["settlementPositions"].docs if p["paymentId"] == ret["paymentId"]]
    assert len(position) == 1 and position[0]["leg"] == "RETURN"
    assert position[0]["clearingAccountCode"] is None
    sent = [e for e in seeded["paymentExecutions"].docs if e["paymentId"] == ret["paymentId"]]
    assert sent[0]["messageType"] == "pacs.004" and sent[0]["direction"] == "SENT"


def test_a_held_payment_is_returned_once(service, seeded):  # noqa: F811
    payment, _ = _held(service, seeded)
    service.return_payment(payment["paymentId"], reason_code="AC04")
    with pytest.raises(returns.ReturnRefused, match="already been returned"):
        service.return_payment(payment["paymentId"], reason_code="AC04")
    assert len([t for t in _susp_txns(seeded) if t["suspense"] == "RELEASE"]) == 1


def test_the_uta_return_action_uses_the_return_payment_when_funds_are_held(service, seeded):  # noqa: F811
    payment, exception = _held(service, seeded)

    updated = service.resolve_uta(exception["exceptionId"], action="RETURN", return_reason_code="AC03")

    assert updated["status"] == "RESOLVED"
    returned = _payment_doc(seeded, payment["paymentId"])
    assert returned["status"] == "RETURNED" and returned["return"]["reasonCode"] == "AC03"


def test_a_payment_with_no_hold_takes_the_legacy_close(service, db):  # noqa: F811
    payment, exception = _held(service, db)
    service.resolve_uta(exception["exceptionId"], action="RETURN", return_reason_code="AC01")
    assert _payment_doc(db)["lifecycle"]["currentState"] == "REJECTED"


def test_a_repair_releases_the_suspense_before_booking_the_credit(service, seeded):  # noqa: F811
    payment, exception = _held(service, seeded)

    service.resolve_uta(exception["exceptionId"], action="REPAIR", matched_account_id=CREDITOR)

    repaired = _payment_doc(seeded)
    assert repaired["suspense"]["status"] == "RELEASED"
    assert _balance(seeded, suspense.SUSPENSE_ACCOUNT_ID) == 0
    kinds = sorted(t["suspense"] for t in _susp_txns(seeded))
    assert kinds == ["HOLD", "RELEASE"]
    release = [t for t in _susp_txns(seeded) if t["suspense"] == "RELEASE"][0]
    assert release["paymentId"] == f"{payment['paymentId']}-SUSP-REL"
    assert repaired["lifecycle"]["currentState"] == "SETTLED"


def test_an_applied_or_unheld_payment_cannot_be_returned_from_suspense(service, seeded):  # noqa: F811
    payment, exception = _held(service, seeded)
    service.resolve_uta(exception["exceptionId"], action="REPAIR", matched_account_id=CREDITOR)
    with pytest.raises(returns.ReturnRefused):
        service.return_payment(payment["paymentId"], reason_code="AC04")


def test_a_hold_retried_after_a_crash_does_not_move_the_funds_twice(service, seeded):  # noqa: F811
    from types import SimpleNamespace

    payment, _ = _held(service, seeded)
    stale = SimpleNamespace(
        collections=service._collections(), payment_doc={"stale": True}, payment_oid=payment["_id"],
        payment_id=payment["paymentId"], instructed_amount=payment["suspense"]["amount"],
        instructed_currency=payment["suspense"]["currency"])

    assert suspense.hold(stale)["holdRef"] == payment["suspense"]["holdRef"]

    assert len(_susp_txns(seeded)) == 1
    assert _balance(seeded, suspense.SUSPENSE_ACCOUNT_ID) == payment["suspense"]["amount"]
