"""Return reason catalog, clearing-system mapping and the generalised pacs.004 (wire returns plan RT1)."""

import pytest

from contexts.financial_gateway.domain import clearing_systems, pacs004
from contexts.payment_order_initiation.domain import return_reasons as rr


def test_the_pdf_codes_return_both_directions_with_the_right_initiator():
    assert rr.resolve("AC04", rr.OUTGOING).initiator == rr.BENEFICIARY_BANK
    assert rr.resolve("AC03", rr.INCOMING).initiator == rr.OWN_BANK
    assert rr.resolve("MS03", rr.OUTGOING, "cannot apply").additional_text == "cannot apply"


def test_ms03_requires_text_and_unknown_codes_are_refused():
    with pytest.raises(rr.ReturnReasonError, match="additional text"):
        rr.resolve("MS03", rr.OUTGOING, "  ")
    with pytest.raises(rr.ReturnReasonError, match="Unknown"):
        rr.resolve("RC01", rr.OUTGOING)


def test_legacy_unable_to_apply_codes_stay_valid_for_incoming_only():
    assert rr.resolve("AC01", rr.INCOMING)
    with pytest.raises(rr.ReturnReasonError, match="Unknown"):
        rr.resolve("RR04", rr.INCOMING)
    with pytest.raises(rr.ReturnReasonError, match="cannot return"):
        rr.resolve("AC01", rr.OUTGOING)
    assert set(rr.codes_for(rr.OUTGOING)) == {"AC04", "AC03", "MS03"}


def test_domestic_returns_are_clearing_with_a_clearing_system_and_cross_border_is_inda():
    assert clearing_systems.settlement_for(domestic=True, network="FEDWIRE") == ("CLRG", "FDW")
    assert clearing_systems.settlement_for(domestic=True, network="LYNX") == ("CLRG", "LYX")
    assert clearing_systems.settlement_for(domestic=True, network=None) == ("CLRG", "FDW")
    assert clearing_systems.settlement_for(domestic=False, network="SWIFT") == ("INDA", None)
    assert "CHIPS" in clearing_systems.PROVISIONAL


def _payment(**over):
    return {"paymentId": "PAY-o", "uetr": "uetr-1", "msgId": "MSG-1", "endToEndId": "E2E-1",
            "txnId": "TXN-1", "instructionId": "INSTR-1",
            "debtor": {"name": "Us Customer", "bic": "LEAFUS33", "bankName": "Leafy"},
            "creditor": {"name": "Them Ltd", "bic": "DEUTDEFF", "bankName": "Deutsche"},
            "senderReferences": {"msgId": "S-MSG", "endToEndId": "S-E2E", "txId": "S-TX",
                                 "instructionId": "S-IN"}, **over}


def _build(direction, **over):
    return pacs004.build_return(
        original=_payment(), return_payment={"paymentId": "PAY-r", "amount": 10.0, "currency": "EUR"},
        direction=direction, reason_code="AC04", settlement_method="CLRG", clearing_system="FDW",
        original_message_ref="PM-1", clearing_ref="FDW-REF", **over)


def test_an_outgoing_return_is_received_from_the_beneficiary_bank_with_the_chain_reversed():
    body = pacs004.body(_build("OUTGOING", additional_text="closed"))
    tx = body["TxInf"][0]

    assert body["GrpHdr"]["InstgAgt"]["FinInstnId"]["BICFI"] == "DEUTDEFF"
    assert body["GrpHdr"]["SttlmInf"] == {"SttlmMtd": "CLRG", "ClrSys": {"Cd": "FDW"}}
    assert tx["OrgnlGrpInf"]["OrgnlMsgId"] == "MSG-1"
    assert (tx["OrgnlUETR"], tx["OrgnlClrSysRef"]) == ("uetr-1", "FDW-REF")
    assert tx["RtrChain"]["Dbtr"]["Pty"]["Nm"] == "Them Ltd"
    assert tx["RtrChain"]["Cdtr"]["Pty"]["Nm"] == "Us Customer"
    assert tx["RtrRsnInf"] == {"Rsn": {"Cd": "AC04"}, "AddtlInf": ["closed"]}
    assert tx["RtrdIntrBkSttlmAmt"]["#text"] == 10.0


def test_an_incoming_return_is_sent_by_us_using_the_senders_references():
    body = pacs004.body(_build("INCOMING"))
    tx = body["TxInf"][0]

    from contexts.payment_order_initiation.domain import bank_identity

    assert body["GrpHdr"]["InstgAgt"]["FinInstnId"]["BICFI"] == bank_identity.OUR_BIC
    assert tx["OrgnlGrpInf"]["OrgnlMsgId"] == "S-MSG"
    assert tx["OrgnlEndToEndId"] == "S-E2E"
    assert "AddtlInf" not in tx["RtrRsnInf"]
