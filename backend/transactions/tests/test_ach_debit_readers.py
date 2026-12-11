"""Review MINOR (decision 10): readers of `debtor` must not misread an ACH debit, whose debtor is
the originator and whose money flows in."""

from datetime import datetime, timezone

import pytest

from contexts.fraud_evaluation.domain import fraud_rules
from contexts.payment_order_initiation.domain import duplicate_detection
from tests.test_ach_debits import _authorization, _debit
from tests.test_ach_origination import clearing_account  # noqa: F401
from tests.test_ach_stage_four import _ach, _send
from tests.test_payments_service import DEBTOR, db, joined, service  # noqa: F401

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def wide_windows(monkeypatch):
    """The ACH fixtures pin `createdAt` to the demo clock; a wide window keeps the look-back
    independent of it."""
    monkeypatch.setenv("DUPLICATE_WINDOW_SECONDS", str(10 * 365 * 86400))
    monkeypatch.setenv("FRAUD_VELOCITY_WINDOW_SECONDS", str(10 * 365 * 86400))


def _stored(db, payment):
    return db["payments"].find_one({"paymentId": payment["paymentId"]})


def _check(db, payment, name):
    return {c["name"]: c for c in joined(db, _stored(db, payment))["checks"]}[name]


def test_a_debit_does_not_resemble_a_credit_of_the_same_amount_to_the_same_account(service, db):
    _authorization(db)
    _send(service, amount=500.0, ach=_ach(receiver={"accountNumber": "5550101"}))
    debit = _debit(service, amount=500.0)

    assert _check(db, debit, "duplicate_detection")["result"] == "PASS"
    assert [e for e in db["exceptions"].docs if e["category"] == "DUPLICATE_SIGNAL"] == []


def test_a_credit_does_not_resemble_a_debit_either(service, db):
    _authorization(db)
    _debit(service, amount=500.0)
    credit = _send(service, amount=500.0, ach=_ach(receiver={"accountNumber": "5550101"}))
    assert _check(db, credit, "duplicate_detection")["result"] == "PASS"


def test_two_identical_debits_still_resemble_each_other(service, db):
    _authorization(db)
    _debit(service, amount=500.0)
    again = _debit(service, amount=500.0)
    assert _check(db, again, "duplicate_detection")["result"] == "WARN"


def test_a_first_debit_is_not_scored_as_a_new_beneficiary(service, db):
    _authorization(db)
    debit = _debit(service, amount=500.0)
    assert "NEW_BENEFICIARY" not in _stored(db, debit)["fraud"]["rulesFired"]


def test_a_first_credit_to_a_new_receiver_still_is(service, db):
    credit = _send(service, amount=500.0, ach=_ach(receiver={"accountNumber": "5550777"}))
    assert "NEW_BENEFICIARY" in _stored(db, credit)["fraud"]["rulesFired"]


def test_assess_skips_beneficiary_and_velocity_for_a_debit():
    kwargs = dict(amount=100.0, wire_type=None, purpose_code=None, high_risk_purpose_codes=frozenset(),
                  prior_payments_to_beneficiary=0,
                  debtor_payments_in_window=fraud_rules.VELOCITY_THRESHOLD, is_external_creditor=True)
    assert {"NEW_BENEFICIARY", "VELOCITY"} <= set(fraud_rules.assess(**kwargs).rules_fired)
    assert not {"NEW_BENEFICIARY", "VELOCITY"} & set(fraud_rules.assess(**kwargs, is_ach_debit=True).rules_fired)


def test_prior_debits_count_for_neither_velocity_nor_beneficiary_history():
    velocity = fraud_rules.velocity_filter(debtor_account_id=DEBTOR, now=NOW, exclude_payment_id="X")
    history = fraud_rules.beneficiary_history_filter(
        debtor_account_id=DEBTOR, creditor_account_no="1", exclude_payment_id="X")
    assert velocity["achDetails.direction"] == {"$ne": "DEBIT"}
    assert history["achDetails.direction"] == {"$ne": "DEBIT"}


@pytest.mark.parametrize("debit, expected", [(False, {"$ne": "DEBIT"}), (True, "DEBIT")])
def test_the_duplicate_filter_matches_only_the_same_direction(debit, expected):
    flt = duplicate_detection.recent_duplicate_filter(
        debtor_account_id=DEBTOR, creditor_account_no="1", instructed_amount=1.0,
        instructed_currency="USD", now=NOW, exclude_payment_id="X", ach_debit=debit)
    assert flt["achDetails.direction"] == expected
