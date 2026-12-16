"""pacs.002 status reports as `paymentExecutions` records (wire rejects plan R3, decision D2).

Covers the received-RJCT builder, the record shape, who writes it (rail NACK, inbound reject),
and the three guards that keep a report from being read as a pacs.008 attempt.
"""

from types import SimpleNamespace

import pytest

from contexts.financial_gateway.domain import pacs002
from contexts.payment_rail import execute
from contexts.payment_rail.domain import execution_documents as ed, pacs008
from contexts.payment_rail.ports.rail import NullRailGateway
from services import workflow_read_service as svc
from tests.test_payments_service import (  # noqa: F401 - fixtures are used by name
    _initiate_external,
    db,
    service,
)
from tests.test_stage_ten import NOW, _message, _payment_doc
from tests.test_workflow_read_service import FakeConnection, FakePayments, _payment

_PAYMENT = {"paymentId": "PAY-abc12345", "rail": "WIRE", "amount": 250.0, "currency": "USD"}
_PACS008 = {
    pacs008.ROOT: {pacs008.MESSAGE_ROOT: {
        "GrpHdr": {"MsgId": "MSG-OUT-1"},
        "CdtTrfTxInf": [{"PmtId": {
            "InstrId": "INSTR-1", "EndToEndId": "E2E-1", "TxId": "TX-1",
            "UETR": "11111111-1111-4111-8111-111111111111"}}],
    }}
}


def _received():
    return pacs002.build_received(
        payment=_PAYMENT, original_message=_PACS008, reason_code="RC01",
        rejecting_bic="CHASUS33", rejecting_name="Chase", now=NOW)


# --- the builder ------------------------------------------------------------------

def test_received_rjct_answers_our_pacs008_by_its_own_references():
    body = pacs002.body(_received())

    assert body["OrgnlGrpInfAndSts"]["OrgnlMsgId"] == "MSG-OUT-1"
    [tx] = body["TxInfAndSts"]
    assert tx["TxSts"] == "RJCT"
    assert tx["OrgnlEndToEndId"] == "E2E-1"
    assert tx["OrgnlUETR"] == "11111111-1111-4111-8111-111111111111"
    assert tx["StsRsnInf"] == {"Rsn": {"Cd": "RC01"}, "AddtlInf": "Incorrect bank identifier"}


def test_received_rjct_is_instructed_by_the_rejecting_agent_to_us():
    group = pacs002.body(_received())["GrpHdr"]

    assert group["InstgAgt"]["FinInstnId"]["BICFI"] == "CHASUS33"
    assert group["InstdAgt"]["FinInstnId"]["BICFI"] != "CHASUS33"
    assert group["MsgId"].startswith("STSRPT-RCVD-")


def test_received_rjct_serialises_to_xml():
    assert "<TxSts>RJCT</TxSts>" in pacs002.to_xml(_received())


# --- the record -------------------------------------------------------------------

def test_status_report_record_links_back_and_is_not_an_attempt():
    attempt = {"paymentExecutionId": "PE-1"}
    record = ed.status_report_execution(
        payment=_PAYMENT, direction=ed.RECEIVED, message=_received(), reason_code="RC01",
        reason_text="Incorrect bank identifier", message_id="STSRPT-RCVD-1", attempt=1,
        original_execution=attempt, original_message_ref="PM-9", now=NOW)

    assert record["messageType"] == "pacs.002"
    assert record["direction"] == "RECEIVED"
    assert record["originalPaymentExecutionId"] == "PE-1"
    assert record["originalMessageRef"] == "PM-9"
    assert record["railStatus"]["code"] == "RJCT"
    assert record["paymentExecutionId"].startswith("PE")


# --- who writes it ----------------------------------------------------------------

def test_a_pacs008_attempt_is_typed_and_directed(service, db):  # noqa: F811
    _initiate_external(service)

    [attempt] = db["paymentExecutions"].docs
    assert (attempt["messageType"], attempt["direction"]) == ("pacs.008", "SENT")


def test_a_rail_nack_records_the_received_rjct_beside_the_attempt(service, db):  # noqa: F811
    service.rail_gateway = NullRailGateway()
    with pytest.raises(ValueError, match="Rail rejected"):
        _initiate_external(service)

    attempt, report = db["paymentExecutions"].docs
    assert attempt["messageType"] == "pacs.008"
    assert report["messageType"] == "pacs.002"
    assert report["direction"] == "RECEIVED"
    assert report["attempt"] == attempt["attempt"] == 1
    assert report["originalPaymentExecutionId"] == attempt["paymentExecutionId"]
    assert report["originalMessageRef"] == attempt["paymentMessageId"]
    assert report["reasonCode"] == "FF01"
    body = pacs002.body(report["message"])
    assert body["OrgnlGrpInfAndSts"]["OrgnlMsgId"] == pacs008.body(attempt["message"])["GrpHdr"]["MsgId"]


def test_an_inbound_reject_records_a_sent_rjct_and_no_attempt(service, db):  # noqa: F811
    service.receive_inbound(_message(debtor_name="Vostok Heavy Industries"))

    [report] = db["paymentExecutions"].docs
    payment = _payment_doc(db)
    assert report["messageType"] == "pacs.002"
    assert report["direction"] == "SENT"
    assert report["reasonCode"] == "RR04"
    assert report["originalPaymentExecutionId"] is None
    assert report["paymentId"] == payment["paymentId"]
    assert report["originalMessageRef"]


# --- the guards -------------------------------------------------------------------

def test_a_status_report_does_not_advance_the_attempt_counter(service, db):  # noqa: F811
    service.rail_gateway = NullRailGateway()
    with pytest.raises(ValueError):
        _initiate_external(service)
    [payment] = db["payments"].docs

    ctx = SimpleNamespace(
        collections=SimpleNamespace(payment_executions=db["paymentExecutions"]),
        payment_id=payment["paymentId"])

    assert execute._next_attempt(ctx) == 2


def test_the_read_model_separates_attempts_from_status_reports():
    attempt = {"paymentId": "PAY-1", "attempt": 1, "messageType": "pacs.008",
               "message": _PACS008}
    legacy = {"paymentId": "PAY-1", "attempt": 2, "message": _PACS008}  # pre-R3: no type
    report = {"paymentId": "PAY-1", "attempt": 2, "messageType": "pacs.002",
              "direction": "RECEIVED", "message": _received()}
    conn = FakeConnection(FakePayments([_payment("PAY-1")]),
                          executions=[attempt, legacy, report])

    payment = svc.get_payment(conn, "db", "PAY-1")

    assert [e["attempt"] for e in payment["executions"]] == [1, 2]
    assert all(e.get("messageType") != "pacs.002" for e in payment["executions"])
    [shown] = payment["statusReports"]
    assert "<TxSts>RJCT</TxSts>" in shown["messageXml"]
