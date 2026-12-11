import ast
import pathlib
from datetime import datetime, timezone

import pytest

from contexts.payment_rail.application import ach_entry_store as store
from contexts.payment_rail.domain import execution_documents as ex
from tests.test_payments_service import FakeCollection, FakeDb

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
_APP = pathlib.Path(__file__).resolve().parents[1] / "contexts/payment_rail/application"


def _db(status=ex.QUEUED):
    doc = ex.ach_entry_execution(payment={"paymentId": "PAY-1", "rail": "ACH", "amount": 10.0,
                                          "achDetails": {}}, now=NOW)
    doc["status"] = status
    return FakeDb({ex.PAYMENT_EXECUTIONS: FakeCollection([doc], key="paymentId")})


def test_advance_moves_the_entry_and_only_the_named_fields():
    db = _db()
    assert store.advance(db, "PAY-1", ex.QUEUED, ex.BATCHED, now=NOW, trace_number="T",
                         ach_file_id="F", batch_number=2, approval_state=ex.APPROVAL_APPROVED)
    entry = store.find(db, "PAY-1")
    assert (entry["status"], entry["traceNumber"], entry["batchNumber"]) == ("BATCHED", "T", 2)
    assert entry["approvalState"] == "APPROVED"


def test_a_second_run_that_lost_the_race_changes_nothing():
    db = _db()
    assert store.advance(db, "PAY-1", ex.QUEUED, ex.BATCHED, now=NOW, trace_number="T1")
    assert not store.advance(db, "PAY-1", ex.QUEUED, ex.BATCHED, now=NOW, trace_number="T2")
    assert store.find(db, "PAY-1")["traceNumber"] == "T1"


def test_an_illegal_transition_raises_before_any_write():
    db = _db()
    with pytest.raises(ValueError):
        store.advance(db, "PAY-1", ex.QUEUED, ex.ACKNOWLEDGED, now=NOW)
    assert store.find(db, "PAY-1")["status"] == ex.QUEUED


def test_find_by_trace_is_outbound_unless_asked_and_skips_a_colliding_inbound_entry():
    out = ex.ach_entry_execution(payment={"paymentId": "PAY-OUT", "rail": "ACH", "amount": 1.0,
                                          "achDetails": {}}, now=NOW)
    inbound = {**out, "paymentId": "PAY-IN", "direction": ex.INBOUND}
    out["traceNumber"] = inbound["traceNumber"] = "021000020000001"
    only_inbound = FakeDb({ex.PAYMENT_EXECUTIONS: FakeCollection([inbound], key="paymentId")})
    assert store.find_by_trace(only_inbound, "021000020000001") is None
    assert store.find_by_trace(only_inbound, "021000020000001",
                               direction=ex.INBOUND)["paymentId"] == "PAY-IN"
    both = FakeDb({ex.PAYMENT_EXECUTIONS: FakeCollection([inbound, out], key="paymentId")})
    assert store.find_by_trace(both, "021000020000001")["paymentId"] == "PAY-OUT"


def test_the_store_has_exactly_one_update_site_and_nothing_replaces_or_deletes():
    source = (_APP / "ach_entry_store.py").read_text()
    assert source.count(".update_one(") == 1
    called = {n.func.attr for n in ast.walk(ast.parse(source))
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert not called & {"replace_one", "delete_one", "delete_many", "update_many",
                         "find_one_and_replace", "find_one_and_delete", "find_one_and_update"}


def test_no_other_ach_module_updates_an_execution_directly():
    for path in _APP.glob("ach_*.py"):
        if path.name in ("ach_entry_store.py", "ach_trace_sequence.py"):
            continue
        assert "PAYMENT_EXECUTIONS" not in path.read_text() or ".update_one(" not in path.read_text(), path.name
