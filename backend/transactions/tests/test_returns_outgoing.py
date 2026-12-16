"""`returns.return_outgoing` (wire returns plan RT4): a settled outgoing wire sent back in full."""

import pytest

from contexts.payment_order_initiation.domain import lifecycle as L
from contexts.payment_settlement import returns, settle
from tests.test_payments_service import (  # noqa: F401 - fixtures are used by name
    DEBTOR,
    FakeConnection,
    _initiate_external,
    db,
    service,
)
from tests.test_stage_nine import _collections_from, _db_payment


def _settled_wire(service, db, **over):
    _initiate_external(service, **over)
    settle.complete_due(FakeConnection(db), "leafy_bank_bian", delay_seconds=0)
    return _db_payment(db)


def _return(db, payment, **over):
    kwargs = dict(reason_code="AC04")
    return returns.return_outgoing(_collections_from(db), payment, **{**kwargs, **over})


def _balance(db, account_id):
    return db["accounts"].find_one({"accountId": account_id})["balance"]["current"]


def test_a_settled_wire_is_returned_in_full_and_the_customer_is_credited(service, db):  # noqa: F811
    original = _settled_wire(service, db)
    assert original["lifecycle"]["currentState"] == L.SETTLED
    debited = _balance(db, DEBTOR)
    amount = original["amount"]

    ret = _return(db, original)

    assert _balance(db, DEBTOR) == debited + amount
    assert _balance(db, "ACC-CLEARING-WIRE") == 0.0, "clearing holds nothing after the return"
    assert ret["lifecycle"]["currentState"] == L.SETTLED
    assert ret["direction"] == "INBOUND"
    assert ret["amount"] == amount and ret["currency"] == original["currency"]
    assert ret["uetr"] == original["uetr"]
    assert ret["paymentId"] != original["paymentId"]
    assert ret["endToEndId"] != original["endToEndId"]
    assert ret["returnOf"]["paymentId"] == original["paymentId"]
    assert ret["returnOf"]["endToEndId"] == original["endToEndId"]


def test_the_original_is_linked_to_its_return_and_otherwise_untouched(service, db):  # noqa: F811
    original = _settled_wire(service, db)
    positions_before = [dict(p) for p in db["settlementPositions"].docs]
    txns_before = len(db["transactions"].docs)

    ret = _return(db, original, reason_code="AC03")

    stored = db["payments"].find_one({"paymentId": original["paymentId"]})
    assert stored["status"] == "RETURNED"
    assert stored["return"]["paymentId"] == ret["paymentId"]
    assert stored["return"]["reasonCode"] == "AC03"
    assert stored["return"]["initiator"] == "BENEFICIARY_BANK"
    assert stored["refs"]["returnPaymentId"] == ret["paymentId"]
    assert stored["return"]["eventId"]
    # the original's own history is intact: same settlement, same txn doc
    assert stored["clearing"]["settledAt"] == original["clearing"]["settledAt"]
    assert db["transactions"].find_one({"paymentId": original["paymentId"]})["amount"] == original["amount"]
    assert len(db["transactions"].docs) == txns_before + 1
    positions = db["settlementPositions"].docs
    assert [p for p in positions if p["paymentId"] == original["paymentId"]] == \
        [p for p in positions_before if p["paymentId"] == original["paymentId"]]
    events = [e for e in db["paymentEvents"].docs
              if e["paymentId"] == original["paymentId"] and e["kind"] == "EVENT"
              and e["state"] == "RETURNED"]
    assert len(events) == 1 and events[0]["return"]["paymentId"] == ret["paymentId"]


def test_the_return_writes_a_reverse_position_and_a_pacs004_record(service, db):  # noqa: F811
    original = _settled_wire(service, db)
    ret = _return(db, original)

    positions = [p for p in db["settlementPositions"].docs if p["paymentId"] == ret["paymentId"]]
    assert len(positions) == 1
    assert positions[0]["leg"] == "RETURN"
    assert positions[0]["originalPaymentId"] == original["paymentId"]
    assert positions[0]["settlementStatus"] == "SETTLED"
    assert positions[0]["actualAmount"] == original["amount"]

    execs = [e for e in db["paymentExecutions"].docs if e["paymentId"] == ret["paymentId"]]
    assert len(execs) == 1
    assert execs[0]["messageType"] == "pacs.004" and execs[0]["direction"] == "RECEIVED"
    assert execs[0]["reasonCode"] == "AC04"
    body = execs[0]["message"]["Document"]["PmtRtr"]
    tx = body["TxInf"][0]
    assert tx["OrgnlUETR"] == original["uetr"]
    assert tx["OrgnlEndToEndId"] == original["endToEndId"]
    assert tx["RtrChain"]["Cdtr"]["Pty"]["Nm"] == original["debtor"]["name"]
    assert tx["RtrChain"]["Dbtr"]["Pty"]["Nm"] == original["creditor"]["name"]
    assert any(m.get("purpose") == "RETURN" and m["paymentId"] == ret["paymentId"]
               for m in db["canonicalJsonStorage"].docs)


