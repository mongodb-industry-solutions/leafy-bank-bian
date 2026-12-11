"""Wire cover (SERIAL | COVER): routing, the two mappers, stage 5, stage 7 (cover plan C1-C5).

Pure tests first (routing decision, pacs.009 and the COVE pacs.008), then the saga: a COVER wire
must leave two linked messages and two positions, and a SERIAL wire must be exactly what it was.
"""

import ast
import pathlib
from datetime import date

import pytest

from contexts.payment_orchestration.domain import routing
from contexts.payment_rail.adapters.simulated_wire_rail import SimulatedWireRail
from contexts.payment_rail.domain import execution_documents, gpi, pacs008, pacs009
from contexts.payment_settlement import settle
from api_models import PaymentOrderInitiateRequest
from tests.test_payments_service import (  # reuse the fixtures, don't fork them
    FakeConnection,
    _initiate,
    _initiate_external,
    db,       # noqa: F401 - pytest fixture
    service,  # noqa: F401 - pytest fixture
)

_TRANSACTIONS = pathlib.Path(__file__).resolve().parents[1]


def _decide(**over):
    kwargs = dict(
        rail="WIRE", wire_type="INTERNATIONAL", priority="NORMAL", amount=250.0,
        currency="USD", creditor_country="GB", creditor_bic="NWBKGB2L",
        requested_execution_date=None, now=date(2026, 12, 9), now_hour_et=10,
    )
    return routing.decide(**{**kwargs, **over})


# --- the request contract ----------------------------------------------------------

def _request(**over):
    return PaymentOrderInitiateRequest(**{
        "customerId": "CUST-1", "type": "CREDIT_TRANSFER", "rail": "WIRE",
        "debtor": {"accountId": "ACC-debtor"},
        "creditor": {"name": "Acme", "accountNo": "1", "bic": "NWBKGB2L", "bankCountry": "GB"},
        "instructedAmount": 100.0, "instructedCurrency": "USD", **over})


def test_the_method_is_wire_only_and_serial_or_cover():
    assert _request(settlementMethod="COVER").settlementMethod == "COVER"
    assert _request().settlementMethod is None
    with pytest.raises(ValueError):
        _request(settlementMethod="PARALLEL")
    with pytest.raises(ValueError, match="WIRE rail only"):
        _request(rail="INTERNAL", creditor={"accountId": "ACC-creditor"},
                 settlementMethod="COVER")


def test_a_wire_always_stores_its_method_and_other_rails_store_none(service, db):  # noqa: F811
    assert _initiate_to_gb(service)["settlementMethod"] == "SERIAL"
    assert _initiate(service)["settlementMethod"] is None


# --- routing -------------------------------------------------------------------

def test_a_serial_route_is_what_it_was_before_the_method_existed():
    assert _decide() == _decide(settlement_method="SERIAL")
    roles = [h.role for h in _decide().route]
    assert roles == ["DEBTOR_AGENT", "SENDER_CORRESPONDENT", "INTERMEDIARY", "CREDITOR_AGENT"]


def test_a_cross_border_cover_route_carries_the_funds_through_the_correspondents():
    strategy = _decide(settlement_method="COVER")
    assert strategy.settlement_method == "COVER"
    assert [(h.role, h.bic) for h in strategy.route] == [
        ("DEBTOR_AGENT", "LEAFUS33"),
        ("COVER_INTERMEDIARY", "CHASUS33"),
        ("COVER_INTERMEDIARY", "BARCGB22"),
        ("CREDITOR_AGENT", "NWBKGB2L"),
    ]
    assert [h.seq for h in strategy.route] == [1, 2, 3, 4]


def test_a_domestic_cover_route_funds_through_our_usd_correspondent():
    strategy = _decide(wire_type="DOMESTIC", creditor_country="US", creditor_bic="CITIUS33",
                       settlement_method="COVER")
    assert [(h.role, h.bic) for h in strategy.route] == [
        ("DEBTOR_AGENT", "LEAFUS33"),
        ("COVER_INTERMEDIARY", "CHASUS33"),
        ("CREDITOR_AGENT", "CITIUS33"),
    ]
    assert strategy.route[1].keyed_by == routing.DOMESTIC_COVER_KEY
    assert strategy.network != "SWIFT"


