"""ACH phase 6.5 to 6.7: every document shape the receive and settlement code writes, checked against
the specs the fakes never apply (defects 2026-12-11: a collection validator the fakes never apply).

* `payments`: required keys, the declared-extras tripwire and the enum values, as 6.4 did, on stored
  payments in every state they reach (RECEIVED, FINAL_VALIDATED, SETTLED);
* `exceptions`: each exception document against `data/exceptions_schema.json` (required keys, enums,
  nested properties and their BSON types), for every category and cause this phase writes;
* `paymentExecutions`, `settlementPositions`, `achFiles`: no schema is authored, so the shapes are
  pinned against the outbound document's keys plus the named additions.
"""

import json
from datetime import datetime
from pathlib import Path

import pytest
from bson import ObjectId

from contexts.payment_rail.adapters import ach_inbound_scenarios as scenarios
from contexts.payment_rail.domain import ach_file_documents as files, execution_documents as ex
from contexts.payment_settlement import ach_position
from tests._ach_inbound_support import (  # noqa: F401  (db and service are fixtures)
    NOW, SETTLES, WINDOW, account, db, deliver, exceptions, execution_of, inbound_positions,
    payment_for, service, set_available,
)
from tests.test_ach_inbound_entries import credit, process, _wrong_rdfi, _denied_originator
from tests.test_ach_inbound_settlement import settle
from tests.test_payment_document_spec import _KNOWN_EXTRAS, _assert_enum_values_legal, _schema

_STUB = Path(__file__).resolve().parent.parent / "data" / "exceptions_schema.json"

_TYPES = {"string": str, "object": dict, "array": list, "bool": bool, "date": datetime,
          "double": (int, float), "int": int, "objectId": ObjectId, "null": type(None)}


def violations(schema, value, path="doc"):
    """The `$jsonSchema` rules the exceptions stub uses: required, bsonType (one or several), enum,
    properties. Not a general validator."""
    found = []
    types = schema.get("bsonType")
    if types is not None:
        types = [types] if isinstance(types, str) else types
        if not any(isinstance(value, _TYPES[t]) and not (t in ("int", "double") and isinstance(value, bool))
                   for t in types):
            return [f"{path}: {value!r} is not {types}"]
    if "enum" in schema and value not in schema["enum"]:
        found.append(f"{path}: {value!r} is not in {schema['enum']}")
    if isinstance(value, dict):
        found += [f"{path}.{key}: required" for key in schema.get("required", []) if key not in value]
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                found += violations(sub, value[key], f"{path}.{key}")
    return found


def stub_schema():
    return json.loads(_STUB.read_text())["validator"]["$jsonSchema"]


# --- payments ---------------------------------------------------------------------------------

def test_a_payment_in_every_state_it_reaches_keeps_the_payments_schema(db, service):
    schema = _schema()
    deliver(service, [credit(), credit(account_number="000000042", amount_cents=50_000)])
    settle(service)

    states = {p["status"]: p for p in db["payments"].docs}
    assert set(states) == {"SETTLED", "RECEIVED"}
    for status, payment in states.items():
        assert [key for key in schema["required"] if key not in payment] == [], status
        assert set(payment) - set(schema["properties"]) == _KNOWN_EXTRAS, status
        _assert_enum_values_legal(schema, payment, f"inbound ACH {status}")


def test_a_queued_payment_and_a_debit_keep_the_payments_schema(db, service):
    schema = _schema()
    deliver(service, scenarios.ccd_debit())
    [payment] = db["payments"].docs
    assert payment["status"] == "FINAL_VALIDATED"
    assert [key for key in schema["required"] if key not in payment] == []
    assert set(payment) - set(schema["properties"]) == _KNOWN_EXTRAS
    _assert_enum_values_legal(schema, payment, "queued inbound ACH debit")


# --- exceptions -------------------------------------------------------------------------------

