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
    ({"today": date(2027, 1, 1)}, "AUTHORIZATION_EXPIRED"),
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


# --- review A1: the credit and the SETTLED claim are one transaction -------------------

from pymongo.errors import DuplicateKeyError  # noqa: E402

from workers import ach_window_worker  # noqa: E402


def _debit_position(db):
    return next(p for p in db["settlementPositions"].docs if p["direction"] == "DEBIT")


@pytest.fixture
def queued_debit(service, db):
    _authorization(db)
    payment = _debit(service, amount=500.0)
    _run(service)
    stored = db["payments"].find_one({"paymentId": payment["paymentId"]})
    return payment, stored


def _settle_one(service, db, payment_doc):
    return settle._settle_one(service, _debit_position(db), payment_doc, AS_OF, "ADV-1")


def test_a_stale_read_of_an_already_settled_debit_credits_nobody_twice(service, db, queued_debit):
    payment, stale = queued_debit
    before = _balance(db, DEBTOR)
    _settle_debit(service)

    assert _settle_one(service, db, stale) is False

    assert _balance(db, DEBTOR) == before + 500.0 and len(db["transactions"].docs) == 1


def test_a_debit_rejected_between_the_read_and_the_claim_is_never_credited(service, db, queued_debit):
    payment, stale = queued_debit
    before = _balance(db, DEBTOR)
    db["payments"].update_one({"paymentId": payment["paymentId"]},
                              {"$set": {"lifecycle.currentState": "REJECTED", "status": "REJECTED"}})

    assert _settle_one(service, db, stale) is False

    assert _balance(db, DEBTOR) == before and db["transactions"].docs == []
    assert _state(db, payment)["status"] == "REJECTED"


def test_a_credit_that_fails_rolls_the_settled_claim_back(service, db, queued_debit, monkeypatch):
    payment, stale = queued_debit
    before = _balance(db, DEBTOR)
    monkeypatch.setattr(db["accounts"], "find_one_and_update", lambda *a, **k: None)

    with pytest.raises(ValueError):
        _settle_one(service, db, stale)

    assert _state(db, payment)["status"] == "IN_PROGRESS"
    assert _balance(db, DEBTOR) == before and _balance(db, "ACC-CLEARING-ACH") == 0.0
    assert db["transactions"].docs == []


def test_a_duplicate_credit_at_the_server_is_a_quiet_skip_that_leaves_one_credit(service, db, queued_debit, monkeypatch):
    payment, stale = queued_debit
    before = _balance(db, DEBTOR)

    def lost_race(*a, **k):
        raise DuplicateKeyError("dup settlementCreditOf")
    monkeypatch.setattr(db["transactions"], "insert_one", lost_race)

    assert _settle_one(service, db, stale) is False

    assert _state(db, payment)["status"] == "IN_PROGRESS" and _balance(db, DEBTOR) == before


def test_a_half_finished_credit_is_completed_without_crediting_again(service, db, queued_debit):
    payment, stale = queued_debit
    before = _balance(db, DEBTOR)
    db["transactions"].docs.append({"txnId": "TXN-OLD", "paymentId": payment["paymentId"],
                                    "settlementCreditOf": payment["paymentId"]})

    assert _settle_one(service, db, stale) is True

    assert _state(db, payment)["status"] == "SETTLED"
    assert _balance(db, DEBTOR) == before and len(db["transactions"].docs) == 1


def test_the_credit_stamps_the_payment_it_belongs_to(service, db, queued_debit):
    payment, _ = queued_debit
    _settle_debit(service)
    assert db["transactions"].docs[0]["settlementCreditOf"] == payment["paymentId"]


def test_the_settlement_credit_index_is_declared_unique_and_partial():
    from data.ensure_indexes import TRANSACTIONS_INDEXES
    index = next(i for i in TRANSACTIONS_INDEXES if i["name"] == "idx_txn_settlement_credit_of_unique")
    assert index["unique"] is True
    assert index["partialFilterExpression"] == {"settlementCreditOf": {"$type": "string"}}


# --- review A2: one bad payment must not strand the window -----------------------------

def _three_debits(service, db):
    _authorization(db)
    payments = [_debit(service, amount=a) for a in (100.0, 200.0, 300.0)]
    _run(service)
    return payments


