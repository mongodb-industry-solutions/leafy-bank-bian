"""ACH phase 6.9: Leafy sends a C05 NOC for an entry it applied with the wrong transaction code.

The fakes apply no validator and one-field unique indexes only, so the new shapes (the `nacha.noc`
execution, the `ach_noc_sent` check, the OUTBOUND `achFiles` kind NOC) are checked by hand here and the
one-NOC-per-trace guard is tested through the explicit key check plus a simulated race.
"""

from datetime import date

import pytest

from contexts.payment_rail.application import ach_rdfi_noc as noc
from contexts.payment_rail.domain import ach_file_documents as files, execution_documents as ex
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.ports.ach_gateway import AchGatewayUnavailable
from tests._ach_inbound_support import (  # noqa: F401  (db and service are fixtures)
    NOW, SETTLES, account, check_results, db, deliver, execution_of, payment_for, service, states,
)
from tests.test_ach_inbound_settlement import balance, credit, settle
from tests.test_ach_rdfi_returns import LEAFY_PREFIX

SAVINGS = "212100310"


def savings_credit(**over):
    """A 22 (checking credit) to a savings account: decision-table row 8."""
    return credit(account_number=SAVINGS, amount_cents=40_000, **over)


def noc_executions(db):
    return [e for e in db["paymentExecutions"].docs if e["messageType"] == "nacha.noc"]


def noc_files(db):
    return [f for f in db["achFiles"].docs if f.get("kind") == "NOC"]


def posted_with_wrong_code(db, service):
    deliver(service, [savings_credit()])
    settle(service)
    return payment_for(db, SAVINGS)


def test_a_22_to_a_savings_account_posts_and_sends_c05_with_corrected_code_32(db, service):
    before = balance(db, SAVINGS)["available"]
    payment = posted_with_wrong_code(db, service)

    assert payment["lifecycle"]["currentState"] == "SETTLED"
    assert balance(db, SAVINGS)["available"] == before + 400.0           # the entry posted normally
    [sent] = noc_executions(db)
    assert sent["changeCode"] == "C05" and sent["correctedData"] == {"transactionCode": "32"}
    assert sent["direction"] == "OUTBOUND" and sent["status"] == "ACKNOWLEDGED"
    assert sent["amountCents"] == 0 and sent["paymentId"] == payment["paymentId"]
    assert sent["inboundKey"] == f"RDFI-NOC-{payment['achDetails']['traceNumber']}"
    assert sent["originalPaymentExecutionId"] == execution_of(db, payment)["paymentExecutionId"]


def test_the_noc_file_is_stored_leafy_sent_and_parses_back_to_the_original_trace(db, service):
    payment = posted_with_wrong_code(db, service)
    original = payment["achDetails"]["traceNumber"]

    [doc] = noc_files(db)
    assert doc["direction"] == "OUTBOUND" and doc["status"] == "ACKNOWLEDGED"
    assert doc["immediateOrigin"] == "876543212"
    [raw] = [m for m in db["canonicalJsonStorage"].docs if m["achFileId"] == doc["achFileId"]]
    assert raw["purpose"] == files.ACH_NOC_FILE_OUT_PURPOSE and raw["direction"] == "OUTBOUND"

    parsed = parse(raw["rawText"])
    assert parsed == raw["parsed"] and parsed["controlDiscrepancies"] == [] and parsed["malformed"] == []
    [batch] = parsed["batches"]
    [entry] = batch["entries"]
    [addenda] = entry["addenda"]
    assert batch["header"]["odfiIdentification"] == LEAFY_PREFIX
    assert entry["amountCents"] == 0 and entry["receivingDfiId"] == original[:8]
    assert addenda["addendaTypeCode"] == "98" and addenda["changeCode"] == "C05"
    assert addenda["originalTraceNumber"] == original
    assert addenda["originalReceivingDfiId"] == LEAFY_PREFIX
    assert addenda["correctedData"].strip() == "32"
    [sent] = noc_executions(db)
    assert sent["traceNumber"] == entry["traceNumber"] and sent["achFileId"] == doc["achFileId"]


def test_the_noc_trace_is_leafy_prefixed_and_unique(db, service):
    payment = posted_with_wrong_code(db, service)
    [sent] = noc_executions(db)
    traces = [e["traceNumber"] for e in db["paymentExecutions"].docs if e.get("traceNumber")]

    assert sent["traceNumber"].startswith(LEAFY_PREFIX) and len(sent["traceNumber"]) == 15
    assert sent["traceNumber"] != payment["achDetails"]["traceNumber"]
    assert len(traces) == len(set(traces))