def test_a_wire_is_returned_once(service, db):  # noqa: F811
    original = _settled_wire(service, db)
    _return(db, original)
    credited = _balance(db, DEBTOR)

    with pytest.raises(returns.ReturnRefused, match="already been returned"):
        _return(db, original)
    assert _balance(db, DEBTOR) == credited


def test_a_return_cannot_be_returned(service, db):  # noqa: F811
    original = _settled_wire(service, db)
    ret = _return(db, original)
    with pytest.raises(returns.ReturnRefused, match="itself a return"):
        _return(db, ret)


def test_an_unsettled_wire_cannot_be_returned(service, db):  # noqa: F811
    _initiate_external(service)
    pending = _db_payment(db)
    assert pending["lifecycle"]["currentState"] == L.IN_PROGRESS
    with pytest.raises(returns.ReturnRefused, match="not settled"):
        _return(db, pending)


def test_a_rejected_wire_cannot_be_returned(service, db):  # noqa: F811
    from process import compensation

    _initiate_external(service)
    pending = _db_payment(db)
    compensation.reject_and_reverse(_collections_from(db), pending, reason="x", reason_code="AC03")
    rejected = _db_payment(db)
    assert rejected["status"] == "REJECTED"
    with pytest.raises(returns.ReturnRefused, match="was rejected"):
        _return(db, rejected)


def test_a_reconciled_wire_can_still_be_returned(service, db):  # noqa: F811
    original = _settled_wire(service, db)
    db["payments"].update_one(
        {"_id": original["_id"]},
        {"$set": {"lifecycle.currentState": "RECONCILED", "status": "RECONCILED"}})
    ret = _return(db, db["payments"].find_one({"_id": original["_id"]}))
    assert ret["lifecycle"]["currentState"] == L.SETTLED
    assert db["payments"].find_one({"_id": original["_id"]})["status"] == "RETURNED"


def test_ms03_needs_additional_text(service, db):  # noqa: F811
    from contexts.payment_order_initiation.domain import return_reasons

    original = _settled_wire(service, db)
    with pytest.raises(return_reasons.ReturnReasonError, match="additional text"):
        _return(db, original, reason_code="MS03")
    ret = _return(db, original, reason_code="MS03", additional_text="Beneficiary bank cannot apply")
    assert ret["returnReason"]["additionalText"] == "Beneficiary bank cannot apply"


def test_a_finished_return_is_left_alone_by_the_resume_sweep(service, db):  # noqa: F811
    original = _settled_wire(service, db)
    _return(db, original)
    assert returns.resume_unfinished(FakeConnection(db), "leafy_bank_bian", older_than_seconds=0) == 0


def test_the_lever_returns_a_settled_wire_after_the_visible_window(service, db):  # noqa: F811
    _initiate_external(service, simulated_return={"reasonCode": "AC04"})
    conn = FakeConnection(db)
    assert returns.run_due(conn, "leafy_bank_bian", delay_seconds=0) == 0, "not settled yet"
    settle.complete_due(conn, "leafy_bank_bian", delay_seconds=0)

    assert returns.run_due(conn, "leafy_bank_bian", delay_seconds=3600) == 0, "still inside the window"
    assert returns.run_due(conn, "leafy_bank_bian", delay_seconds=0) == 1
    assert returns.run_due(conn, "leafy_bank_bian", delay_seconds=0) == 0, "returned once"

    original = _db_payment(db)
    assert original["status"] == "RETURNED" and original["return"]["reasonCode"] == "AC04"


def test_the_lever_is_validated_at_capture(service, db):  # noqa: F811
    with pytest.raises(ValueError, match="simulatedReturn"):
        _initiate_external(service, simulated_return={"reasonCode": "XX99"})
    with pytest.raises(ValueError, match="simulatedReturn"):
        _initiate_external(service, simulated_return={"reasonCode": "MS03"})
    assert db["payments"].docs == []