def test_every_exception_this_phase_writes_satisfies_the_exceptions_schema(db, service):
    schema = stub_schema()
    # a UTA, a wrong RDFI, a closed account, a sanctions hit, a restriction
    account(db, "716974731")["status"] = "CLOSED"
    account(db, "828299311")["restrictions"] = [{"type": "CREDIT_BLOCK", "expiresAt": "2027-01-01"}]
    deliver(service, [credit(account_number="000000042"), credit(account_number="716974731"),
                      credit(account_number="828299311", amount_cents=98_050)])
    process(service, [credit(originator_odfi_id="44455566")], _wrong_rdfi, window="SAME_DAY_2")
    process(service, [credit(originator_odfi_id="22233344", account_number="514624177", transaction_code="32")],
            _denied_originator, window="SAME_DAY_3")
    # a duplicate conflict
    deliver(service, [credit(account_number="000000042", amount_cents=99)], modifier="B")
    # a funds hold at arrival, a funds hold found at settlement
    set_available(db, "989800989", 6_300.0)
    deliver(service, scenarios.a_c3()["debit"], window="SAME_DAY_1", modifier="C")
    deliver(service, scenarios.ccd_debit(), window="SAME_DAY_2", modifier="D")
    set_available(db, "310028841", 10.0)
    settle(service, "DEBIT", window="SAME_DAY_2")
    # a file whose gap the malformed entry explains
    deliver(service, [credit(originator_odfi_id="33344455"),
                      credit(originator_odfi_id="33344455", account_number="828299311",
                             amount_cents=7_700, malformed=True)], window="NEXT_DAY", modifier="E")

    docs = db["exceptions"].docs
    assert {(d["category"], d["detail"].get("cause")) for d in docs} >= {
        ("UTA", "NO_ACCOUNT"), ("ACH_INBOUND_HELD", "WRONG_RDFI"),
        ("ACH_INBOUND_HELD", "ACCOUNT_CLOSED"), ("ACH_INBOUND_HELD", "ACCOUNT_RESTRICTED"),
        ("ACH_INBOUND_HELD", "FRAUD_REVIEW"), ("ACH_INBOUND_HELD", "DUPLICATE_CONFLICT"),
        ("ACH_INBOUND_HELD", "INSUFFICIENT_FUNDS"), ("ACH_FILE_INCOMPLETE", None)}
    assert "6 post" in {d["source"]["stage"] for d in docs}
    for doc in docs:
        assert violations(schema, doc) == [], (doc["category"], doc["detail"].get("cause"))


def test_the_resolved_file_exception_still_satisfies_the_schema_after_a_retransmission(db, service):
    schema = stub_schema()
    pair = [credit(originator_odfi_id="33344455"),
            credit(originator_odfi_id="33344455", account_number="828299311", amount_cents=7_700,
                   malformed=True)]
    deliver(service, pair)
    whole = service.ach_gateway.retransmit(pair, window=WINDOW, settlement_date=SETTLES,
                                           now_et=datetime(2026, 12, 15, 9, 30))
    from contexts.payment_rail.application import ach_inbound_processing as inbound
    inbound.receive(service, whole.text, now=NOW, delivery=whole.delivery)

    [exception] = exceptions(db, "ACH_FILE_INCOMPLETE")
    assert exception["status"] == "RESOLVED" and violations(schema, exception) == []


def test_the_validator_helper_catches_a_bad_document():
    schema = stub_schema()
    bad = {"category": "NOT_A_CATEGORY", "source": {"stage": "9 nowhere", "service": "x"}}
    found = violations(schema, bad)
    assert any("category" in line for line in found) and any("source.stage" in line for line in found)
    assert any("required" in line for line in found)


# --- the other collections --------------------------------------------------------------------

def test_the_inbound_execution_keeps_every_key_of_the_outbound_entry_execution(db, service):
    deliver(service, [credit()])
    [payment] = db["payments"].docs
    outbound = ex.ach_entry_execution(payment=payment, now=NOW)
    inbound = execution_of(db, payment)
    assert set(outbound) <= set(inbound)
    assert set(inbound) - set(outbound) == {"queuedAt", "decision", "window", "settlementDate"}
    assert inbound["messageType"] == ex.ACH_ENTRY and inbound["direction"] == ex.INBOUND
    assert inbound["status"] in {ex.RECEIVED_STATUS, ex.QUEUED, ex.HELD, ex.SETTLED}


def test_a_held_and_a_settled_execution_add_only_their_named_fields(db, service):
    deliver(service, [credit(transaction_code="32"), credit(account_number="000000042")])
    settle(service)
    settled = execution_of(db, payment_for(db, "716974731"))
    held = execution_of(db, payment_for(db, "000000042"))
    base = set(ex.ach_entry_execution(payment=db["payments"].docs[0], now=NOW))
    assert set(settled) - base == {"queuedAt", "settledAt", "decision", "nocPending", "window",
                                   "settlementDate"}
    assert set(held) - base == {"heldAt", "heldCause", "decision", "window", "settlementDate"}


