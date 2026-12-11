"""ACH document shapes (phase 3): entry executions, achFiles, raw file message, net positions."""

from datetime import date, datetime, timezone

import pytest
from contexts.payment_rail.domain import ach_file_documents as files
from contexts.payment_rail.domain import execution_documents as ex
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_settlement import ach_position
from data import ensure_indexes
from tests.test_nacha_core import SAMPLE

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)


# --- paymentExecutions: ACH entries -------------------------------------------------------

def _payment():
    return {"paymentId": "PAY-1", "rail": "ACH", "amount": 1250.5, "currency": "USD",
            "achDetails": {"secCode": "PPD", "transactionCode": "22"}}


def test_an_ach_entry_execution_is_born_queued_with_nothing_batched():
    doc = ex.ach_entry_execution(payment=_payment(), now=NOW)
    assert doc["status"] == ex.QUEUED and doc["messageType"] == ex.ACH_ENTRY
    assert doc["messageType"] != ex.PACS002                      # readers treat it as an attempt
    assert (doc["traceNumber"], doc["achFileId"], doc["batchNumber"]) == (None, None, None)
    assert (doc["secCode"], doc["transactionCode"], doc["attempt"]) == ("PPD", "22", 1)
    assert doc["paymentExecutionId"].startswith("PE")


@pytest.mark.parametrize("current, new", [
    (ex.QUEUED, ex.BATCHED), (ex.QUEUED, ex.FAILED),
    (ex.BATCHED, ex.TRANSMITTED), (ex.BATCHED, ex.FAILED),
    (ex.TRANSMITTED, ex.ACKNOWLEDGED), (ex.TRANSMITTED, ex.REJECTED),
    (ex.TRANSMITTED, ex.FAILED),
])
def test_every_legal_ach_entry_transition_is_allowed(current, new):
    assert ex.advance_ach_entry(current, new, now=NOW)["status"] == new


@pytest.mark.parametrize("current, new", [
    (ex.QUEUED, ex.TRANSMITTED), (ex.QUEUED, ex.ACKNOWLEDGED), (ex.BATCHED, ex.QUEUED),
    (ex.BATCHED, ex.ACKNOWLEDGED), (ex.ACKNOWLEDGED, ex.QUEUED), (ex.FAILED, ex.BATCHED),
    (ex.REJECTED, ex.TRANSMITTED), (ex.TRANSMITTED, ex.BATCHED),
])
def test_an_illegal_ach_entry_transition_is_refused(current, new):
    with pytest.raises(ValueError):
        ex.advance_ach_entry(current, new, now=NOW)


def test_each_transition_sets_only_the_fields_of_its_state():
    batched = ex.advance_ach_entry(ex.QUEUED, ex.BATCHED, now=NOW, trace_number="876543210000001",
                                   ach_file_id="ACHF-1", batch_number=1)
    assert batched == {"status": "BATCHED", "traceNumber": "876543210000001",
                       "achFileId": "ACHF-1", "batchNumber": 1}
    assert ex.advance_ach_entry(ex.BATCHED, ex.TRANSMITTED, now=NOW) == {
        "status": "TRANSMITTED", "submittedAt": NOW}
    ack = ex.advance_ach_entry(ex.TRANSMITTED, ex.ACKNOWLEDGED, now=NOW,
                               rail_status={"code": "ACK"})
    assert ack == {"status": "ACKNOWLEDGED", "acknowledgedAt": NOW,
                   "railStatus": {"code": "ACK"}}


# --- achFiles and the raw file message --------------------------------------------------------

def _sample_file(direction=files.OUTBOUND):
    parsed = parse(SAMPLE)
    traces = [e["traceNumber"] for b in parsed["batches"] for e in b["entries"]]
    by_trace = {t: f"PAY-{i}" for i, t in enumerate(traces, start=1)}
    doc = files.ach_file(parsed=parsed, text=SAMPLE, direction=direction, window="SAME_DAY_2",
                         settlement_date=date(2026, 12, 10), payment_ids_by_trace=by_trace,
                         raw_file_ref="PM-1", now=NOW)
    return doc, parsed, by_trace


def test_an_ach_file_carries_the_parsed_control_totals():
    doc, parsed, _ = _sample_file()
    assert doc["controls"] == {"batchCount": 2, "entryCount": 3, "blockCount": 1,
                               "entryHash": 44578921, "totalDebitCents": 485000,
                               "totalCreditCents": 223050}
    assert doc["achFileId"].startswith("ACHF") and doc["status"] == files.BUILT
    assert (doc["window"], doc["settlementDate"]) == ("SAME_DAY_2", "2026-12-10")