def test_a_domestic_cover_to_the_funding_correspondent_itself_is_refused():
    with pytest.raises(routing.CoverUnavailable, match="Send it SERIAL"):
        _decide(wire_type="DOMESTIC", creditor_country="US", creditor_bic="CHASUS33",
                settlement_method="COVER")


def test_a_cross_border_cover_with_no_bank_between_is_refused():
    with pytest.raises(routing.CoverUnavailable):
        _decide(creditor_country="XX", creditor_bic="CHASUS33", settlement_method="COVER")


def test_the_method_is_ignored_off_the_wire_rail():
    strategy = _decide(rail="INTERNAL", wire_type=None, settlement_method="COVER")
    assert strategy.settlement_method == "SERIAL" and strategy.route == ()


def test_gpi_follows_the_pacs008_path_only_and_renumbers_it():
    route = [dict(h.__dict__) for h in _decide(settlement_method="COVER").route]
    path = gpi.path_of(route, "SWIFT")
    assert [(h["seq"], h["bic"]) for h in path] == [(1, "LEAFUS33"), (2, "NWBKGB2L")]
    assert gpi.path_of(route, "FEDWIRE") == [], "a domestic wire is never tracked"


# --- the two messages ------------------------------------------------------------

_SNAPSHOT = {
    "valueDate": "2026-12-10", "clearingNetwork": "SWIFT", "settlementMethod": "COVER",
    "instructingAgent": {"bic": "LEAFUS33", "bankName": "Leafy Bank"},
    "beneficiaryAgent": {"bic": "NWBKGB2L", "bankName": "NatWest"},
    "route": [
        {"seq": 1, "role": "DEBTOR_AGENT", "bic": "LEAFUS33"},
        {"seq": 2, "role": "COVER_INTERMEDIARY", "bic": "CHASUS33", "bankName": "JPMorgan"},
        {"seq": 3, "role": "COVER_INTERMEDIARY", "bic": "BARCGB22", "bankName": "Barclays"},
        {"seq": 4, "role": "CREDITOR_AGENT", "bic": "NWBKGB2L"},
    ],
}
_PAYMENT = {
    "paymentId": "PAY-1", "msgId": "MSG-1", "instructionId": "INSTR-1", "txnId": "TXN-1",
    "endToEndId": "E2E-1", "uetr": "7d3c0a2e-6b8f-4f4e-9a55-0a1b2c3d4e5f",
    "currency": "USD", "amount": 250.0, "initiatedAt": "2026-12-09T10:00:00Z",
    "debtor": {"name": "Alice", "accountNo": "111"},
    "creditor": {"name": "Acme", "accountNo": "999", "bic": "NWBKGB2L", "bankName": "NatWest"},
    "correspondent": {"correspondentBic": "BARCGB22"},
    "remittance": {"unstructured": "INV-1"},
}


def test_a_cover_pacs008_goes_direct_to_the_beneficiary_bank_with_method_cove():
    body = pacs008.body(pacs008.build(_PAYMENT, snapshot=_SNAPSHOT))
    assert body["GrpHdr"]["SttlmInf"]["SttlmMtd"] == "COVE"
    assert body["GrpHdr"]["InstdAgt"]["FinInstnId"]["BICFI"] == "NWBKGB2L"
    assert body["CdtTrfTxInf"][0]["IntrmyAgt1"] is None


