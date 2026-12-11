"""ACH phase 6.4: an inbound entry becomes a canonical payment; its receiver account is resolved.

Accounts and customers come from the real sample seed (`backend/data/sample`), not from literals,
so the fixtures cannot invent a field the seeded documents do not have (defects 2026-09-02).
"""

import copy
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from contexts.payment_order_initiation.domain import lifecycle
from contexts.payment_rail.adapters import ach_inbound_scenarios as scenarios
from contexts.payment_rail.adapters.simulated_fedach import SimulatedFedAch
from contexts.payment_rail.application import ach_inbound_accounts as accounts
from contexts.payment_rail.domain import ach_inbound_mapping as mapping
from contexts.payment_rail.domain.nacha_parser import parse
from tests.test_payment_document_spec import (
    _KNOWN_EXTRAS, _assert_enum_values_legal, _schema)
from tests.test_payments_service import FakeCollection, FakeDb

_SAMPLE = Path(__file__).resolve().parents[2] / "data" / "sample"
NOW_ET = datetime(2026, 12, 15, 9, 30)
NOW = datetime(2026, 12, 15, 14, 30, tzinfo=timezone.utc)
OID = ObjectId("661a4e0583b3a4567890abcd")
FILE_DOC = {"achFileId": "ACHF-0001"}


def _seed(name):
    docs = json.loads((_SAMPLE / f"leafy_bank_bian.{name}.json").read_text())
    for doc in docs:
        doc.pop("_id", None)
    return docs


@pytest.fixture
def db():
    return FakeDb({
        "accounts": FakeCollection(_seed("accounts")),
        "customers": FakeCollection(_seed("customers"), key="customerId"),
        "payments": FakeCollection(key="paymentId"),
    })


def _received(entries, **delivery):
    """(parsed entry, batch) pairs of a delivered file, as the parser reads them."""
    text = SimulatedFedAch().inbound_file(
        entries, window=delivery.get("window", "SAME_DAY_1"),
        settlement_date="2026-12-15", now_et=NOW_ET).text
    parsed = parse(text)
    return [(entry, batch) for batch in parsed["batches"] for entry in batch["entries"]]


def _payment(db, entries, index=0, *, window="SAME_DAY_1", resolve=True):
    entry, batch = _received(entries)[index]
    receiver = accounts.resolve_receiver(db, entry) if resolve else None
    delivery = {"window": window, "settlementDate": "2026-12-15"}
    return mapping.build_inbound_payment(
        entry, batch, FILE_DOC, delivery, payment_oid=OID, now=NOW, receiver=receiver)


# --- receiver account resolution ---------------------------------------------------------

def test_a_current_account_resolves_as_checking_with_its_customer(db):
    entry, _ = _received(scenarios.happy_payroll())[0]               # 716974731
    found = accounts.resolve_receiver(db, entry)
    assert found["accountType"] == "CHECKING"
    assert found["account"]["accountId"] == "ACC-e0583b3f"
    assert found["customer"]["identification"]["legalName"] == "Grace Hopper"


def test_a_savings_account_resolves_as_savings(db):
    entry, _ = _received(scenarios.happy_payroll())[3]               # 212100310
    assert accounts.resolve_receiver(db, entry)["accountType"] == "SAVINGS"


def test_every_scenario_receiver_is_a_real_seeded_customer_account(db):
    everything = [*scenarios.happy_payroll(), *scenarios.ccd_debit(), *scenarios.a_c3()["debit"],
                  *scenarios.a_c3()["credit"], *scenarios.a_r3()]
    for entry in everything:
        found = accounts.resolve_receiver(db, {"dfiAccountNumber": entry.account_number})
        assert found is not None, entry.account_number
        assert found["accountType"] == ("SAVINGS" if entry.transaction_code[0] == "3"
                                        else "CHECKING")


@pytest.mark.parametrize("number", [
    "1132-ACH-CLEARING", "1131-WIRE-CLEARING", "1111-WIRE-NOSTRO", "2411-WIRE-SUSPENSE"])