def test_a_cover_wire_cannot_carry_the_return_lever(service, db):  # noqa: F811
    with pytest.raises(ValueError, match="COVER wire"):
        _initiate_external(service, payment_method="COVER", simulated_return={"reasonCode": "AC04"})
    assert db["payments"].docs == []


def test_the_request_model_refuses_a_return_on_a_cover_wire():
    from pydantic import ValidationError

    from api_models import PaymentOrderInitiateRequest

    with pytest.raises(ValidationError, match="COVER wire"):
        PaymentOrderInitiateRequest(
            customerId="CUST-1", type="CREDIT_TRANSFER", rail="WIRE",
            debtor={"accountId": "ACC-debtor"},
            creditor={"accountNo": "123", "name": "Ext", "bic": "NWBKGB2L"},
            instructedAmount=100.0, instructedCurrency="USD",
            paymentMethod="COVER", simulatedReturn={"reasonCode": "AC04"},
        )


def test_a_settled_cover_wire_cannot_be_returned(service, db):  # noqa: F811
    original = _settled_wire(service, db)
    db["payments"].update_one({"_id": original["_id"]}, {"$set": {"paymentMethod": "COVER"}})
    with pytest.raises(returns.ReturnRefused, match="COVER wire"):
        _return(db, db["payments"].find_one({"_id": original["_id"]}))


def test_the_service_returns_by_payment_id_and_refuses_an_unknown_one(service, db):  # noqa: F811
    original = _settled_wire(service, db)
    ret = service.return_payment(original["paymentId"], reason_code="AC03")
    assert ret["returnOf"]["paymentId"] == original["paymentId"]
    with pytest.raises(ValueError, match="not found"):
        service.return_payment("PAY-nope", reason_code="AC03")


def test_the_read_model_links_the_original_and_its_return_both_ways(service, db):  # noqa: F811
    from services import workflow_read_service

    original = _settled_wire(service, db)
    ret = _return(db, original)

    class _Conn(FakeConnection):
        def get_collection(self, _db_name, name):
            return db[name]

    conn = _Conn(db)
    stored_original = db["payments"].find_one({"paymentId": original["paymentId"]})
    stored_return = db["payments"].find_one({"paymentId": ret["paymentId"]})

    to_return = workflow_read_service._linked_return(conn, "leafy_bank_bian", stored_original)
    to_original = workflow_read_service._linked_return(conn, "leafy_bank_bian", stored_return)

    assert to_return["role"] == "RETURN" and to_return["paymentId"] == ret["paymentId"]
    assert to_original["role"] == "ORIGINAL" and to_original["paymentId"] == original["paymentId"]
    pacs004 = [e for e in db["paymentExecutions"].docs if e["messageType"] == "pacs.004"][0]
    assert "PmtRtr" in workflow_read_service._with_xml(dict(pacs004))["messageXml"]

    # The pacs.004 is stored on the return, and shown on both halves of the link.
    def _own(pid):
        return [dict(e) for e in db["paymentExecutions"].docs if e["paymentId"] == pid]
    on_return = workflow_read_service._return_messages(
        conn, "leafy_bank_bian", stored_return, _own(ret["paymentId"]))
    on_original = workflow_read_service._return_messages(
        conn, "leafy_bank_bian", stored_original, _own(original["paymentId"]))
    assert [m["paymentExecutionId"] for m in on_original] == \
        [m["paymentExecutionId"] for m in on_return] == [pacs004["paymentExecutionId"]]
    assert "PmtRtr" in on_original[0]["messageXml"]


def test_the_resume_sweep_records_a_pacs004_a_crash_never_wrote(service, db):  # noqa: F811
    original = _settled_wire(service, db)
    ret = _return(db, original)
    pid = ret["paymentId"]
    for name in ("paymentExecutions", "canonicalJsonStorage"):
        db[name].docs[:] = [d for d in db[name].docs if d.get("paymentId") != pid]
    db["payments"].update_one({"_id": ret["_id"]}, {
        "$set": {"refs.returnMessageId": None, "lifecycle.currentState": "DRAFT"}})

    assert returns.resume_unfinished(FakeConnection(db), "leafy_bank_bian", older_than_seconds=0) == 1

    stored = db["payments"].find_one({"_id": ret["_id"]})
    assert stored["refs"]["returnMessageId"]
    assert len([e for e in db["paymentExecutions"].docs
                if e["paymentId"] == pid and e.get("messageType") == "pacs.004"]) == 1
    assert len([m for m in db["canonicalJsonStorage"].docs if m["paymentId"] == pid]) == 1
