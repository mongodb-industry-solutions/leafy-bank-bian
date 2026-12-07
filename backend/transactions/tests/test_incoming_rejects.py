"""Incoming wire rejects (wire rejects plan R6): AC03 and RR03 from bank validation.

An incoming message that cannot name an account (malformed IBAN) or a creditor (no name or
address) is rejected with a pacs.002 RJCT that we SEND, not parked in the UTA queue.
RR04 (sanctions) is covered in `test_reject_record.py`.
"""

import pytest

from contexts.financial_gateway.domain import pacs002, simulate
from contexts.payment_order_initiation.domain import reject_reasons as rr
from process import exceptions as exc_module
from tests.test_payments_service import CREDITOR, db, service  # noqa: F401
from tests.test_stage_ten import _message, _payment_doc

_INVALID_IBAN = "GB00NOSUCH0000000000"


def _assert_rejected(db, code, initiator=rr.BANK_VALIDATION):
    payment = _payment_doc(db)
    assert payment["status"] == "REJECTED"
    assert payment["acceptanceDecision"]["reasonCode"] == code
    assert payment["rejection"]["reasonCode"] == code
    assert payment["rejection"]["initiator"] == initiator
    assert payment["rejection"]["originatingStage"] == "4 accept"
    assert list(db["exceptions"].find({})) == [], "a reject is not an Unable-to-Apply hold"
    assert db["transactions"].docs == [], "nothing is posted"
    [report] = db["paymentExecutions"].docs
    assert (report["messageType"], report["direction"], report["reasonCode"]) == (
        "pacs.002", "SENT", code)
    body = pacs002.body(report["message"])
    assert body["TxInfAndSts"][0]["TxSts"] == "RJCT"
    assert body["TxInfAndSts"][0]["StsRsnInf"]["Rsn"]["Cd"] == code
    return payment


def test_a_malformed_iban_is_rejected_ac03(service, db):  # noqa: F811
    service.receive_inbound(_message(iban=_INVALID_IBAN))

    payment = _assert_rejected(db, "AC03")
    assert payment["beneficiaryResolution"] is None or "matchOutcome" not in (
        payment["beneficiaryResolution"] or {})
    failed = [c for c in payment["checks"] if c["name"] == "inbound_format_validated"]
    assert failed and failed[0]["result"] == "FAIL"


def test_a_missing_creditor_name_is_rejected_rr03(service, db):  # noqa: F811
    service.receive_inbound(_message(creditor_name=""))

    _assert_rejected(db, "RR03")


def test_a_wellformed_unknown_iban_is_still_unable_to_apply(service, db):  # noqa: F811
    service.receive_inbound(_message(iban="GB47NOSU00000000000000"))

    assert db["exceptions"].find_one({})["category"] == exc_module.CATEGORY_UTA
    assert _payment_doc(db)["status"] != "REJECTED"


def test_sanctions_still_outranks_a_format_problem(service, db):  # noqa: F811
    service.receive_inbound(_message(iban=_INVALID_IBAN, debtor_name="Vostok Heavy Industries"))

    assert _payment_doc(db)["acceptanceDecision"]["reasonCode"] == "RR04"


@pytest.mark.parametrize("scenario,code", [("INVALID_ACCOUNT", "AC03"),
                                           ("MISSING_CREDITOR", "RR03")])
def test_the_simulator_scenarios_drive_the_rejects(service, db, scenario, code):  # noqa: F811
    service.simulate_inbound(scenario, account_id=CREDITOR)

    _assert_rejected(db, code)


def test_the_new_scenarios_are_offered_by_the_simulator():
    assert {"INVALID_ACCOUNT", "MISSING_CREDITOR"} <= set(simulate.SCENARIOS)


def test_every_incoming_code_resolves_in_the_catalog():
    for code in ("AC03", "RR03", "RR04", "AC01", "AC04"):
        assert rr.resolve(code, rr.INCOMING, "INTERNATIONAL").code == code


@pytest.mark.parametrize("code,message", [
    ("AC03", {"iban": _INVALID_IBAN}),
    ("RR03", {"creditor_name": ""}),
])
def test_an_incoming_reject_is_reported_on_gpi_with_its_code(service, db, code, message):  # noqa: F811
    from contexts.payment_rail.domain import gpi

    service.receive_inbound(_message(**message))

    events = [e for e in db["paymentEvents"].docs if e["kind"] == gpi.KIND]
    [last] = events
    assert (last["gpiStatus"], last["outcome"], last["reasonCode"]) == (
        gpi.RJCT, gpi.REJECTED, code)
    assert gpi.ACCC not in {e["gpiStatus"] for e in events}
