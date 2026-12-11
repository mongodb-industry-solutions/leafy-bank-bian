"""ACH phase 4.8: the operator rejects an entry after acknowledging the file (A-R1)."""

import pytest

from contexts.payment_rail.application import ach_rejects
from contexts.payment_rail.domain import ach_file_documents as files, execution_documents as ex
from process.exceptions import ExceptionConflict
from tests.test_ach_origination import (  # noqa: F401
    _balance, _run, clearing_account,
)
from tests.test_ach_stage_four import _ach, _send
from tests.test_payments_service import DEBTOR, db, service  # noqa: F401

STALE = "440011222"          # in Leafy's directory, gone from FedACH's


def _queue_two(service):
    good = _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    stale = _send(service, amount=300.0,
                  ach=_ach(receiver={"accountNumber": "5550002", "routingNumber": STALE}))
    return good, stale


def _status(db, payment):
    return db["payments"].find_one({"paymentId": payment["paymentId"]})["status"]


def _entry(db, payment):
    return db["paymentExecutions"].find_one({"paymentId": payment["paymentId"]})


@pytest.fixture
def sent(service, db):
    good, stale = _queue_two(service)
    summary = _run(service)
    return good, stale, summary["achFileId"]


def test_an_entry_with_a_stale_routing_number_is_originated_then_rejected(service, db, sent):
    good, stale, file_id = sent
    assert _status(db, stale) == "IN_PROGRESS"                   # the file ack hides the entry reject

    result = ach_rejects.deliver_reject_notices(service, file_id)

    assert result["notices"] == 1 and result["rejected"] == [stale["paymentId"]]
    assert _status(db, stale) == "REJECTED" and _status(db, good) == "IN_PROGRESS"
    entry = _entry(db, stale)
    assert entry["status"] == ex.REJECTED
    assert entry["railStatus"]["code"] == "NOROUTE" and entry["railStatus"]["simulated"] is True
    assert _entry(db, good)["status"] == ex.ACKNOWLEDGED
    rejection = db["payments"].find_one({"paymentId": stale["paymentId"]})["rejection"]
    assert rejection["reasonCode"] == "NOROUTE" and rejection["initiator"] == "ACH_OPERATOR"


def test_the_notice_is_stored_and_one_exception_opens(service, db, sent):
    _, stale, file_id = sent
    ach_rejects.deliver_reject_notices(service, file_id)
    (message,) = [m for m in db["canonicalJsonStorage"].docs
                  if m.get("purpose") == files.ACH_REJECT_NOTICE_PURPOSE]
    assert message["direction"] == files.INBOUND and message["paymentId"] == stale["paymentId"]
    (exception,) = db["exceptions"].docs
    assert exception["category"] == "ACH_ENTRY_REJECTED" and exception["status"] == "OPEN"
    assert exception["paymentId"] == stale["paymentId"]
    assert exception["detail"]["traceNumber"] == _entry(db, stale)["traceNumber"]
    assert exception["detail"]["achFileId"] == file_id


def test_nothing_is_reversed_until_an_operator_approves(service, db, sent):
    _, stale, file_id = sent
    before = _balance(db, DEBTOR)
    ach_rejects.deliver_reject_notices(service, file_id)
    assert _balance(db, DEBTOR) == before                        # customer still debited
    assert _balance(db, "ACC-CLEARING-ACH") == 550.0


def test_delivering_the_notices_twice_changes_nothing_more(service, db, sent):
    _, stale, file_id = sent
    ach_rejects.deliver_reject_notices(service, file_id)
    again = ach_rejects.deliver_reject_notices(service, file_id)
    assert again["rejected"] == [] and again["alreadyRejected"] == [stale["paymentId"]]
    assert len(db["exceptions"].docs) == 1


def test_approving_the_reversal_restores_the_customer_and_nets_clearing_to_zero(service, db, sent):
    good, stale, file_id = sent
    ach_rejects.deliver_reject_notices(service, file_id)
    before = _balance(db, DEBTOR)

    exception_id = db["exceptions"].docs[0]["exceptionId"]
    resolved = service.resolve_exception(exception_id, action="REVERSE_POSTING", note="approved")

    assert resolved["status"] == "RESOLVED"
    assert resolved["resolution"]["action"] == "REVERSE_POSTING"
    assert _balance(db, DEBTOR) == before + 300.0
    assert _balance(db, "ACC-CLEARING-ACH") == 250.0             # only the good entry remains
    (reversal,) = [t for t in db["transactions"].docs if t.get("reversalOf")]
    assert reversal["paymentId"] == stale["paymentId"]
    assert _status(db, stale) == "REJECTED"                      # terminal state unchanged


def test_a_second_approval_is_a_conflict(service, db, sent):
    _, _, file_id = sent
    ach_rejects.deliver_reject_notices(service, file_id)
    exception_id = db["exceptions"].docs[0]["exceptionId"]
    service.resolve_exception(exception_id, action="REVERSE_POSTING")
    before = _balance(db, DEBTOR)
    with pytest.raises(ExceptionConflict):
        service.resolve_exception(exception_id, action="REVERSE_POSTING")
    assert _balance(db, DEBTOR) == before


def test_reverse_posting_is_not_legal_for_a_wire_exception_category(service, db, sent):
    _, _, file_id = sent
    ach_rejects.deliver_reject_notices(service, file_id)
    db["exceptions"].docs[0]["category"] = "SETTLEMENT_RETURNED"
    from process.exceptions import ExceptionActionNotLegal
    with pytest.raises(ExceptionActionNotLegal):
        service.resolve_exception(db["exceptions"].docs[0]["exceptionId"], action="REVERSE_POSTING")


def test_an_unacknowledged_file_gets_no_notices(service, db, sent):
    _, _, file_id = sent
    db[files.ACH_FILES].docs[0]["status"] = files.REJECTED
    result = ach_rejects.deliver_reject_notices(service, file_id)
    assert result["notices"] == 0 and "REJECTED" in result["reason"]


def test_an_unknown_file_is_refused(service):
    with pytest.raises(LookupError):
        ach_rejects.deliver_reject_notices(service, "ACHF-missing")