def test_the_batch_summaries_tie_to_the_file_controls():
    doc, _, by_trace = _sample_file()
    assert [b["secCode"] for b in doc["batches"]] == ["PPD", "CCD"]
    assert sum(b["entryCount"] for b in doc["batches"]) == doc["controls"]["entryCount"]
    assert sum(b["debitCents"] for b in doc["batches"]) == doc["controls"]["totalDebitCents"]
    assert sum(b["creditCents"] for b in doc["batches"]) == doc["controls"]["totalCreditCents"]
    assert sorted(p for b in doc["batches"] for p in b["paymentIds"]) == sorted(by_trace.values())


def test_an_unmapped_trace_contributes_no_payment_id():
    parsed = parse(SAMPLE)
    doc = files.ach_file(parsed=parsed, text=SAMPLE, direction=files.INBOUND, window="NEXT_DAY",
                         settlement_date=date(2026, 12, 11), payment_ids_by_trace={},
                         raw_file_ref=None, now=NOW)
    assert all(b["paymentIds"] == [] for b in doc["batches"])
    assert doc["status"] == files.RECEIVED                   # an inbound file starts RECEIVED


def test_the_file_hash_is_stable_and_follows_the_text():
    assert files.file_hash(SAMPLE) == files.file_hash(SAMPLE)
    assert files.file_hash(SAMPLE) != files.file_hash(SAMPLE.replace("PAYROLL", "PAYROLX", 1))
    assert _sample_file()[0]["fileHash"] == files.file_hash(SAMPLE)


@pytest.mark.parametrize("current, new, ok", [
    (files.BUILT, files.TRANSMITTED, True), (files.TRANSMITTED, files.ACKNOWLEDGED, True),
    (files.ACKNOWLEDGED, files.SETTLED, True), (files.TRANSMITTED, files.REJECTED, True),
    (files.BUILT, files.SETTLED, False), (files.SETTLED, files.BUILT, False),
    (files.REJECTED, files.TRANSMITTED, False),
])
def test_file_status_transitions(current, new, ok):
    if ok:
        assert files.advance_file(current, new, now=NOW)["status"] == new
    else:
        with pytest.raises(ValueError):
            files.advance_file(current, new, now=NOW)


def test_the_raw_file_message_stores_text_that_parses_back_to_the_same_controls():
    doc, parsed, _ = _sample_file()
    message = files.raw_file_message(text=SAMPLE, ach_file_id=doc["achFileId"],
                                     direction=files.OUTBOUND, now=NOW)
    assert message["purpose"] == files.ACH_FILE_PURPOSE and "paymentId" not in message
    assert message["paymentMessageId"].startswith("PM")
    assert parse(message["rawText"])["fileControl"] == parsed["fileControl"]
    assert message["fileHash"] == doc["fileHash"]


# --- net settlement positions ---------------------------------------------------------------------

def _entries():
    return [
        {"paymentId": "P1", "direction": "CREDIT", "amountCents": 100_000, "achFileId": "F1"},
        {"paymentId": "P2", "direction": "CREDIT", "amountCents": 23_050, "achFileId": "F1"},
        {"paymentId": "P3", "direction": "DEBIT", "amountCents": 485_000, "achFileId": "F1"},
    ]


def test_one_position_per_direction_with_integer_cent_totals():
    credit, debit = ach_position.net_positions(
        _entries(), window="SAME_DAY_2", value_date=date(2026, 12, 10), now=NOW)
    assert (credit["direction"], credit["expectedAmountCents"], credit["entryCount"]) == (
        "CREDIT", 123_050, 2)
    assert (debit["direction"], debit["expectedAmountCents"], debit["entryCount"]) == (
        "DEBIT", 485_000, 1)
    assert credit["paymentIds"] == ["P1", "P2"] and credit["achFileIds"] == ["F1"]


def test_a_net_position_has_no_payment_id_or_leg_so_it_sits_outside_the_wire_key():
    [position] = ach_position.net_positions(
        _entries()[:1], window="NEXT_DAY", value_date=date(2026, 12, 11), now=NOW)
    assert "paymentId" not in position and "leg" not in position
    assert (position["rail"], position["window"], position["valueDate"]) == (
        "ACH", "NEXT_DAY", "2026-12-11")
    assert position["outcome"] is None and position["actualAmountCents"] is None


def test_positions_for_the_same_input_have_the_same_key_and_other_windows_differ():
    def key(window):
        [p] = ach_position.net_positions(_entries()[:1], window=window,
                                         value_date=date(2026, 12, 10), now=NOW)
        return (p["rail"], p["window"], p["direction"], p["valueDate"])
    assert key("SAME_DAY_1") == key("SAME_DAY_1") and key("SAME_DAY_1") != key("SAME_DAY_2")


