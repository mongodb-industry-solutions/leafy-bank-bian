"""`simulatedRejection` (wire rejects plan R5): refuse an outgoing wire at the rail or at settlement.

RAIL refuses the pacs.008 at stage 5, before any money moves. SETTLEMENT rejects at stage 7,
after posting and before the settlement position is written, and reverses the principal.
"""

import pytest
from pydantic import ValidationError

from api_models import PaymentOrderInitiateRequest, SimulatedRejectionBody
from contexts.payment_order_initiation.domain import reject_reasons as rr
from contexts.payment_rail.domain import gpi
from tests.test_gpi_tracking import _gpi, _initiate_to_gb, _tracking
from tests.test_payments_service import (  # noqa: F401 - fixtures are used by name
    _initiate_external,
    db,
    service,
)


def _lever(point, code):
    return {"point": point, "reasonCode": code}


def _only_payment(db):
    [payment] = db["payments"].docs
    return payment


def _balances(db):
    return {a["accountId"]: a["balance"]["current"] for a in db["accounts"].docs}


# --- the request contract ---------------------------------------------------------

def test_the_lever_accepts_a_code_its_point_can_raise():
    assert SimulatedRejectionBody(point="SETTLEMENT", reasonCode="RC01").reasonCode == "RC01"
    assert SimulatedRejectionBody(point="RAIL", reasonCode="RC01").point == "RAIL"
    assert SimulatedRejectionBody(point="COMPLIANCE", reasonCode="RR04").point == "COMPLIANCE"


def test_the_legacy_settlement_rr04_lever_is_the_compliance_hold():
    assert SimulatedRejectionBody(point="SETTLEMENT", reasonCode="RR04").point == "COMPLIANCE"


@pytest.mark.parametrize("point,code", [("RAIL", "AC03"), ("SETTLEMENT", "FF01"),
                                        ("SETTLEMENT", "XX99"), ("SETTLEMENT", "AC03"),
                                        ("SETTLEMENT", "RR03"), ("COMPLIANCE", "RC01")])
def test_the_lever_refuses_a_code_its_point_cannot_raise(point, code):
    with pytest.raises(ValidationError):
        SimulatedRejectionBody(point=point, reasonCode=code)


def test_the_lever_is_for_the_wire_rail_only():
    with pytest.raises(ValueError, match="WIRE rail only"):
        PaymentOrderInitiateRequest(
            customerId="CUST-1", type="CREDIT_TRANSFER", rail="INTERNAL",
            debtor={"accountId": "ACC-debtor"}, creditor={"accountId": "ACC-creditor"},
            instructedAmount=100.0, instructedCurrency="USD",
            simulatedRejection={"point": "RAIL", "reasonCode": "FF01"},
        )


def test_the_catalog_validates_the_lever_against_the_wire_type():
    with pytest.raises(rr.RejectReasonError, match="cannot be raised at SETTLEMENT"):
        rr.validate_lever("SETTLEMENT", "AC03", "INTERNATIONAL")
    assert rr.validate_lever("COMPLIANCE", "RR04", "DOMESTIC").initiator == rr.OWN_COMPLIANCE
    assert rr.validate_lever("SETTLEMENT", "RR04", "DOMESTIC").initiator == rr.OWN_COMPLIANCE


# --- capture ----------------------------------------------------------------------

def test_a_lever_the_wire_type_forbids_stores_nothing(service, db):  # noqa: F811
    with pytest.raises(ValueError, match="simulatedRejection"):
        _initiate_external(service, simulated_rejection=_lever("SETTLEMENT", "AC03"))

    assert db["payments"].docs == []


def test_the_lever_is_persisted_for_a_resume(service, db):  # noqa: F811
    _initiate_external(service, simulated_rejection=_lever("SETTLEMENT", "RC01"))

    assert _only_payment(db)["simulatedRejection"] == _lever("SETTLEMENT", "RC01")


# --- COMPLIANCE (RR04): stopped before release ----------------------------------

@pytest.mark.parametrize("point", ["COMPLIANCE", "SETTLEMENT"])
@pytest.mark.parametrize("initiate", [_initiate_external, _initiate_to_gb])
def test_a_compliance_hold_stops_the_wire_before_release(service, db, point, initiate):  # noqa: F811
    before = _balances(db)
    with pytest.raises(rr.PaymentRejected, match="Compliance hold") as refused:
        initiate(service, simulated_rejection=_lever(point, "RR04"))

    payment = _only_payment(db)
    assert refused.value.payment_id == payment["paymentId"]
    assert payment["status"] == "REJECTED"
    assert payment["rejection"]["reasonCode"] == "RR04"
    assert payment["rejection"]["initiator"] == rr.OWN_COMPLIANCE
    assert payment["rejection"]["originatingStage"] == "5 execute"
    assert _balances(db) == before
    assert db["transactions"].docs == [], "nothing posted, so nothing reversed"
    assert db["paymentExecutions"].docs == [], "no pacs.008 sent, no pacs.002 received"
    assert db["settlementPositions"].docs == []
    assert all(e["gpiStatus"] != gpi.RJCT for e in _gpi(db)), "no interbank hop reports it"
    debtor = next(a for a in db["accounts"].docs if a["accountId"] == payment["debtor"]["accountId"])
    assert payment["refs"]["fundsReservationId"] and payment["refs"]["fundsReleasedAt"]
    assert debtor["balance"].get("hold", 0) == 0, "the funds hold is released"