def test_the_pacs009_shares_the_uetr_and_end_to_end_id_and_names_the_chain():
    message = pacs009.build(_PAYMENT, snapshot=_SNAPSHOT)
    assert list(message["Document"]) == ["FICdtTrf"]
    body = pacs009.body(message)
    txn = body["CdtTrfTxInf"][0]
    assert txn["PmtId"]["UETR"] == _PAYMENT["uetr"]
    assert txn["PmtId"]["EndToEndId"] == "E2E-1"
    assert txn["PmtId"]["InstrId"] == "INSTR-1-COV"
    assert body["GrpHdr"]["MsgId"] == "MSG-1-COV"
    assert body["GrpHdr"]["InstdAgt"]["FinInstnId"]["BICFI"] == "CHASUS33"
    assert txn["IntrmyAgt1"]["FinInstnId"]["BICFI"] == "BARCGB22"
    assert txn["Cdtr"]["FinInstnId"]["BICFI"] == "NWBKGB2L"
    under = txn["UndrlygCstmrCdtTrf"]
    assert under["Dbtr"]["Nm"] == "Alice" and under["Cdtr"]["Nm"] == "Acme"
    assert under["InstdAmt"]["#text"] == 250.0
    xml = pacs009.to_xml(message)
    assert "<FICdtTrf>" in xml and "pacs.009.001.08" in xml and _PAYMENT["uetr"] in xml


