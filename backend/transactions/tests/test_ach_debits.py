"""ACH phase 5.10 to 5.13: outgoing debits behind an authorization record, settled into the customer,
and clawed back (with approval) when returned."""

from datetime import date, datetime, timezone

import pytest

from contexts.party_authentication.domain import ach_authorization as auth
from contexts.payment_rail.adapters.simulated_fedach import SimulatedFedAch
from contexts.payment_rail.application import ach_inbound_processing as inbound, ach_rejects
from contexts.payment_rail.domain import execution_documents as ex
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_settlement import ach_settlement as settle
from process.exceptions import ExceptionActionNotLegal, ExceptionConflict
from tests.test_ach_origination import (  # noqa: F401
    SETTLES, WINDOW, _balance, _run, clearing_account,
)
from tests.test_ach_rejects import STALE
from tests.test_ach_returns import _exceptions, _state
from tests.test_ach_stage_four import _ach, _send
from tests.test_payments_service import DEBTOR, db, joined, service  # noqa: F401

TODAY = date(2026, 12, 10)
AS_OF = datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc)


def _customer(db):
    return db["accounts"].find_one({"accountId": DEBTOR})["customerSnapshot"]["customerId"]


def _authorization(db, **over):
    doc = {"authorizationId": "AUTH-1", "customerId": _customer(db), "status": "ACTIVE",
           "secCode": "PPD",
           "receiver": {"routingNumber": "111222337", "accountNumber": "5550101",
                        "accountType": "CHECKING", "name": "JANE DOE"},
           "scope": {"maxAmountCents": 500_000, "validFrom": "2026-01-01", "validTo": "2027-12-31"},
           "evidence": {"type": "WRITTEN", "reference": "EVID-1"}, **over}
    db["achAuthorizations"].docs.append(doc)
    return doc


def _debit(service, *, amount=500.0, ref="AUTH-1", account="5550101", **over):
    receiver = {"accountNumber": account, **over.pop("receiver", {})}
    return _send(service, amount=amount,
                 ach=_ach(direction="DEBIT", authorizationRef=ref, receiver=receiver, **over))


# --- the pure check --------------------------------------------------------------------

def _check(**over):
    record = {"authorizationId": "A", "customerId": "C1", "status": "ACTIVE", "secCode": "PPD",
              "receiver": {"routingNumber": "111222337", "accountNumber": "55"},
              "scope": {"maxAmountCents": 1000, "validFrom": "2026-01-01", "validTo": "2026-12-31"},
              "evidence": {"type": "WRITTEN"}}
    args = dict(record=record, ref="A", customer_id="C1",
                receiver={"routingNumber": "111222337", "accountNumber": "55"}, sec_code="PPD",
                amount_cents=1000, today=TODAY)
    args.update(over)
    return auth.check(**args)


def test_a_covering_active_authorization_passes():
    assert _check() is None


@pytest.mark.parametrize("over, code", [
    ({"ref": None}, "AUTHORIZATION_MISSING"),
    ({"record": None}, "AUTHORIZATION_NOT_FOUND"),
    ({"customer_id": "C2"}, "AUTHORIZATION_NOT_OURS"),
    ({"receiver": {"routingNumber": "111222337", "accountNumber": "99"}}, "AUTHORIZATION_OUT_OF_SCOPE"),
    ({"receiver": {"routingNumber": "223344556", "accountNumber": "55"}}, "AUTHORIZATION_OUT_OF_SCOPE"),
    ({"sec_code": "CCD"}, "AUTHORIZATION_OUT_OF_SCOPE"),
    ({"amount_cents": 1001}, "AUTHORIZATION_OUT_OF_SCOPE"),
    ({"today": date(2027, 1, 1)}, "AUTHORIZATION_OUT_OF_SCOPE"),
    ({"today": date(2025, 12, 31)}, "AUTHORIZATION_OUT_OF_SCOPE"),
])
def test_each_way_an_authorization_can_fail_has_its_own_code(over, code):
    issue = _check(**over)
    assert issue is not None and issue.code == code


def test_a_revoked_authorization_is_refused():
    record = {"authorizationId": "A", "customerId": "C1", "status": "REVOKED"}
    assert _check(record=record).code == "AUTHORIZATION_REVOKED"


def test_the_evidence_must_suit_the_sec_code():
    ccd = {"authorizationId": "A", "customerId": "C1", "status": "ACTIVE", "secCode": "CCD",
           "receiver": {"routingNumber": "111222337", "accountNumber": "55"},
           "evidence": {"type": "WRITTEN"}}
    assert "needs AGREEMENT" in _check(record=ccd, sec_code="CCD").message
    assert _check(record={**ccd, "evidence": {"type": "AGREEMENT"}}, sec_code="CCD") is None
    ppd = {**ccd, "secCode": "PPD", "evidence": {"type": "AGREEMENT"}}
    assert "needs" in _check(record=ppd).message