# --- RAIL -------------------------------------------------------------------------

def test_the_rail_refuses_with_the_chosen_code_and_no_money_moves(service, db):  # noqa: F811
    before = _balances(db)
    with pytest.raises(ValueError, match="Rail rejected") as refused:
        _initiate_external(service, simulated_rejection=_lever("RAIL", "RC01"))

    payment = _only_payment(db)
    assert refused.value.payment_id == payment["paymentId"]
    assert payment["status"] == "REJECTED"
    assert payment["rejection"]["reasonCode"] == "RC01"
    assert payment["rejection"]["initiator"] == rr.NETWORK_OR_INTERMEDIARY
    assert _balances(db) == before
    assert db["transactions"].docs == []
    attempt, report = db["paymentExecutions"].docs
    assert report["messageType"] == "pacs.002" and report["reasonCode"] == "RC01"
    assert attempt["railStatus"]["code"] == "RJCT"


def test_a_cross_border_rail_refusal_is_reported_by_the_first_agent(service, db):  # noqa: F811
    with pytest.raises(ValueError):
        _initiate_to_gb(service, simulated_rejection=_lever("RAIL", "RC01"))

    last = _gpi(db)[-1]
    assert (last["gpiStatus"], last["reasonCode"], last["hop"]["seq"]) == (gpi.RJCT, "RC01", 2)


# --- SETTLEMENT -------------------------------------------------------------------

@pytest.mark.parametrize("code,initiator,hop_role", [
    ("RC01", rr.NETWORK_OR_INTERMEDIARY, "SENDER_CORRESPONDENT"),
])
def test_a_settlement_rejection_reverses_the_posting_and_writes_no_position(  # noqa: F811
        service, db, code, initiator, hop_role):
    _initiate_to_gb(service, simulated_rejection=_lever("SETTLEMENT", code))

    payment = _only_payment(db)
    assert payment["status"] == "REJECTED"
    assert payment["rejection"]["reasonCode"] == code
    assert payment["rejection"]["initiator"] == initiator
    assert payment["rejection"]["originatingStage"] == "7 settle"
    assert db["settlementPositions"].docs == []
    reversals = [t for t in db["transactions"].docs if t.get("reversalOf")]
    assert len(reversals) == 1
    assert _balances(db)["ACC-CLEARING-WIRE"] == 0.0
    last = _gpi(db)[-1]
    assert (last["gpiStatus"], last["reasonCode"], last["hop"]["role"]) == (gpi.RJCT, code, hop_role)
    assert _tracking(db)["trackingStatus"] == gpi.REJECTED


def test_a_correspondent_refusal_stores_the_received_pacs002(service, db):  # noqa: F811
    _initiate_to_gb(service, simulated_rejection=_lever("SETTLEMENT", "RC01"))

    attempt = next(e for e in db["paymentExecutions"].docs if e.get("messageType") != "pacs.002")
    [report] = [e for e in db["paymentExecutions"].docs if e.get("messageType") == "pacs.002"]
    assert (report["direction"], report["reasonCode"], report["status"]) == (
        "RECEIVED", "RC01", "REJECTED")
    assert report["originalPaymentExecutionId"] == attempt["paymentExecutionId"]
    agent = report["message"]["Document"]["FIToFIPmtStsRpt"]["GrpHdr"]["InstgAgt"]["FinInstnId"]
    assert agent["BICFI"] == "CHASUS33"


def test_a_domestic_exception_outcome_is_neither_rejected_nor_returned_before_settlement(service, db):  # noqa: F811
    _initiate_external(service, settlement_outcome="EXCEPTION")

    payment = _only_payment(db)
    assert payment["status"] == "IN_PROGRESS"
    assert "rejection" not in payment
    assert payment["simulatedReturn"] == {"reasonCode": "AC04"}
    assert len(db["settlementPositions"].docs) == 1


def test_a_cross_border_exception_outcome_settles_and_is_returned(service, db):  # noqa: F811
    _initiate_to_gb(service, settlement_outcome="EXCEPTION")

    payment = _only_payment(db)
    assert "rejection" not in payment
    assert payment["simulatedReturn"] == {"reasonCode": "AC04"}
    assert len(db["settlementPositions"].docs) == 1