def test_the_inbound_position_adds_only_flow_held_amount_and_update_time(db, service):
    deliver(service, [credit()])
    settle(service)
    outbound = ach_position.net_positions(
        [{"paymentId": "P", "direction": "CREDIT", "amountCents": 1, "achFileId": "F"}],
        window=WINDOW, value_date=NOW.date(), now=NOW)[0]
    [position] = inbound_positions(db)
    assert set(outbound) <= set(position)
    added = set(position) - set(outbound)
    assert added == {"flow", "heldAmountCents", "updatedAt", "adviceRef", "adviceDueAt", "settledAt",
                     "paymentsPending"}
    assert position["flow"] == "INBOUND" and position["rail"] == "ACH" and "paymentId" not in position


def test_the_inbound_file_adds_only_its_named_fields(db, service):
    pair = [credit(originator_odfi_id="33344455"),
            credit(originator_odfi_id="33344455", account_number="828299311", amount_cents=7_700,
                   malformed=True)]
    built, _ = deliver(service, pair)
    [stored] = db["achFiles"].docs
    from contexts.payment_rail.domain.nacha_parser import parse
    baseline = files.ach_file(parsed=parse(built.text), text=built.text, direction=files.INBOUND,
                              window=None, settlement_date=None, payment_ids_by_trace={},
                              raw_file_ref=None, now=NOW)
    assert set(baseline) <= set(stored)
    assert set(stored) - set(baseline) == {"fileCreationTime", "contents", "problems"}
    assert stored["window"] == WINDOW and stored["settlementDate"] == SETTLES
    assert stored["status"] == files.RECEIVED


# --- the inbound entry queue and the position index ---------------------------------------------

def test_the_inbound_queue_has_its_own_legal_transitions_and_the_outbound_one_is_unchanged():
    now = NOW
    for current, new in ((ex.RECEIVED_STATUS, ex.QUEUED), (ex.RECEIVED_STATUS, ex.HELD),
                         (ex.QUEUED, ex.HELD), (ex.QUEUED, ex.SETTLED), (ex.HELD, ex.QUEUED)):
        assert ex.advance_ach_entry(current, new, now=now, inbound=True)["status"] == new
    for current, new in ((ex.SETTLED, ex.QUEUED), (ex.HELD, ex.SETTLED), (ex.RECEIVED_STATUS, ex.SETTLED),
                         (ex.QUEUED, ex.BATCHED)):
        with pytest.raises(ValueError):
            ex.advance_ach_entry(current, new, now=now, inbound=True)
    with pytest.raises(ValueError):                       # an outbound entry never becomes HELD
        ex.advance_ach_entry(ex.QUEUED, ex.HELD, now=now)
    assert ex.advance_ach_entry(ex.QUEUED, ex.BATCHED, now=now, trace_number="T", ach_file_id="F",
                                batch_number=1)["traceNumber"] == "T"


def test_the_inbound_advance_stamps_its_time_and_the_callers_details():
    update = ex.advance_ach_entry(ex.QUEUED, ex.HELD, now=NOW, inbound=True,
                                  details={"heldCause": "INSUFFICIENT_FUNDS"})
    assert update == {"status": "HELD", "heldAt": NOW, "heldCause": "INSUFFICIENT_FUNDS"}


def test_the_position_unique_key_includes_flow_and_is_recreated_when_the_key_changes():
    from data import ensure_indexes
    spec = next(s for s in ensure_indexes.SETTLEMENT_POSITIONS_INDEXES
                if s["name"] == "idx_settlement_position_ach_net_unique")
    assert spec["keys"] == [("flow", 1), ("window", 1), ("direction", 1), ("valueDate", 1)]
    assert spec["unique"] and spec["partialFilterExpression"] == {"rail": "ACH"}
    assert spec["recreate_if_changed"]

    class Coll:
        def __init__(self, existing):
            self.existing, self.dropped, self.created = existing, [], []

        def list_indexes(self):
            return iter(self.existing)

        def drop_index(self, name):
            self.dropped.append(name)

        def create_index(self, keys, name, **opts):
            self.created.append(name)

    class Conn:
        def __init__(self, coll):
            self.coll = coll

        def get_collection(self, db_name, name):
            return self.coll

    old = {"name": spec["name"], "partialFilterExpression": {"rail": "ACH"},
           "key": {"window": 1, "direction": 1, "valueDate": 1}}        # same filter, no `flow`
    stale = Coll([old])
    ensure_indexes._ensure(Conn(stale), "db", "settlementPositions", [spec])
    assert stale.dropped == [spec["name"]] and stale.created == [spec["name"]]

    current = Coll([{**old, "key": {"flow": 1, "window": 1, "direction": 1, "valueDate": 1}}])
    ensure_indexes._ensure(Conn(current), "db", "settlementPositions", [spec])
    assert current.dropped == [] and current.created == [spec["name"]]