# --- stages 2 and 3 --------------------------------------------------------------------

def test_an_authorized_debit_is_queued_with_no_funds_check_and_no_hold(service, db):
    _authorization(db)
    payment = _debit(service)
    stored = db["payments"].find_one({"paymentId": payment["paymentId"]})
    assert stored["status"] == "APPROVED" and stored["achDetails"]["direction"] == "DEBIT"
    assert stored["achDetails"]["transactionCode"] == "27"
    assert stored["refs"].get("fundsReservationId") is None
    names = {c["name"]: c for c in joined(db, stored)["checks"]}
    assert names["ach_debit_authorized"]["result"] == "PASS"
    assert names["funds_available"]["result"] == "SKIP"


@pytest.mark.parametrize("setup, ref, code", [
    (lambda db: None, None, "AUTHORIZATION_MISSING"),
    (lambda db: None, "AUTH-NOPE", "AUTHORIZATION_NOT_FOUND"),
    (lambda db: _authorization(db, status="REVOKED"), "AUTH-1", "AUTHORIZATION_REVOKED"),
    (lambda db: _authorization(db, receiver={"routingNumber": "111222337", "accountNumber": "0000"}),
     "AUTH-1", "AUTHORIZATION_OUT_OF_SCOPE"),
    (lambda db: _authorization(db, scope={"maxAmountCents": 100}), "AUTH-1", "AUTHORIZATION_OUT_OF_SCOPE"),
    (lambda db: _authorization(db, customerId="CUST-someone-else"), "AUTH-1", "AUTHORIZATION_NOT_OURS"),
])
def test_a_debit_without_a_covering_authorization_is_blocked_at_stage_two(service, db, setup, ref, code):
    setup(db)
    with pytest.raises(ValueError):
        _debit(service, ref=ref)
    stored = db["payments"].docs[0]
    assert stored["status"] == "REJECTED"
    failed = [c for c in joined(db, stored)["checks"] if c["name"] == "ach_debit_authorized"]
    assert failed and failed[0]["result"] == "FAIL" and failed[0].get("code") == code
    assert db["paymentExecutions"].docs[0]["status"] == ex.FAILED      # no live queue entry left


def test_a_credit_never_reads_the_authorization_collection(service, db):
    payment = _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    names = {c["name"] for c in joined(db, db["payments"].find_one({"paymentId": payment["paymentId"]}))["checks"]}
    assert "ach_debit_authorized" not in names


# --- origination and the file ----------------------------------------------------------

def test_a_debit_and_a_credit_for_the_same_company_go_in_separate_batches(service, db):
    _authorization(db)
    _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    _debit(service)
    summary = _run(service)

    raw = next(m for m in db["canonicalJsonStorage"].docs if m.get("achFileId") == summary["achFileId"])
    parsed = parse(raw["rawText"])
    assert parsed["controlDiscrepancies"] == [] and parsed["malformed"] == []
    assert sorted(b["header"]["serviceClassCode"] for b in parsed["batches"]) == ["220", "225"]
    assert sorted(db["settlementPositions"].docs, key=lambda p: p["direction"])[0]["direction"] == "CREDIT"
    assert {p["direction"] for p in db["settlementPositions"].docs} == {"CREDIT", "DEBIT"}


def test_originating_a_debit_moves_no_money(service, db):
    _authorization(db)
    before = _balance(db, DEBTOR)
    payment = _debit(service)
    _run(service)
    assert _balance(db, DEBTOR) == before and _balance(db, "ACC-CLEARING-ACH") == 0.0
    assert _state(db, payment)["status"] == "IN_PROGRESS"
    assert db["paymentExecutions"].find_one({"paymentId": payment["paymentId"]})["status"] == ex.ACKNOWLEDGED
    assert db["transactions"].docs == []


# --- settlement ------------------------------------------------------------------------

def _settle_debit(service, **over):
    return settle.run_settlement(service, window=WINDOW, settlement_date=SETTLES,
                                 direction="DEBIT", **over)


def test_a_settled_debit_credits_the_customer_once(service, db):
    _authorization(db)
    payment = _debit(service, amount=500.0)
    _run(service)
    before = _balance(db, DEBTOR)

    result = _settle_debit(service)

    assert result["outcome"] == "MATCHED" and result["settled"] == [payment["paymentId"]]
    assert _state(db, payment)["status"] == "SETTLED"
    assert _balance(db, DEBTOR) == before + 500.0
    assert _balance(db, "ACC-CLEARING-ACH") == -500.0
    (txn,) = db["transactions"].docs
    assert txn["payer"]["accountId"] == "ACC-CLEARING-ACH" and txn["payee"]["accountId"] == DEBTOR
    assert _state(db, payment)["clearing"]["settlementAccountCode"] == "1121"

    _settle_debit(service)                                                  # run twice
    assert _balance(db, DEBTOR) == before + 500.0 and len(db["transactions"].docs) == 1