def test_no_entries_means_no_positions():
    assert ach_position.net_positions([], window="NEXT_DAY", value_date=date(2026, 12, 11),
                                      now=NOW) == []


# --- indexes ------------------------------------------------------------------------------------------

def _spec(specs, name):
    return next(s for s in specs if s["name"] == name)


def test_the_trace_number_key_is_unique_and_partial_on_a_string():
    spec = _spec(ensure_indexes.PAYMENT_EXECUTIONS_INDEXES,
                 "idx_payment_execution_trace_number_unique")
    assert spec["unique"] and spec["partialFilterExpression"] == {"traceNumber": {"$type": "string"}}


def test_the_ach_net_position_key_is_partial_on_the_rail_and_the_wire_key_is_untouched():
    net = _spec(ensure_indexes.SETTLEMENT_POSITIONS_INDEXES, "idx_settlement_position_ach_net_unique")
    assert net["partialFilterExpression"] == {"rail": "ACH"} and net["unique"]
    wire = _spec(ensure_indexes.SETTLEMENT_POSITIONS_INDEXES,
                 "idx_settlement_position_payment_leg_unique")
    assert wire["keys"] == [("paymentId", 1), ("leg", 1)]


def test_ach_files_are_registered_with_unique_id_and_file_hash():
    names = {s["name"]: s for s in ensure_indexes.ACH_FILES_INDEXES}
    assert names["idx_ach_file_id_unique"]["unique"] and names["idx_ach_file_hash_unique"]["unique"]


def test_the_inbound_file_hash_key_is_partial_on_direction_and_recreated_on_change():
    spec = _spec(ensure_indexes.ACH_FILES_INDEXES, "idx_ach_file_hash_unique")
    assert spec["partialFilterExpression"] == {"direction": "INBOUND", "fileHash": {"$type": "string"}}
    assert spec["recreate_if_changed"]


def test_the_ach_files_collection_is_registered(monkeypatch):
    seen = []
    monkeypatch.setattr(ensure_indexes, "_ensure",
                        lambda conn, db_name, coll, specs: seen.append(coll) or [])
    monkeypatch.setattr(ensure_indexes, "_ensure_payment_events", lambda *a, **kw: [])
    ensure_indexes.ensure_transactions_indexes(None, "db")
    assert "achFiles" in seen


def test_no_ach_index_repeats_a_key_pattern_on_its_collection():
    for specs in (ensure_indexes.ACH_FILES_INDEXES, ensure_indexes.SETTLEMENT_POSITIONS_INDEXES,
                  ensure_indexes.PAYMENT_EXECUTIONS_INDEXES):
        keys = [tuple(s["keys"]) for s in specs]
        assert len(keys) == len(set(keys))


# --- phase 4.0: what the PDF's stage 1 execution record lists ---------------------------------

def test_an_entry_execution_carries_receiver_date_authorization_and_approval_state():
    payment = {**_payment(), "amount": 1250.5, "achDetails": {
        "secCode": "PPD", "transactionCode": "22", "effectiveEntryDate": "2026-12-11",
        "authorizationRef": "AUTH-1",
        "receiver": {"routingNumber": "111222337", "accountNumber": "123456789",
                     "accountType": "CHECKING", "name": "JANE DOE"}}}
    doc = ex.ach_entry_execution(payment=payment, now=NOW)
    assert doc["amountCents"] == 125050
    assert doc["effectiveEntryDate"] == "2026-12-11" and doc["authorizationRef"] == "AUTH-1"
    assert doc["receiver"] == {"routingNumber": "111222337", "accountType": "CHECKING",
                               "name": "JANE DOE"}          # the account number stays on the payment
    assert doc["approvalState"] == ex.APPROVAL_PENDING


def test_batching_restamps_the_approval_state_from_the_payment():
    batched = ex.advance_ach_entry(ex.QUEUED, ex.BATCHED, now=NOW, trace_number="1", ach_file_id="F",
                                   batch_number=1, approval_state=ex.APPROVAL_APPROVED)
    assert batched["approvalState"] == "APPROVED"
    assert "approvalState" not in ex.advance_ach_entry(ex.BATCHED, ex.TRANSMITTED, now=NOW)


def test_the_raw_file_message_stores_the_parsed_json_beside_the_text():
    parsed = parse(SAMPLE)
    msg = files.raw_file_message(text=SAMPLE, ach_file_id="ACHF-1", direction=files.OUTBOUND,
                                 now=NOW, parsed=parsed)
    assert msg["rawText"] == SAMPLE and msg["parsed"] == parsed
    assert parse(msg["rawText"]) == msg["parsed"]