def test_a_clearing_nostro_or_gl_account_never_resolves(db, number):
    assert accounts.resolve_receiver(db, {"dfiAccountNumber": number}) is None


def test_a_bank_account_with_a_numeric_account_number_still_never_resolves(db):
    for kind in ("NOSTRO", "VOSTRO", "GL_ACCOUNT"):
        db["accounts"].insert_one({"accountId": f"ACC-{kind}", "accountNumber": "555000111",
                                   "type": kind, "status": "ACTIVE"})
    assert accounts.resolve_receiver(db, {"dfiAccountNumber": "555000111"}) is None


def test_an_unknown_account_number_resolves_to_none(db):
    assert accounts.resolve_receiver(db, {"dfiAccountNumber": "000000000"}) is None


def test_a_closed_account_still_resolves_so_the_decision_can_return_it(db):
    next(a for a in db["accounts"].docs if a["accountNumber"] == "716974731")["status"] = "CLOSED"
    assert accounts.resolve_receiver(db, {"dfiAccountNumber": "716974731"})["account"][
        "status"] == "CLOSED"


# --- the payment document -------------------------------------------------------------------

def test_an_incoming_credit_puts_the_receiver_customer_in_creditor(db):
    doc = _payment(db, scenarios.happy_payroll())
    assert (doc["direction"], doc["rail"], doc["type"]) == ("INBOUND", "ACH", "CREDIT_TRANSFER")
    assert doc["achDetails"]["direction"] == "CREDIT"
    assert doc["creditor"]["accountId"] == "ACC-e0583b3f" and doc["creditor"]["name"] == "Grace Hopper"
    assert doc["debtor"]["name"] == "ABC MFG INC" and doc["debtor"]["accountId"] is None
    assert doc["customerId"] == "CUST-00528224"


def test_an_incoming_debit_puts_the_receiver_customer_in_debtor(db):
    doc = _payment(db, scenarios.ccd_debit())
    assert doc["type"] == "DIRECT_DEBIT" and doc["achDetails"]["direction"] == "DEBIT"
    assert doc["debtor"]["accountId"] == "ACC-acc10001"
    assert doc["debtor"]["name"] == "ABC Manufacturing Inc."
    assert doc["creditor"]["name"] == "NORTHWIND LTD" and doc["creditor"]["accountId"] is None
    assert doc["customerId"] == "CUST-abc10001"


def test_the_originators_bank_is_its_odfi_as_a_routing_number(db):
    doc = _payment(db, scenarios.ccd_debit())
    assert doc["creditor"]["clearingSystemMemberId"] == "223344556"
    assert doc["creditor"]["clearingSystemCode"] == "USABA"


def test_ach_details_carry_the_entry_batch_file_and_delivery(db):
    doc = _payment(db, scenarios.ccd_debit(), window="SAME_DAY_2")
    ach = doc["achDetails"]
    assert ach["secCode"] == "CCD" and ach["transactionCode"] == "27"
    assert ach["companyName"] == "NORTHWIND LTD" and ach["companyId"] == "1987654321"
    assert ach["entryDescription"] == "INV 20261"
    assert ach["originator"] == {"companyName": "NORTHWIND LTD", "companyId": "1987654321",
                                 "odfiId": "22334455", "individualName": "ABC MANUFACTURING INC"}
    assert ach["receiver"] == {"routingNumber": "876543212", "accountNumber": "310028841",
                               "accountType": "CHECKING"}
    assert ach["traceNumber"] == "223344550000001"
    assert ach["effectiveEntryDate"] == "2026-12-15"
    assert (ach["window"], ach["settlementDate"]) == ("SAME_DAY_2", "2026-12-15")
    assert ach["achFileId"] == "ACHF-0001"
    assert doc["amount"] == doc["instructedAmount"] == 4850.0 and doc["currency"] == "USD"