def test_a_delayed_debit_window_credits_nobody(service, db):
    _authorization(db)
    payment = _debit(service)
    _run(service)
    before = _balance(db, DEBTOR)
    assert _settle_debit(service, outcome="DELAYED")["outcome"] == "DELAYED"
    assert _balance(db, DEBTOR) == before and _state(db, payment)["status"] == "IN_PROGRESS"


def test_settling_the_credit_window_does_not_touch_the_debit_window(service, db):
    _authorization(db)
    credit = _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    debit = _debit(service)
    _run(service)
    settle.run_settlement(service, window=WINDOW, settlement_date=SETTLES)       # CREDIT default
    assert _state(db, credit)["status"] == "SETTLED" and _state(db, debit)["status"] == "IN_PROGRESS"


# --- returns of a debit ----------------------------------------------------------------

operator = SimulatedFedAch()


def _return_debit(service, db, payment, code="R10"):
    return inbound.simulate_returns(service, [{"paymentId": payment["paymentId"], "code": code}], as_of=AS_OF)


@pytest.fixture
def settled_debit(service, db):
    _authorization(db)
    payment = _debit(service, amount=500.0)
    _run(service)
    _settle_debit(service)
    return payment


def test_an_unauthorized_consumer_return_marks_the_debit_returned_and_posts_nothing(service, db, settled_debit):
    balance = _balance(db, DEBTOR)
    summary = _return_debit(service, db, settled_debit)
    assert summary["returns"]["applied"] == [settled_debit["paymentId"]]
    assert _state(db, settled_debit)["status"] == "RETURNED"
    assert _state(db, settled_debit)["return"]["reasonCode"] == "R10"
    assert _balance(db, DEBTOR) == balance                                 # not yet approved


def test_a_ccd_only_code_cannot_return_a_ppd_debit(service, db, settled_debit):
    summary = _return_debit(service, db, settled_debit, code="R29")
    assert summary["returns"]["held"][0]["cause"] == "INVALID_REASON"
    assert _state(db, settled_debit)["status"] == "SETTLED"


def test_approving_the_clawback_takes_the_credit_back_and_marks_the_posting(service, db, settled_debit):
    _return_debit(service, db, settled_debit)
    balance = _balance(db, DEBTOR)
    exception_id = _exceptions(db, "ACH_ENTRY_RETURNED")[0]["exceptionId"]

    service.resolve_exception(exception_id, action="REVERSE_POSTING", note="approved")

    assert _balance(db, DEBTOR) == balance - 500.0
    assert _balance(db, "ACC-CLEARING-ACH") == 0.0
    (reversal,) = [t for t in db["transactions"].docs if t.get("reversalOf")]
    assert reversal["settlementReversed"] is True and reversal["returnedDebit"] is True
    assert reversal["settlementAccountCode"] == "1121"
    with pytest.raises(ExceptionConflict):
        service.resolve_exception(exception_id, action="REVERSE_POSTING")


def test_a_clawback_the_balance_cannot_cover_is_refused_and_stays_open(service, db, settled_debit):
    _return_debit(service, db, settled_debit)
    db["accounts"].update_one({"accountId": DEBTOR}, {"$set": {"balance.available": 100.0}})
    exception_id = _exceptions(db, "ACH_ENTRY_RETURNED")[0]["exceptionId"]

    with pytest.raises(ExceptionConflict, match="cannot cover"):
        service.resolve_exception(exception_id, action="REVERSE_POSTING")

    assert _exceptions(db, "ACH_ENTRY_RETURNED")[0]["status"] == "OPEN"
    assert [t for t in db["transactions"].docs if t.get("reversalOf")] == []


# --- a debit the operator rejects ------------------------------------------------------

def test_a_rejected_debit_moved_no_money_so_it_can_only_be_dismissed(service, db):
    _authorization(db, receiver={"routingNumber": STALE, "accountNumber": "5550101"})
    payment = _debit(service, receiver={"routingNumber": STALE})
    file_id = _run(service)["achFileId"]
    ach_rejects.deliver_reject_notices(service, file_id)
    assert _state(db, payment)["status"] == "REJECTED"
    exception_id = _exceptions(db, "ACH_ENTRY_REJECTED")[0]["exceptionId"]

    with pytest.raises(ExceptionActionNotLegal, match="nothing to reverse"):
        service.resolve_exception(exception_id, action="REVERSE_POSTING")
    resolved = service.resolve_exception(exception_id, action="DISMISS", note="no money moved")
    assert resolved["status"] == "DISMISSED"
    assert db["transactions"].docs == []
