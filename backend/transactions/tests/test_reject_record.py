"""The structured reject record (wire rejects plan R2).

A REJECTED transition writes `rejection{}` on the REJECTED event and the `payments.rejection`
pointer in the same transaction. A REJECTED aimed at a settled payment writes neither.
"""

import pytest

from contexts.payment_order_initiation.domain import lifecycle as L
from contexts.payment_order_initiation.domain import reject_reasons as rr
from contexts.payment_rail.ports.rail import NullRailGateway
from tests.test_payments_service import (  # noqa: F401 - fixtures are used by name
    _initiate,
    _initiate_external,
    db,
    service,
)
from tests.test_stage_ten import _message, _payment_doc


def _reject_events(db, payment):
    return [e for e in db["paymentEvents"].docs
            if e["paymentId"] == payment["paymentId"] and e["kind"] == "EVENT"
            and e["state"] == "REJECTED"]


def test_build_rejection_omits_what_the_caller_did_not_know():
    assert L.build_rejection(reason="Amount over limit") == {"reasonText": "Amount over limit"}


def test_build_rejection_prefers_the_catalog_text_for_a_known_code():
    record = L.build_rejection(
        reason="free text", reason_code="AC03", initiator=rr.RECEIVING_BANK,
        originating_stage="7 settle", message_ref="MSG-1")
    assert record == {
        "reasonCode": "AC03",
        "reasonText": "Invalid beneficiary account number",
        "initiator": rr.RECEIVING_BANK,
        "originatingStage": "7 settle",
        "messageId": "MSG-1",
    }


def test_reject_writes_the_event_record_and_the_pointer_together(service, db):  # noqa: F811
    payment = _initiate_external(service)

    updated = L.reject(
        db["payments"], payment["_id"], reason="Network refused",
        reason_code="RC01", initiator=rr.NETWORK_OR_INTERMEDIARY, originating_stage="5 execute",
    )

    [event] = _reject_events(db, updated)
    assert event["rejection"] == {
        "type": "REJECT",
        "reasonCode": "RC01",
        "reasonText": "Incorrect bank identifier",
        "initiator": rr.NETWORK_OR_INTERMEDIARY,
        "originatingStage": "5 execute",
    }
    pointer = db["payments"].find_one({"_id": payment["_id"]})["rejection"]
    assert pointer["reasonCode"] == "RC01"
    assert pointer["originatingStage"] == "5 execute"
    assert pointer["rejectedAt"] == updated["lifecycle"]["stateEnteredAt"]
    assert pointer["eventId"] == f"{payment['paymentId']}:EVENT:{event['seq']}"
    assert updated["rejection"] == pointer


def test_reject_without_a_code_still_records_text_and_time(service, db):  # noqa: F811
    payment = _initiate_external(service)

    updated = L.reject(db["payments"], payment["_id"], reason="Operator declined")

    assert updated["rejection"]["reasonText"] == "Operator declined"
    assert "reasonCode" not in updated["rejection"]
    assert updated["rejection"]["rejectedAt"]


def test_a_reject_aimed_at_a_settled_payment_writes_no_record(service, db):  # noqa: F811
    payment = _initiate(service)  # INTERNAL settles inside stage 5
    assert payment["status"] == "SETTLED"

    assert L.reject(db["payments"], payment["_id"], reason="too late", reason_code="RR04") is None

    stored = db["payments"].find_one({"paymentId": payment["paymentId"]})
    assert "rejection" not in stored
    assert _reject_events(db, stored) == []


def test_a_rejection_record_is_refused_on_any_other_transition(service, db):  # noqa: F811
    payment = _initiate_external(service)
    with pytest.raises(L.IllegalTransition):
        L.advance(
            db["payments"], payment["_id"], L.SETTLED, actor="test", reason="x",
            rejection={"reasonText": "x"},
        )


def test_a_rail_nack_records_ff01_from_the_network(service, db):  # noqa: F811
    service.rail_gateway = NullRailGateway()
    with pytest.raises(ValueError, match="Rail rejected"):
        _initiate_external(service)

    [stored] = db["payments"].docs
    assert stored["status"] == "REJECTED"
    assert stored["rejection"]["reasonCode"] == "FF01"
    assert stored["rejection"]["initiator"] == rr.NETWORK_OR_INTERMEDIARY
    assert stored["rejection"]["originatingStage"].startswith("5")


def test_a_saga_validation_failure_records_bank_validation_with_its_stage(service, db):  # noqa: F811
    with pytest.raises(ValueError):
        _initiate(service, instructed_amount=10_000.01)

    [stored] = db["payments"].docs
    assert stored["status"] == "REJECTED"
    assert stored["rejection"]["initiator"] == rr.BANK_VALIDATION
    assert "reasonCode" not in stored["rejection"]
    assert stored["rejection"]["originatingStage"]


def test_an_inbound_sanctions_reject_records_rr04_and_the_pacs002_id(service, db):  # noqa: F811
    service.receive_inbound(_message(debtor_name="Vostok Heavy Industries"))

    payment = _payment_doc(db)
    rejection = payment["rejection"]
    assert payment["status"] == "REJECTED"
    assert rejection["reasonCode"] == "RR04"
    assert rejection["reasonText"] == "Compliance hold"
    assert rejection["initiator"] == rr.OWN_COMPLIANCE
    assert rejection["originatingStage"] == "4 accept"
    assert rejection["messageId"] == payment["refs"]["statusResponseMessageId"]
    [event] = _reject_events(db, payment)
    assert event["rejection"]["reasonCode"] == "RR04"
    assert rejection["eventId"].endswith(f":EVENT:{event['seq']}")