def test_the_pacs009_mapper_does_no_io():
    tree = ast.parse((_TRANSACTIONS / "contexts/payment_rail/domain/pacs009.py").read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not [m for m in imported if m.split(".")[0] in {"pymongo", "bson", "process"}]


def test_the_simulated_rail_accepts_a_pacs009_and_refuses_one_with_no_creditor_agent():
    rail = SimulatedWireRail()
    message = pacs009.build(_PAYMENT, snapshot=_SNAPSHOT)
    ack = rail.submit(message, network="SWIFT", payment_id="PAY-1")
    assert ack.accepted and ack.network_ref.endswith("-COV")

    broken = pacs009.build(_PAYMENT, snapshot=_SNAPSHOT)
    pacs009.body(broken)["CdtTrfTxInf"][0]["CdtrAgt"] = None
    assert not rail.submit(broken, network="SWIFT", payment_id="PAY-1").accepted


# --- the saga ----------------------------------------------------------------------

def _initiate_to_gb(svc, **over):
    kwargs = dict(
        creditor_account_ref=None,
        creditor_party={"accountNo": "9876543210", "name": "Acme Corp", "bic": "NWBKGB2L",
                        "bankName": "NatWest", "bankCountry": "GB"},
        payment_rail="WIRE",
        wire_details={"wireType": "INTERNATIONAL",
                      "messageDefinitionIdentifier": "pain.001.001.09", "network": "SWIFT"},
    )
    return _initiate(svc, **{**kwargs, **over})


def _positions(db):
    return {d["leg"]: d for d in db["settlementPositions"].docs}


def test_a_cover_wire_leaves_two_linked_executions_with_one_uetr(service, db):  # noqa: F811
    payment = _initiate_to_gb(service, settlement_method="COVER")
    assert payment["settlementMethod"] == "COVER"

    executions = db["paymentExecutions"].docs
    attempts = [e for e in executions if e["messageType"] != "pacs.002"]
    assert sorted((e["leg"], e["messageType"]) for e in attempts) == [
        ("COVER", "pacs.009"), ("PRIMARY", "pacs.008")]
    assert len({e["uetr"] for e in attempts}) == 1
    assert len({e["attempt"] for e in attempts}) == 1, "the cover is the same attempt"
    assert all(e["status"] == "ACKNOWLEDGED" for e in attempts)

    refs = db["payments"].docs[0]["refs"]
    assert len(refs["paymentExecutionIds"]) == 2
    primary = next(e for e in attempts if e["leg"] == "PRIMARY")
    assert refs["canonicalJsonId"] == primary["paymentMessageId"], "the money move keys off the pacs.008"

    messages = db["canonicalJsonStorage"].docs
    assert {m["messageFormat"] for m in messages if m["direction"] == "OUTBOUND"} == {
        "pacs.008.001.08", "pacs.009.001.08"}
    cover_message = next(m for m in messages if m["messageFormat"] == "pacs.009.001.08")
    assert cover_message["purpose"] == "COVER_PAYMENT"

    names = [c["name"] for c in db["paymentEvents"].docs if c.get("kind") == "CHECK"]
    assert "cover_message_generated" in names and "cover_submission_acknowledged" in names


def test_the_cover_settles_before_the_beneficiary_credit(service, db):  # noqa: F811
    _initiate_to_gb(service, settlement_method="COVER")

    positions = _positions(db)
    assert set(positions) == {"COVER", "PRIMARY"}
    assert positions["COVER"]["settlementStatus"] == "SETTLED"
    assert db["payments"].docs[0]["lifecycle"]["settlementStatus"] == "PENDING", (
        "the beneficiary credit has not been confirmed yet")
    cover_execution = next(e for e in db["paymentExecutions"].docs if e.get("leg") == "COVER")
    assert positions["COVER"]["coverExecutionId"] == cover_execution["paymentExecutionId"]

    settle.complete_due(FakeConnection(db), "db", delay_seconds=0)
    assert db["payments"].docs[0]["lifecycle"]["currentState"] == "SETTLED"


def test_a_retry_after_a_delay_keeps_one_cover_position_and_rewrites_the_primary(
        service, db):  # noqa: F811
    _initiate_to_gb(service, settlement_method="COVER", settlement_outcome="DELAYED")
    assert [p["leg"] for p in db["settlementPositions"].docs] == ["COVER", "PRIMARY"]
    cover_id = _positions(db)["COVER"]["settlementPositionId"]

    exception = db["exceptions"].docs[0]
    service.resolve_exception(
        exception["exceptionId"], action="RETRY_SETTLEMENT", new_settlement_outcome="MATCHED")

    positions = _positions(db)
    assert len(db["settlementPositions"].docs) == 2
    assert positions["COVER"]["settlementPositionId"] == cover_id
    assert positions["PRIMARY"]["runCount"] == 2


def test_a_serial_wire_is_unchanged_by_the_method(service, db):  # noqa: F811
    payment = _initiate_to_gb(service)
    assert payment["settlementMethod"] == "SERIAL"
    attempts = [e for e in db["paymentExecutions"].docs if e["messageType"] != "pacs.002"]
    assert [(e["leg"], e["messageType"]) for e in attempts] == [("PRIMARY", "pacs.008")]
    assert [p["leg"] for p in db["settlementPositions"].docs] == ["PRIMARY"]
    body = pacs008.body(attempts[0]["message"])
    assert body["GrpHdr"]["SttlmInf"]["SttlmMtd"] == "INDA"


def test_gpi_tracks_a_cover_wire_along_the_pacs008_path(service, db):  # noqa: F811
    _initiate_to_gb(service, settlement_method="COVER")
    events = sorted((e for e in db["paymentEvents"].docs if e.get("kind") == "GPI"),
                    key=lambda e: e["seq"])
    assert [e["hop"]["bic"] for e in events] == ["LEAFUS33"], "the creditor agent reports at credit"
    settle.complete_due(FakeConnection(db), "db", delay_seconds=0)
    events = sorted((e for e in db["paymentEvents"].docs if e.get("kind") == "GPI"),
                    key=lambda e: e["seq"])
    assert [e["hop"]["bic"] for e in events] == ["LEAFUS33", "NWBKGB2L"]
    assert events[-1]["gpiStatus"] == gpi.ACCC and events[-1]["hop"]["role"] == "CREDITOR_AGENT"


def test_a_domestic_cover_wire_is_not_tracked_by_gpi(service, db):  # noqa: F811
    _initiate(
        service, settlement_method="COVER", creditor_account_ref=None, payment_rail="WIRE",
        creditor_party={"accountNo": "9876543210", "name": "Contoso", "bic": "CITIUS33",
                        "bankName": "Citibank", "bankCountry": "US"},
        wire_details={"wireType": "DOMESTIC", "messageDefinitionIdentifier": "pain.001.001.09",
                      "network": "FEDWIRE"})
    assert [e for e in db["paymentEvents"].docs if e.get("kind") == "GPI"] == []
    assert {e["leg"] for e in db["paymentExecutions"].docs if e["messageType"] != "pacs.002"} == {
        "PRIMARY", "COVER"}


def test_a_cover_wire_with_no_funding_chain_is_refused_at_routing(service, db):  # noqa: F811
    with pytest.raises(ValueError, match="Send it SERIAL"):
        _initiate_external(service, settlement_method="COVER")  # CHASUS33 beneficiary, domestic
    assert db["paymentExecutions"].docs == []