def test_the_check_carries_the_noc_deadlines(db, service):
    payment = posted_with_wrong_code(db, service)
    [sent] = noc_executions(db)

    assert check_results(db, payment)["ach_noc_sent"] == "PASS"
    detail = next(c["detail"] for c in db["paymentEvents"].docs
                  if c["paymentId"] == payment["paymentId"] and c.get("name") == "ach_noc_sent")
    assert sent["noticeToOriginatorBy"] in detail and sent["originatorUpdateBy"] in detail
    assert date.fromisoformat(sent["noticeToOriginatorBy"]) > date.fromisoformat(SETTLES)
    assert "C05" in detail and "32" in detail


def test_a_noc_never_changes_the_payment_status_or_amount(db, service):
    deliver(service, [savings_credit()])
    payment = payment_for(db, SAVINGS)
    amount = payment["amount"]
    settle(service)

    payment = payment_for(db, SAVINGS)
    assert states(db, payment)[-3:] == ["ACCEPTED", "IN_PROGRESS", "SETTLED"]   # nothing after SETTLED
    assert payment["lifecycle"]["currentState"] == "SETTLED" and payment["amount"] == amount
    assert not any(k in payment for k in ("return", "returned"))


def test_a_settlement_rerun_and_a_second_delivery_send_no_second_noc(db, service):
    payment = posted_with_wrong_code(db, service)
    payments_before = len(db["payments"].docs)

    settle(service)                                              # re-run of a settled window
    deliver(service, [savings_credit()], modifier="B")           # the same entry delivered again
    settle(service)

    assert len(noc_executions(db)) == 1 and len(noc_files(db)) == 1
    assert len(db["payments"].docs) == payments_before
    assert sum(1 for c in db["paymentEvents"].docs if c["paymentId"] == payment["paymentId"]
               and c.get("name") == "ach_noc_sent") == 1


def test_a_matching_transaction_code_sends_no_noc(db, service):
    deliver(service, [credit()])                                 # 22 to a checking account
    settle(service)

    assert noc_executions(db) == [] and noc_files(db) == []


def test_a_noc_failure_leaves_the_entry_posted_records_the_failure_and_a_rerun_retries(db, service, monkeypatch):
    def refuse(*args, **kwargs):
        raise AchGatewayUnavailable("operator down")
    monkeypatch.setattr(service.ach_gateway, "rdfi_noc_file", refuse)
    before = balance(db, SAVINGS)["available"]

    deliver(service, [savings_credit()])
    summary = settle(service)

    payment = payment_for(db, SAVINGS)
    assert summary["settled"] == [payment["paymentId"]] and summary["failed"] == []
    assert payment["lifecycle"]["currentState"] == "SETTLED"
    assert balance(db, SAVINGS)["available"] == before + 400.0
    assert noc_executions(db) == [] and noc_files(db) == []
    assert check_results(db, payment)["ach_noc_sent"] == "FAIL"
    assert noc.pending_noc(db, execution_of(db, payment))

    monkeypatch.undo()
    settle(service)                                              # the retry

    assert len(noc_executions(db)) == 1 and balance(db, SAVINGS)["available"] == before + 400.0
    assert not noc.pending_noc(db, execution_of(db, payment))


def test_a_race_lost_on_the_unique_key_sends_nothing_and_raises_nothing(db, service, monkeypatch):
    payment = posted_with_wrong_code(db, service)
    execution = execution_of(db, payment)
    files_before, checks_before = len(noc_files(db)), len(db["paymentEvents"].docs)
    # Another run recorded the NOC between this run's key check and its insert: the check sees
    # nothing, the unique index on the key refuses the insert (the fake enforces one field).
    monkeypatch.setattr(noc.ach_entry_store, "find_by_inbound_key", lambda *a, **k: None)
    db["paymentExecutions"].unique_on = "inboundKey"

    assert noc.send_noc(service, payment, execution, now=NOW) is None

    assert len(noc_executions(db)) == 1
    assert len(db["paymentEvents"].docs) == checks_before          # no second check, no FAIL check
    assert len(noc_files(db)) == files_before                      # the transaction rolled back


def test_the_noc_execution_has_the_keys_the_builders_define(db, service):
    posted_with_wrong_code(db, service)
    [sent] = noc_executions(db)

    assert ex.rdfi_noc_key("111222330000001") == "RDFI-NOC-111222330000001"
    assert {"paymentExecutionId", "paymentId", "rail", "messageType", "direction", "status",
            "originalTraceNumber", "traceNumber", "inboundKey", "changeCode", "correctedData",
            "achFileId", "noticeToOriginatorBy", "originatorUpdateBy", "createdAt"} <= set(sent)
