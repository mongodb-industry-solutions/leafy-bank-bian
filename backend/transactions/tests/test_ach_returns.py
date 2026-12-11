"""ACH phase 5.5: returns of settled entries are matched by trace number and recorded once."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from contexts.payment_rail.adapters.simulated_fedach import SimulatedFedAch
from contexts.payment_rail.application import ach_inbound_files as inbound, ach_returns
from contexts.payment_rail.domain import execution_documents as ex
from contexts.payment_rail.ports.ach_gateway import AchReturnItem
from contexts.payment_settlement import ach_settlement as settle
from tests.test_ach_origination import (  # noqa: F401
    SETTLES, WINDOW, _balance, _run, clearing_account,
)
from tests.test_ach_stage_four import _ach, _send
from tests.test_payments_service import DEBTOR, db, joined, service  # noqa: F401

ET = ZoneInfo("America/New_York")
NEXT_BANKING_DAY = datetime(2026, 12, 11, 6, 0)        # settled Thu 12-10; Fri is within one day
TOO_LATE = datetime(2026, 12, 15, 6, 0)
RECEIVED_AT = datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc)
operator = SimulatedFedAch()


def _item(db, payment, code="R03", *, cents=None, **over):
    entry = db["paymentExecutions"].find_one({"paymentId": payment["paymentId"]})
    stored = db["payments"].find_one({"paymentId": payment["paymentId"]})
    ach = stored["achDetails"]
    base = dict(
        original_trace_number=entry["traceNumber"], return_code=code,
        amount_cents=cents if cents is not None else entry["amountCents"],
        original_transaction_code=entry["transactionCode"], sec_code=entry["secCode"],
        receiving_routing_number=ach["receiver"]["routingNumber"],
        account_number=ach["receiver"]["accountNumber"], individual_name=ach["receiver"].get("name") or "",
        company_name=ach.get("companyName") or "", company_id=ach["companyId"])
    return AchReturnItem(**{**base, **over})


def _deliver(service, items, *, at=NEXT_BANKING_DAY):
    text = operator.return_file(items, now_et=at)
    stored = inbound.store_inbound_file(service, text, now=RECEIVED_AT)
    summary = ach_returns.process_returns(service, stored["file"], stored["parsed"], now=RECEIVED_AT)
    return stored, summary


@pytest.fixture
def settled(service, db):
    payment = _send(service, amount=1400.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    _run(service)
    settle.run_settlement(service, window=WINDOW, settlement_date=SETTLES)
    return payment


def _state(db, payment):
    return db["payments"].find_one({"paymentId": payment["paymentId"]})


def _exceptions(db, category):
    return [e for e in db["exceptions"].docs if e["category"] == category]


def test_a_settled_credit_returned_as_r03_is_recorded_and_nothing_is_posted(service, db, settled):
    balance_before = _balance(db, DEBTOR)
    txns_before = len(db["transactions"].docs)
    stored, summary = _deliver(service, [_item(db, settled)])

    assert summary["returns"] == 1 and summary["applied"] == [settled["paymentId"]]
    payment = _state(db, settled)
    assert payment["status"] == "RETURNED"
    assert payment["return"]["reasonCode"] == "R03" and payment["return"]["initiator"] == "RDFI"
    assert "paymentId" not in payment["return"]                     # ACH has no return payment

    (record,) = [e for e in db["paymentExecutions"].docs if e["messageType"] == ex.ACH_RETURN]
    entry = next(e for e in db["paymentExecutions"].docs if e["messageType"] == ex.ACH_ENTRY)
    assert record["originalPaymentExecutionId"] == entry["paymentExecutionId"]
    assert record["originalTraceNumber"] == entry["traceNumber"] and record["achFileId"] == stored["file"]["achFileId"]
    assert record["inboundKey"] == f"{entry['traceNumber']}:R03" and record["returnDate"] == "2026-12-11"
    assert entry["status"] == ex.ACKNOWLEDGED                       # the original is never overwritten

    assert _balance(db, DEBTOR) == balance_before and len(db["transactions"].docs) == txns_before
    (exc,) = _exceptions(db, "ACH_ENTRY_RETURNED")
    assert exc["paymentId"] == settled["paymentId"] and exc["status"] == "OPEN"
    assert exc["detail"]["returnCode"] == "R03" and exc["detail"]["originalTraceNumber"] == entry["traceNumber"]
    names = {c["name"] for c in joined(db, payment)["checks"]}
    assert {"ach_return_recorded", "customer_notified"} <= names


def test_a_return_that_names_no_entry_of_ours_is_an_orphan_and_touches_nothing(service, db, settled):
    orphan = _item(db, settled, original_trace_number="999999990000042", cents=140_000)
    _, summary = _deliver(service, [orphan])

    assert summary["applied"] == [] and summary["held"][0]["cause"] == "ORPHAN"
    assert _state(db, settled)["status"] == "SETTLED"
    (exc,) = _exceptions(db, "ACH_RETURN_EXCEPTION")
    assert exc["detail"]["cause"] == "ORPHAN" and exc["paymentId"].startswith("ACHRET-")
    assert exc["subjectRef"]["kind"] == "ACH_RETURN_ITEM"
    assert exc["subjectRef"]["traceNumber"] == "999999990000042"
    assert [e for e in db["paymentExecutions"].docs if e["messageType"] == ex.ACH_RETURN] == []


def test_the_second_return_of_an_entry_is_a_duplicate_and_adds_nothing(service, db, settled):
    _deliver(service, [_item(db, settled)])
    _, again = _deliver(service, [_item(db, settled)], at=datetime(2026, 12, 11, 7, 0))   # a different file

    assert again["held"][0]["cause"] == "DUPLICATE"
    assert len([e for e in db["paymentExecutions"].docs if e["messageType"] == ex.ACH_RETURN]) == 1
    assert [e["detail"]["cause"] for e in _exceptions(db, "ACH_RETURN_EXCEPTION")] == ["DUPLICATE"]


def test_running_the_same_file_again_applies_nothing_and_opens_nothing(service, db, settled):
    stored, _ = _deliver(service, [_item(db, settled)])
    rerun = ach_returns.process_returns(service, stored["file"], stored["parsed"], now=RECEIVED_AT)

    assert rerun["alreadyApplied"] == [settled["paymentId"]] and rerun["held"] == []
    assert _exceptions(db, "ACH_RETURN_EXCEPTION") == []


def test_the_same_bytes_delivered_twice_are_one_file(service, db, settled):
    text = operator.return_file([_item(db, settled)], now_et=NEXT_BANKING_DAY)
    first = inbound.store_inbound_file(service, text, now=RECEIVED_AT)
    second = inbound.store_inbound_file(service, text, now=RECEIVED_AT)
    assert first["duplicate"] is False and second["duplicate"] is True


def test_an_r_code_that_cannot_return_a_credit_is_held(service, db, settled):
    _, summary = _deliver(service, [_item(db, settled, code="R01")])
    assert summary["held"][0]["cause"] == "INVALID_REASON"
    assert _state(db, settled)["status"] == "SETTLED"


def test_a_return_for_a_different_amount_is_held(service, db, settled):
    _, summary = _deliver(service, [_item(db, settled, cents=100)])
    assert summary["held"][0]["cause"] == "AMOUNT_MISMATCH"
    assert _state(db, settled)["status"] == "SETTLED"


def test_an_entry_that_has_not_settled_cannot_be_returned(service, db):
    payment = _send(service, amount=1400.0, ach=_ach(receiver={"accountNumber": "5550001"}))
    _run(service)                                                    # originated, not settled
    _, summary = _deliver(service, [_item(db, payment)])
    assert summary["held"][0]["cause"] == "NOT_SETTLED"
    assert _state(db, payment)["status"] == "IN_PROGRESS"


def test_a_return_after_its_deadline_is_held_not_applied(service, db, settled):
    _, summary = _deliver(service, [_item(db, settled)], at=TOO_LATE)
    assert summary["held"][0]["cause"] == "OUTSIDE_WINDOW"
    assert _state(db, settled)["status"] == "SETTLED"
    assert "after its deadline 2026-12-11" in _exceptions(db, "ACH_RETURN_EXCEPTION")[0]["detail"]["discrepancyReason"]


def test_a_return_on_a_reconciled_entry_is_recorded_too(service, db, settled):
    db["payments"].update_one(
        {"paymentId": settled["paymentId"]},
        {"$set": {"status": "RECONCILED", "lifecycle.currentState": "RECONCILED"}})
    _, summary = _deliver(service, [_item(db, settled)])
    assert summary["applied"] == [settled["paymentId"]]


def test_a_file_that_does_not_tie_out_applies_no_return(service, db, settled):
    lines = operator.return_file([_item(db, settled)], now_et=NEXT_BANKING_DAY).splitlines()
    control = next(i for i, l in enumerate(lines) if l.startswith("9") and l != "9" * 94)
    lines[control] = lines[control][:21] + "0000000001" + lines[control][31:]
    stored = inbound.store_inbound_file(service, "\n".join(lines) + "\n", now=RECEIVED_AT)
    assert stored["file"]["status"] == "REJECTED"
    assert _state(db, settled)["status"] == "SETTLED"


def test_the_unique_index_decides_a_race_the_pre_check_missed(service, db, settled, monkeypatch):
    db["paymentExecutions"].unique_on = "inboundKey"                 # mirrors idx_payment_execution_inbound_key_unique
    _deliver(service, [_item(db, settled)])
    db["payments"].update_one({"paymentId": settled["paymentId"]},
                              {"$set": {"status": "SETTLED", "lifecycle.currentState": "SETTLED"}})
    monkeypatch.setattr(ach_returns, "_recorded_return", lambda *a: None)     # the pre-check saw nothing

    _, summary = _deliver(service, [_item(db, settled)], at=datetime(2026, 12, 11, 7, 0))

    assert summary["held"][0]["cause"] == "DUPLICATE"
    assert len([e for e in db["paymentExecutions"].docs if e["messageType"] == ex.ACH_RETURN]) == 1


# --- 5.6: the approved reversal ------------------------------------------------------------

def test_approving_the_reversal_restores_the_customer_and_marks_the_posting_settlement_reversed(
        service, db, settled):
    _deliver(service, [_item(db, settled)])
    before = _balance(db, DEBTOR)
    exception_id = _exceptions(db, "ACH_ENTRY_RETURNED")[0]["exceptionId"]

    resolved = service.resolve_exception(exception_id, action="REVERSE_POSTING", note="approved")

    assert resolved["status"] == "RESOLVED" and resolved["resolution"]["action"] == "REVERSE_POSTING"
    assert _balance(db, DEBTOR) == before + 1400.0
    assert _balance(db, "ACC-CLEARING-ACH") == 0.0
    (reversal,) = [t for t in db["transactions"].docs if t.get("reversalOf")]
    assert reversal["paymentId"] == settled["paymentId"]
    assert reversal["settlementReversed"] is True and reversal["settlementAccountCode"] == "1121"
    assert _state(db, settled)["status"] == "RETURNED"              # the status was already set


def test_a_reject_before_settlement_is_not_marked_settlement_reversed(service, db):
    from contexts.payment_rail.application import ach_rejects
    from tests.test_ach_rejects import STALE
    _send(service, amount=300.0, ach=_ach(receiver={"accountNumber": "5550002", "routingNumber": STALE}))
    ach_rejects.deliver_reject_notices(service, _run(service)["achFileId"])
    service.resolve_exception(db["exceptions"].docs[0]["exceptionId"], action="REVERSE_POSTING")
    (reversal,) = [t for t in db["transactions"].docs if t.get("reversalOf")]
    assert "settlementReversed" not in reversal


def test_a_second_approval_is_a_conflict_and_posts_nothing(service, db, settled):
    from process.exceptions import ExceptionConflict
    _deliver(service, [_item(db, settled)])
    exception_id = _exceptions(db, "ACH_ENTRY_RETURNED")[0]["exceptionId"]
    service.resolve_exception(exception_id, action="REVERSE_POSTING")
    before = _balance(db, DEBTOR)
    with pytest.raises(ExceptionConflict):
        service.resolve_exception(exception_id, action="REVERSE_POSTING")
    assert _balance(db, DEBTOR) == before


def test_an_exception_that_holds_an_unappliable_return_can_only_be_dismissed(service, db, settled):
    from process.exceptions import ExceptionActionNotLegal
    _deliver(service, [_item(db, settled, original_trace_number="999999990000042")])
    exception_id = _exceptions(db, "ACH_RETURN_EXCEPTION")[0]["exceptionId"]
    with pytest.raises(ExceptionActionNotLegal):
        service.resolve_exception(exception_id, action="REVERSE_POSTING")
    resolved = service.resolve_exception(exception_id, action="DISMISS", note="no such entry")
    assert resolved["status"] == "DISMISSED" and resolved["resolution"]["action"] == "DISMISS"


# --- review B2: a second held item for one payment is recorded, not swallowed ----------

def _held_exceptions(db):
    return _exceptions(db, "ACH_RETURN_EXCEPTION")


def _hold_checks(db, payment):
    return [c for c in joined(db, _state(db, payment))["checks"] if c["name"] == "ach_return_held"]


def test_two_different_held_returns_for_one_payment_are_both_recorded(service, db, settled):
    first_file, _ = _deliver(service, [_item(db, settled, cents=100)])
    second_file, _ = _deliver(service, [_item(db, settled, cents=200)], at=datetime(2026, 12, 11, 7, 0))

    (exc,) = _held_exceptions(db)
    items = exc["detail"]["items"]
    assert [i["achFileId"] for i in items] == [first_file["file"]["achFileId"], second_file["file"]["achFileId"]]
    assert {i["cause"] for i in items} == {"AMOUNT_MISMATCH"}
    assert all(i["returnCode"] == "R03" and i["at"] for i in items)
    assert len(_hold_checks(db, settled)) == 2


def test_the_same_held_item_delivered_again_is_appended_once(service, db, settled):
    stored, _ = _deliver(service, [_item(db, settled, cents=100)])
    ach_returns.process_returns(service, stored["file"], stored["parsed"], now=RECEIVED_AT)

    (exc,) = _held_exceptions(db)
    assert len(exc["detail"]["items"]) == 1


def test_a_first_hold_still_carries_the_existing_top_level_detail(service, db, settled):
    _deliver(service, [_item(db, settled, cents=100)])
    (exc,) = _held_exceptions(db)
    assert exc["detail"]["cause"] == "AMOUNT_MISMATCH" and exc["detail"]["returnCode"] == "R03"
    assert len(exc["detail"]["items"]) == 1


def test_each_orphan_is_still_its_own_exception(service, db, settled):
    _deliver(service, [_item(db, settled, original_trace_number="999999990000042", cents=140_000)])
    _deliver(service, [_item(db, settled, original_trace_number="999999990000043", cents=140_000)],
             at=datetime(2026, 12, 11, 7, 0))
    assert len(_held_exceptions(db)) == 2


def test_the_two_exception_schema_twins_are_identical_and_declare_items():
    import json
    import pathlib
    base = pathlib.Path(__file__).resolve().parents[2]
    transactions = (base / "transactions/data/exceptions_schema.json").read_bytes()
    assert transactions == (base / "ledger/data/exceptions_schema.json").read_bytes()
    detail = json.loads(transactions)["validator"]["$jsonSchema"]["properties"]["detail"]
    assert "items" in detail["properties"]