def test_the_idempotency_key_is_the_trace_number(db):
    doc = _payment(db, scenarios.ccd_debit())
    assert doc["idempotency"]["idempotencyKey"] == "ACH-IN-223344550000001"
    assert mapping.idempotency_key("111222330000001") == "ACH-IN-111222330000001"


@pytest.mark.parametrize("window, expected", [
    ("SAME_DAY_1", True), ("SAME_DAY_2", True), ("SAME_DAY_3", True), ("NEXT_DAY", False)])
def test_the_same_day_flag_follows_the_delivery_window(db, window, expected):
    assert _payment(db, scenarios.ccd_debit(), window=window)["achDetails"]["sameDay"] is expected


def test_an_unknown_window_is_refused(db):
    with pytest.raises(ValueError):
        _payment(db, scenarios.ccd_debit(), window="WHENEVER")


def test_an_unresolved_receiver_keeps_what_the_file_claimed(db):
    doc = _payment(db, scenarios.ccd_debit(), resolve=False)
    assert doc["debtor"]["accountId"] is None and doc["debtor"]["accountNo"] == "310028841"
    assert doc["debtor"]["name"] == "ABC MANUFACTURING INC"
    assert doc["achDetails"]["receiver"]["accountType"] is None and doc["customerId"] is None


def test_the_document_is_born_at_draft_for_the_lifecycle_to_advance(db):
    doc = _payment(db, scenarios.happy_payroll())
    assert doc["status"] == lifecycle.DRAFT and doc["lifecycle"]["currentState"] == lifecycle.DRAFT
    assert doc["paymentId"] == "PAY-7890abcd" and doc["_id"] == OID


def test_the_document_inserts_and_advances_to_received_and_a_replay_collides(db):
    db["payments"].unique_on = "idempotency.idempotencyKey"
    doc = _payment(db, scenarios.ccd_debit())
    lifecycle.insert_payment(db["payments"], doc)
    moved = lifecycle.advance(db["payments"], OID, lifecycle.RECEIVED, actor="ach-operator",
                              reason="ACH entry received", from_state=lifecycle.DRAFT)
    assert moved["status"] == lifecycle.RECEIVED
    with pytest.raises(DuplicateKeyError):
        lifecycle.insert_payment(db["payments"], {**copy.deepcopy(doc), "_id": ObjectId()})


# --- the payments schema -----------------------------------------------------------------------

_ENTRY_SETS = [("credit", scenarios.happy_payroll), ("debit", scenarios.ccd_debit)]


@pytest.mark.parametrize("name, build", _ENTRY_SETS)
@pytest.mark.parametrize("resolve", [True, False])
def test_the_document_carries_every_field_the_payments_schema_requires(db, name, build, resolve):
    """The collection validator is not applied (see `test_payment_document_spec`), so the spec's
    `required` list and enums are checked here against the built document."""
    schema = _schema()
    doc = _payment(db, build(), resolve=resolve)
    assert [key for key in schema["required"] if key not in doc] == []
    assert set(doc) - set(schema["properties"]) == _KNOWN_EXTRAS


@pytest.mark.parametrize("name, build", _ENTRY_SETS)
def test_every_enum_value_the_document_writes_is_legal(db, name, build):
    doc = _payment(db, build())
    _assert_enum_values_legal(_schema(), doc, f"inbound ACH {name}")
    assert doc["achDetails"]["secCode"] in {"PPD", "CCD"}
    assert doc["initiation"]["channel"] == "BATCH"


def test_the_ach_envelope_keeps_every_key_of_the_outbound_one(db):
    from contexts.payment_order_initiation.domain import initiation_envelope as env
    ach = _payment(db, scenarios.ccd_debit())["achDetails"]
    assert set(env.null_ach_details()) <= set(ach)
    other = _payment(db, scenarios.ccd_debit())
    assert other["wireDetails"] == env.null_wire_details()
    assert other["internalDetails"] == env.null_internal_details()
