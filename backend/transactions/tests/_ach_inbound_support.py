"""Shared fixtures for the ACH phase 6 receive and settlement tests.

The database is the REAL sample seed (accounts, customers, the ACH clearing account), not literals,
so a fixture cannot invent a field the seeded documents lack (defects 2026-09-02). The fakes apply no
validator, one-field unique indexes only and no isolation: tests that depend on those say so, and
`tests/test_ach_inbound_documents.py` checks every written shape against the specs by hand.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from contexts.payment_rail.application import ach_inbound_processing as inbound
from services.payments_service import PaymentsService
from tests.test_payments_service import FakeCollection, FakeConnection, FakeDb

_SAMPLE = Path(__file__).resolve().parents[2] / "data" / "sample"
NOW_ET = datetime(2026, 12, 15, 9, 30)
NOW = datetime(2026, 12, 15, 14, 30, tzinfo=timezone.utc)
SETTLES = "2026-12-15"            # a Tuesday
WINDOW = "SAME_DAY_1"


def seed(name):
    docs = json.loads((_SAMPLE / f"leafy_bank_bian.{name}.json").read_text())
    for doc in docs:
        doc.pop("_id", None)
    return docs


def make_db():
    db = FakeDb({
        "accounts": FakeCollection(seed("accounts")),
        "customers": FakeCollection(seed("customers"), key="customerId"),
        "payments": FakeCollection(key="paymentId"),
    })
    db["payments"].unique_on = "idempotency.idempotencyKey"       # idx_idempotency_key_unique
    db["paymentExecutions"].unique_on = "traceNumber"             # idx_payment_execution_trace_number_unique
    db["transactions"].unique_on = "settlementCreditOf"           # idx_txn_settlement_credit_of_unique
    return db


class _Session:
    def with_transaction(self, callback):
        return callback(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FastClient:
    def start_session(self):
        return _Session()


def without_rollback(db):
    """The fake snapshots every collection at each transaction; a 412-entry file makes that
    quadratic (17 s). Tests of that size drop the snapshot, so they prove counts and totals, not
    rollback (the small tests prove rollback)."""
    db.client = _FastClient()
    return db


@pytest.fixture
def db():
    return make_db()


@pytest.fixture
def service(db):
    return PaymentsService(FakeConnection(db), "leafy_bank_bian", payment_limit_usd=50_000.0)


def account(db, number):
    return next(a for a in db["accounts"].docs if a["accountNumber"] == number)


def set_available(db, number, dollars):
    balance = account(db, number)["balance"]
    balance["available"] = balance["current"] = balance["ledger"] = dollars


def deliver(service, entries, *, window=WINDOW, settles=SETTLES, modifier="A", now=NOW):
    """The operator builds a payment file and the service receives it with its envelope."""
    built = service.ach_gateway.inbound_file(
        entries, window=window, settlement_date=settles, now_et=NOW_ET, file_id_modifier=modifier)
    return built, inbound.receive(service, built.text, now=now, delivery=built.delivery)


def payments(db):
    return db["payments"].docs


def payment_for(db, account_number):
    return next(p for p in db["payments"].docs
                if p["achDetails"]["receiver"]["accountNumber"] == account_number)


def execution_of(db, payment):
    return next(e for e in db["paymentExecutions"].docs if e["paymentId"] == payment["paymentId"])


def exceptions(db, category=None):
    return [e for e in db["exceptions"].docs if category is None or e["category"] == category]


def states(db, payment):
    """The payment's lifecycle events, in order."""
    events = sorted((e for e in db["paymentEvents"].docs
                     if e["paymentId"] == payment["paymentId"] and e["kind"] == "EVENT"),
                    key=lambda e: e["seq"])
    return [e["state"] for e in events]


def check_results(db, payment):
    """`{check name: result}` of the payment's recorded checks."""
    return {c["name"]: c["result"] for c in db["paymentEvents"].docs
            if c["paymentId"] == payment["paymentId"] and c["kind"] == "CHECK"}


def inbound_positions(db):
    return [p for p in db["settlementPositions"].docs if p.get("flow") == "INBOUND"]
