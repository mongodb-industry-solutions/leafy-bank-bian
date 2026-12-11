"""Phase 6.1: `customer_credited` decides which way `reverse_posting` takes the money, so an incoming
ACH credit and an outgoing ACH debit are clawed back from the customer, and an incoming ACH debit
(the customer was debited) is restored like any other debit. The ledger keeps a copy."""

import ast
import copy
import itertools
import pathlib
from datetime import datetime, timezone

import pytest

from process import compensation
from process.exceptions import ExceptionConflict
from tests.test_ach_origination import _CLEARING_ACH
from tests.test_payments_service import DEBTOR, db  # noqa: F401 - fixture used by name
from tests.test_stage_nine import _collections_from

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
CLEARING = "ACC-CLEARING-ACH"
_LEDGER_WORKER = pathlib.Path(__file__).resolve().parents[2] / "ledger/workers/settlement_worker.py"


def _payment(direction, ach_direction, rail="ACH"):
    payment = {"paymentId": "PAY-x", "rail": rail, "direction": direction}
    if ach_direction:
        payment["achDetails"] = {"direction": ach_direction}
    return payment


def _ledger_copy():
    """The ledger's `customer_credited`, compiled from its source: the services do not import each other."""
    tree = ast.parse(_LEDGER_WORKER.read_text())
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "customer_credited")
    scope = {}
    exec(compile(ast.Module([func], []), str(_LEDGER_WORKER), "exec"), scope)
    return scope["customer_credited"]


COMBINATIONS = [
    ("OUTBOUND", "CREDIT", False),   # outgoing credit: the customer is debited
    ("OUTBOUND", "DEBIT", True),     # outgoing debit: the customer is credited
    ("INBOUND", "CREDIT", True),     # incoming credit
    ("INBOUND", "DEBIT", False),     # incoming debit: the customer is debited
]


@pytest.mark.parametrize("direction, ach_direction, expected", COMBINATIONS)
def test_customer_credited_for_each_direction_and_ach_direction(direction, ach_direction, expected):
    assert compensation.customer_credited(_payment(direction, ach_direction)) is expected


def test_wires_follow_the_payment_direction_only():
    assert compensation.customer_credited(_payment("INBOUND", None, rail="WIRE")) is True
    assert compensation.customer_credited(_payment("OUTBOUND", None, rail="WIRE")) is False


def test_the_two_services_copies_agree():
    ledger = _ledger_copy()
    for direction, ach_direction, rail in itertools.product(
            ("INBOUND", "OUTBOUND", None), ("CREDIT", "DEBIT", None), ("ACH", "WIRE")):
        payment = _payment(direction, ach_direction, rail)
        assert ledger(payment) is compensation.customer_credited(payment), payment


def _seed(db, *, customer_is_payee, payment):
    db["accounts"].docs.append(copy.deepcopy(_CLEARING_ACH))
    payer, payee = (CLEARING, DEBTOR) if customer_is_payee else (DEBTOR, CLEARING)
    db["transactions"].docs.append({
        "txnId": "TXN-orig", "paymentId": payment["paymentId"], "amount": 500.0, "currency": "USD",
        "payer": {"accountId": payer}, "payee": {"accountId": payee}, "rail": "ACH"})
    payment["clearing"] = {"settlementAccountCode": "1121"}
    return _collections_from(db)


def _balance(db, account_id):
    return db["accounts"].find_one({"accountId": account_id})["balance"]["current"]


def test_reverse_posting_takes_back_an_incoming_credit_with_the_guarded_balance(db):  # noqa: F811
    payment = _payment("INBOUND", "CREDIT")
    colls = _seed(db, customer_is_payee=True, payment=payment)
    before = _balance(db, DEBTOR)

    posted = compensation.reverse_posting(colls, payment, session=None, now=NOW)

    assert _balance(db, DEBTOR) == before - 500.0 and _balance(db, CLEARING) == 500.0
    assert posted.reversal["settlementReversed"] is True and posted.reversal["returnedDebit"] is True


def test_reverse_posting_refuses_to_overdraw_for_an_incoming_credit(db):  # noqa: F811
    payment = _payment("INBOUND", "CREDIT")
    colls = _seed(db, customer_is_payee=True, payment=payment)
    db["accounts"].update_one({"accountId": DEBTOR}, {"$set": {"balance.available": 100.0}})

    with pytest.raises(ExceptionConflict, match="cannot cover"):
        compensation.reverse_posting(colls, payment, session=None, now=NOW)


def test_reverse_posting_credits_the_customer_back_for_an_incoming_debit(db):  # noqa: F811
    payment = _payment("INBOUND", "DEBIT")
    colls = _seed(db, customer_is_payee=False, payment=payment)
    before = _balance(db, DEBTOR)

    posted = compensation.reverse_posting(colls, payment, session=None, now=NOW)

    assert _balance(db, DEBTOR) == before + 500.0 and _balance(db, CLEARING) == -500.0
    assert posted.reversal["settlementReversed"] is True
    assert "returnedDebit" not in posted.reversal