def _fail_for(monkeypatch, payment_id):
    real = settle._apply_debit_credit

    def flaky(db, payment, *a, **k):
        if payment["paymentId"] == payment_id:
            raise ValueError("The ACH clearing account is missing")
        return real(db, payment, *a, **k)
    monkeypatch.setattr(settle, "_apply_debit_credit", flaky)
    return real


def test_one_failing_debit_does_not_strand_the_others_and_is_reported(service, db, monkeypatch):
    first, second, third = _three_debits(service, db)
    before = _balance(db, DEBTOR)
    _fail_for(monkeypatch, second["paymentId"])

    result = _settle_debit(service)

    assert result["settled"] == [first["paymentId"], third["paymentId"]]
    assert [f["paymentId"] for f in result["failed"]] == [second["paymentId"]]
    assert _state(db, second)["status"] == "IN_PROGRESS"
    assert _balance(db, DEBTOR) == before + 400.0
    assert _debit_position(db)["paymentsPending"] is True


def test_the_worker_retries_a_position_whose_payments_are_pending(service, db, monkeypatch):
    first, second, third = _three_debits(service, db)
    before = _balance(db, DEBTOR)
    with monkeypatch.context() as patch:
        _fail_for(patch, second["paymentId"])
        _settle_debit(service)

    cycle = ach_window_worker.run_cycle(service, now=AS_OF)

    assert [s["settled"] for s in cycle["settlements"]] == [[second["paymentId"]]]
    assert _state(db, second)["status"] == "SETTLED"
    assert _balance(db, DEBTOR) == before + 600.0 and len(db["transactions"].docs) == 3
    assert _debit_position(db)["paymentsPending"] is False


def test_a_complete_window_clears_the_pending_flag_and_the_worker_leaves_it_alone(service, db):
    _three_debits(service, db)
    _settle_debit(service)
    assert _debit_position(db)["paymentsPending"] is False
    assert ach_window_worker.run_cycle(service, now=AS_OF)["settlements"] == []


# --- review C1: a NOC-corrected receiver keeps its debit authorization -----------------

def _correct_receiver(db, account="9990101"):
    from contexts.payment_rail.application import ach_receiver_profiles as profiles
    db["achReceiverProfiles"].docs.append({
        "_id": "p1", "receiverProfileId": "RCV-1", "customerId": _customer(db),
        "key": profiles.key_for(_customer(db), "111222337", "5550101"),
        "original": {"routingNumber": "111222337", "accountNumber": "5550101", "accountType": "CHECKING"},
        "corrected": {"routingNumber": "111222337", "accountNumber": account},
        "changeCode": "C01", "nocId": "NOC-1", "version": 1})


def test_a_debit_to_a_noc_corrected_receiver_passes_with_the_original_authorization(service, db):
    _authorization(db)                                          # written for account 5550101
    _correct_receiver(db)

    payment = _debit(service)                                   # supplied as entered: 5550101

    stored = db["payments"].find_one({"paymentId": payment["paymentId"]})
    assert stored["status"] == "APPROVED"
    assert stored["achDetails"]["receiver"]["accountNumber"] == "9990101"       # goes out corrected
    check = {c["name"]: c for c in joined(db, stored)["checks"]}["ach_debit_authorized"]
    assert check["result"] == "PASS" and "original" in check["detail"]


def test_a_corrected_receiver_does_not_widen_an_authorization_for_another_account(service, db):
    _authorization(db, receiver={"routingNumber": "111222337", "accountNumber": "0000",
                                 "accountType": "CHECKING"})
    _correct_receiver(db)
    with pytest.raises(ValueError):
        _debit(service)
    assert db["payments"].docs[0]["status"] == "REJECTED"


def test_the_pure_check_accepts_the_original_receiver_and_still_compares_account_type():
    held = {"routingNumber": "111222337", "accountNumber": "55", "accountType": "CHECKING"}
    corrected = {"routingNumber": "111222337", "accountNumber": "99", "accountType": "CHECKING"}
    assert _check(receiver=corrected, original_receiver=held) is None
    assert _check(receiver=corrected).code == "AUTHORIZATION_OUT_OF_SCOPE"
    savings = {**held, "accountType": "SAVINGS"}
    record = {"authorizationId": "A", "customerId": "C1", "status": "ACTIVE", "secCode": "PPD",
              "receiver": held, "scope": {"maxAmountCents": 1000}, "evidence": {"type": "WRITTEN"}}
    assert _check(record=record, receiver=savings).code == "AUTHORIZATION_OUT_OF_SCOPE"


# --- review MINOR: authorization lifecycle ---------------------------------------------

def test_an_expired_status_and_a_lapsed_window_are_told_apart_from_revoked():
    expired = {"authorizationId": "A", "customerId": "C1", "status": "EXPIRED"}
    assert _check(record=expired).code == "AUTHORIZATION_EXPIRED"
    revoked = {"authorizationId": "A", "customerId": "C1", "status": "REVOKED"}
    assert _check(record=revoked).code == "AUTHORIZATION_REVOKED"


@pytest.mark.parametrize("scope", [{"validFrom": "soon"}, {"validTo": "2026-13-45"}])
def test_a_malformed_validity_date_is_a_refusal_not_a_crash(scope):
    record = {"authorizationId": "A", "customerId": "C1", "status": "ACTIVE", "secCode": "PPD",
              "receiver": {"routingNumber": "111222337", "accountNumber": "55"},
              "scope": {"maxAmountCents": 1000, **scope}, "evidence": {"type": "WRITTEN"}}
    issue = _check(record=record)
    assert issue is not None and issue.code == "AUTHORIZATION_INVALID"


def test_the_validity_window_is_tested_against_the_entry_date_not_today(service, db):
    _authorization(db, scope={"maxAmountCents": 500_000, "validFrom": "2026-01-01",
                              "validTo": "2026-12-20"})
    with pytest.raises(ValueError):
        _debit(service, effectiveEntryDate="2026-12-30")
    failed = [c for c in joined(db, db["payments"].docs[0])["checks"] if c["name"] == "ach_debit_authorized"]
    assert failed[0]["result"] == "FAIL" and failed[0].get("code") == "AUTHORIZATION_EXPIRED"


def test_an_authorization_revoked_after_queueing_blocks_origination(service, db):
    _authorization(db)
    credit = _send(service, amount=250.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    debit = _debit(service, amount=500.0)
    db["achAuthorizations"].update_one({"authorizationId": "AUTH-1"}, {"$set": {"status": "REVOKED"}})

    summary = _run(service)

    assert summary["entries"] == 1 and summary["originated"] == 1                  # only the credit
    assert [w["paymentId"] for w in summary["withdrawn"]] == [debit["paymentId"]]
    assert summary["withdrawn"][0]["code"] == "AUTHORIZATION_REVOKED"
    assert _state(db, debit)["status"] == "REJECTED" and _state(db, credit)["status"] == "IN_PROGRESS"
    assert db["paymentExecutions"].find_one({"paymentId": debit["paymentId"]})["status"] == ex.FAILED
    held = [c for c in joined(db, _state(db, debit))["checks"] if c["name"] == "ach_debit_authorized"]
    assert held[-1]["result"] == "FAIL" and held[-1].get("code") == "AUTHORIZATION_REVOKED"
    assert db["transactions"].docs == [] or all(t.get("paymentId") != debit["paymentId"] for t in db["transactions"].docs)


def test_a_still_valid_authorization_originates_as_before(service, db):
    _authorization(db)
    debit = _debit(service, amount=500.0)
    summary = _run(service)
    assert summary["originated"] == 1 and summary["withdrawn"] == []
    assert _state(db, debit)["status"] == "IN_PROGRESS"


# --- 5.14 finding: the reversal copies the principal, including the unique settlement stamp ---------

def test_the_clawback_works_under_the_unique_settlement_credit_index(service, db, settled_debit):
    """The reversal document is a copy of the principal. It must not inherit `settlementCreditOf`,
    or `idx_txn_settlement_credit_of_unique` rejects it (reported as 'a reversal already exists')."""
    db["transactions"].unique_on = "settlementCreditOf"              # mirrors the real index
    _return_debit(service, db, settled_debit)
    balance = _balance(db, DEBTOR)
    exception_id = _exceptions(db, "ACH_ENTRY_RETURNED")[0]["exceptionId"]

    service.resolve_exception(exception_id, action="REVERSE_POSTING", note="approved")

    assert _balance(db, DEBTOR) == balance - 500.0
    (reversal,) = [t for t in db["transactions"].docs if t.get("reversalOf")]
    assert "settlementCreditOf" not in reversal
    assert [t["settlementCreditOf"] for t in db["transactions"].docs if "settlementCreditOf" in t] == [
        settled_debit["paymentId"]]
