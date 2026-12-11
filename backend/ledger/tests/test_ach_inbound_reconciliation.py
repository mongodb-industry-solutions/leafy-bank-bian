"""ACH phase 6.11: reconciliation of entries Leafy receives as RDFI (entry, window and file level).

Fakes only: they apply no validator and no unique index, so every shape below is hand-checked
against the writers in transactions (`ach_inbound_entries`, `ach_inbound_settlement`, `ach_rdfi_returns`).
"""

from datetime import datetime, timezone

from services import ach_reconciliation as ach
from services.reconciliation_service import (
    CLOSED_RETURNED, DISCREPANT, LEG_MATCH, LEG_MISMATCH, LEG_NOT_APPLICABLE, LEG_PENDING,
    PENDING, RECONCILED, compute_reconciliation, reconcile_settled_payments,
)
from tests._fakedb import FakeConnection

_NOW = datetime(2026, 12, 11, 18, 0, tzinfo=timezone.utc)
PAY, OTHER, SP = "PAY-IN-1", "PAY-IN-2", "SP-IN-1"
TRACE = "091000010000001"
F1, F2 = "ACHF-IN-1", "ACHF-IN-2"


def _payment(pid=PAY, *, state="SETTLED", direction="CREDIT", cents=25000):
    return {"paymentId": pid, "rail": "ACH", "direction": "INBOUND", "amount": cents / 100,
            "currency": "USD", "lifecycle": {"currentState": state},
            "achDetails": {"direction": direction, "traceNumber": TRACE}, "refs": {}}


def _entry(pid=PAY, *, status="SETTLED", cents=25000, file_id=F1, trace=TRACE):
    return {"paymentExecutionId": f"PE-{pid}", "paymentId": pid, "messageType": "nacha.entry",
            "direction": "INBOUND", "status": status, "amountCents": cents, "traceNumber": trace,
            "achFileId": file_id}


def _noc(pid=PAY):
    """What Leafy sends after posting a C05 entry: zero dollars, OUTBOUND, its own trace."""
    return {"paymentExecutionId": f"PE-N-{pid}", "paymentId": pid, "messageType": "nacha.noc",
            "direction": "OUTBOUND", "status": "ACKNOWLEDGED", "amountCents": 0,
            "traceNumber": "091000019999999", "achFileId": "ACHF-NOC"}


def _sent_return(pid=PAY, cents=25000, status="ACKNOWLEDGED"):
    return {"paymentExecutionId": f"PE-R-{pid}", "paymentId": pid, "messageType": "nacha.return",
            "direction": "OUTBOUND", "status": status, "originalTraceNumber": TRACE,
            "returnReasonCode": "R10", "amountCents": cents}


def _ev(key, debit, credit, cents=25000, status="POSTED"):
    return {"eventId": f"LE-{key}", "idempotencyKey": key, "postingStatus": status,
            "debitLeg": {"glAccountCode": debit, "amount": cents},
            "creditLeg": {"glAccountCode": credit, "amount": cents}}


def _credit_events(pid=PAY):
    return [_ev(pid, "1132", "2111"), _ev(f"{pid}-SETTLEMENT", "1121", "1132")]


def _debit_events(pid=PAY):
    return [_ev(pid, "2111", "1132"), _ev(f"{pid}-SETTLEMENT", "1132", "1121")]


def _position(*, ids=(PAY,), expected=25000, actual=25000, status="SETTLED", outcome="MATCHED",
              direction="CREDIT"):
    return {"settlementPositionId": SP, "rail": "ACH", "flow": "INBOUND", "window": "SAME_DAY_1",
            "direction": direction, "valueDate": "2026-12-11", "paymentIds": list(ids),
            "expectedAmountCents": expected, "actualAmountCents": actual,
            "settlementStatus": status, "outcome": outcome}


def _settled(direction="CREDIT"):
    c = FakeConnection()
    c.seed("payments", [_payment(direction=direction)])
    c.seed("paymentExecutions", [_entry(), _noc()])
    c.seed("settlementPositions", [_position(direction=direction)])
    c.seed("ledgerEvents", _credit_events() if direction == "CREDIT" else _debit_events())
    return c


# --- ENTRY ---------------------------------------------------------------------

def test_a_posted_incoming_credit_matches_all_three_legs():
    check = compute_reconciliation(PAY, _settled(), "db")
    assert [leg.result for leg in check.legs] == [LEG_MATCH] * 3
    assert check.overall == RECONCILED and check.settlement_position_id == SP


def test_a_posted_incoming_debit_matches_all_three_legs_with_clearing_netting_to_zero():
    check = compute_reconciliation(PAY, _settled("DEBIT"), "db")
    assert [leg.result for leg in check.legs] == [LEG_MATCH] * 3 and check.overall == RECONCILED
    assert "1132" in check.legs[2].detail


def test_the_outbound_noc_execution_is_never_read_as_the_entry():
    c = _settled()
    c.collections["paymentExecutions"].docs.reverse()               # the NOC comes first
    assert compute_reconciliation(PAY, c, "db").legs[0].result == LEG_MATCH


def test_an_entry_execution_that_is_not_settled_while_the_payment_is_settled_is_a_discrepancy():
    c = _settled()
    c.collections["paymentExecutions"].docs[0]["status"] = "QUEUED"
    check = compute_reconciliation(PAY, c, "db")
    assert check.legs[0].result == LEG_MISMATCH and check.overall == DISCREPANT


def test_an_inbound_position_that_is_not_settled_leaves_the_entry_pending_awaiting_advice():
    c = _settled()
    c.collections["settlementPositions"].docs[0].update(settlementStatus="PENDING", outcome="DELAYED")
    leg = compute_reconciliation(PAY, c, "db").legs[1]
    assert leg.result == LEG_PENDING and leg.reason == ach.REASON_AWAITING_ADVICE


def test_clearing_that_does_not_net_to_zero_is_a_discrepancy():
    c = _settled()
    c.collections["ledgerEvents"].docs[1]["creditLeg"]["amount"] = 20000      # settlement releases less
    assert compute_reconciliation(PAY, c, "db").legs[2].result == LEG_MISMATCH


def _returned_posted(*, direction="CREDIT", reversal=True):
    c = FakeConnection()
    c.seed("payments", [_payment(state="RETURNED", direction=direction)])
    c.seed("paymentExecutions", [_entry(), _sent_return()])
    c.seed("settlementPositions", [_position(direction=direction)])
    events = _credit_events() if direction == "CREDIT" else _debit_events()
    rev = (_ev(f"{PAY}-REV", "2111", "1121") if direction == "CREDIT"
           else _ev(f"{PAY}-REV", "1121", "2111"))
    c.seed("ledgerEvents", events + ([rev] if reversal else []))
    return c


def test_a_returned_posted_credit_closes_when_the_reversal_nets_everything_to_zero():
    check = compute_reconciliation(PAY, _returned_posted(), "db")
    assert [leg.result for leg in check.legs] == [LEG_MATCH] * 3 and check.overall == CLOSED_RETURNED
    assert "customer account 2111" in check.legs[2].detail


def test_a_returned_posted_debit_closes_when_the_reversal_nets_everything_to_zero():
    check = compute_reconciliation(PAY, _returned_posted(direction="DEBIT"), "db")
    assert [leg.result for leg in check.legs] == [LEG_MATCH] * 3 and check.overall == CLOSED_RETURNED


def test_a_returned_posted_entry_waits_for_the_reversal_event_without_awaiting_approval():
    leg = compute_reconciliation(PAY, _returned_posted(reversal=False), "db").legs[2]
    assert leg.result == LEG_PENDING and leg.reason is None and "awaiting CDC" in leg.detail


def test_a_reversal_that_leaves_the_customer_unrestored_is_a_discrepancy():
    c = _returned_posted()
    c.collections["ledgerEvents"].docs[2]["debitLeg"]["amount"] = 20000
    c.collections["ledgerEvents"].docs[2]["creditLeg"]["amount"] = 20000
    check = compute_reconciliation(PAY, c, "db")
    assert check.legs[2].result == LEG_MISMATCH and check.overall == DISCREPANT


def _returned_unposted(*, held_cause=None, status="HELD"):
    c = FakeConnection()
    c.seed("payments", [_payment(state="RETURNED", direction="DEBIT")])
    c.seed("paymentExecutions", [_entry(status=status), _sent_return()])
    c.seed("settlementPositions", [_position(direction="DEBIT")])
    c.seed("ledgerEvents", [])
    c.seed("exceptions", [{"paymentId": PAY, "category": "ACH_INBOUND_HELD", "status": "RESOLVED",
                           "detail": {"cause": held_cause}}] if held_cause else [])
    return c


def test_a_held_then_returned_entry_never_posted_so_legs_two_and_three_are_not_applicable():
    check = compute_reconciliation(PAY, _returned_unposted(held_cause="INSUFFICIENT_FUNDS"), "db")
    assert [leg.result for leg in check.legs] == [LEG_MATCH, LEG_NOT_APPLICABLE, LEG_NOT_APPLICABLE]
    assert "INSUFFICIENT_FUNDS" in check.legs[1].detail and check.overall == CLOSED_RETURNED


def test_a_queued_entry_returned_before_it_posted_says_so():
    check = compute_reconciliation(PAY, _returned_unposted(status="QUEUED"), "db")
    assert check.overall == CLOSED_RETURNED and "before it posted" in check.legs[2].detail


def test_a_return_that_does_not_match_the_entry_is_a_discrepancy():
    c = _returned_unposted(held_cause="INSUFFICIENT_FUNDS")
    c.collections["paymentExecutions"].docs[1]["amountCents"] = 100
    assert compute_reconciliation(PAY, c, "db").overall == DISCREPANT


def test_a_returned_inbound_payment_without_a_return_record_is_a_discrepancy():
    c = _returned_unposted(held_cause="INSUFFICIENT_FUNDS")
    del c.collections["paymentExecutions"].docs[1]
    assert compute_reconciliation(PAY, c, "db").legs[0].result == LEG_MISMATCH


def test_the_sweep_closes_a_returned_inbound_entry_and_reconciles_a_posted_one():
    c = _returned_unposted(held_cause="INSUFFICIENT_FUNDS")
    c.collections["payments"].docs.append({**_payment(OTHER), "lifecycle": {"currentState": "SETTLED"}})
    c.collections["paymentExecutions"].docs.append(_entry(OTHER, trace="091000010000002"))
    c.collections["settlementPositions"].docs[0]["paymentIds"].append(OTHER)
    c.collections["ledgerEvents"].docs.extend(_credit_events(OTHER))
    result = reconcile_settled_payments(c, "db", now=_NOW)
    assert result["closedReturned"] == 1 and result["reconciled"] == 1


# --- WINDOW --------------------------------------------------------------------

def _window(*, held=0, returned=0, settled=25000, expected=None, actual=None, extra_status=None):
    """One settled entry plus a held and a returned-before-posting one."""
    c = FakeConnection()
    ids, executions, payments, events = [PAY], [_entry(cents=settled)], [_payment(cents=settled)], \
        [_ev(f"{PAY}-SETTLEMENT", "1121", "1132", settled)]
    if held:
        ids.append("PAY-H")
        executions.append(_entry("PAY-H", status=extra_status or "HELD", cents=held, trace="T-H"))
        payments.append(_payment("PAY-H", state="FINAL_VALIDATED", cents=held))
    if returned:
        ids.append("PAY-R")
        executions.append(_entry("PAY-R", status="HELD", cents=returned, trace="T-R"))
        payments.append(_payment("PAY-R", state="RETURNED", cents=returned))
        executions.append(_sent_return("PAY-R", returned))
    total = settled + held + returned
    c.seed("payments", payments)
    c.seed("paymentExecutions", executions)
    c.seed("settlementPositions", [_position(
        ids=ids, expected=expected if expected is not None else total,
        actual=actual if actual is not None else total)])
    c.seed("ledgerEvents", events)
    return c


def _check(c):
    return ach.compute_window(c.collections["settlementPositions"].docs[0], c, "db")


def test_an_inbound_window_with_every_entry_posted_reconciles_with_no_gap():
    got = _check(_window())
    assert got["overallResult"] == RECONCILED and got["explainedGapCents"] == 0
    assert got["unexplainedCents"] == 0 and got["flow"] == "INBOUND"


def test_a_window_with_a_returned_debit_explains_the_gap():
    got = _check(_window(returned=980000))
    assert got["overallResult"] == RECONCILED
    assert got["returnedAmountCents"] == 980000 and got["explainedGapCents"] == 980000
    assert got["unexplainedCents"] == 0 and "returned before posting" in got["legs"][1].detail


def test_a_window_with_a_held_entry_explains_the_gap_from_the_executions_not_the_position_counter():
    c = _window(held=30000)
    c.collections["settlementPositions"].docs[0]["heldAmountCents"] = 0      # a retry's `$inc` drifted
    got = _check(c)
    assert got["overallResult"] == RECONCILED and got["heldAmountCents"] == 30000


def test_an_inbound_position_is_not_read_as_an_outbound_one():
    c = _window(held=30000)
    got = ach.compute_window(c.collections["settlementPositions"].docs[0], c, "db")
    assert got["rejectedAmountCents"] == 0 and got["legs"][0].left_amount == 55000


def test_an_unexplained_shortfall_in_the_advice_is_discrepant_and_never_a_fee():
    got = _check(_window(actual=24000, expected=25000))
    assert got["overallResult"] == DISCREPANT and got["unexplainedCents"] == 1000
    assert "Not attributed to any fee" in got["legs"][0].detail


def test_a_queued_entry_a_rerun_has_not_posted_yet_leaves_the_window_pending():
    got = _check(_window(held=30000, extra_status="QUEUED"))
    assert got["overallResult"] == PENDING and got["legs"][1].result == LEG_PENDING


def test_a_posting_that_is_not_in_the_ledger_is_a_discrepancy():
    c = _window()
    c.collections["ledgerEvents"].docs[0]["debitLeg"]["amount"] = 20000
    got = _check(c)
    assert got["overallResult"] == DISCREPANT and got["unexplainedCents"] == 5000


def test_the_sweep_refreshes_a_reconciled_window_whose_held_entry_later_posted():
    c = _window(held=30000)
    first = ach.reconcile_ach_windows(c, "db", now=_NOW)
    c.collections["paymentExecutions"].docs[1]["status"] = "SETTLED"          # the retry posted it
    c.collections["ledgerEvents"].docs.append(_ev("PAY-H-SETTLEMENT", "1121", "1132", 30000))
    ach.reconcile_ach_windows(c, "db", now=_NOW)
    (item,) = c.collections["reconciliationItems"].docs
    assert first["reconciled"] == 1 and item["overallResult"] == RECONCILED
    assert item["explainedGapCents"] == 0 and item["heldAmountCents"] == 0


# --- FILE ----------------------------------------------------------------------

def _file(file_id=F1, *, count=412, cents=241890000, status="RECEIVED", problems=True, **extra):
    return {"achFileId": file_id, "direction": "INBOUND", "status": status,
            "controls": {"entryCount": count, "totalCreditCents": cents, "totalDebitCents": 0},
            "contents": {"entries": count - 1, "returns": 0, "nocs": 0},
            **({"problems": [{"kind": "MALFORMED_ENTRY"}]} if problems else {}), **extra}


def _incomplete(file_id=F1, *, entries=1, cents=2280000, status="OPEN"):
    return {"paymentId": file_id, "category": "ACH_FILE_INCOMPLETE", "status": status,
            "detail": {"evidence": {"explainedDifference": {
                "entryCount": entries, "totalCreditCents": cents, "totalDebitCents": 0}}}}


def _a_r3(*, with_retransmission=False):
    """A-R3 shrunk: the file states 412 entries / 241,890,000 cents, 411 / 239,610,000 arrive, the
    malformed 2,280,000-cent record is held. A retransmission delivers only the missing payment (the
    other 411 are absorbed into the first file's payments)."""
    c = FakeConnection()
    received = [{**_entry(f"P{i}", file_id=F1, trace=f"T{i}"), "amountCents": 1}
                for i in range(410)] + [{**_entry("PBIG", file_id=F1, trace="TBIG"),
                                         "amountCents": 239610000 - 410}]
    files = [_file()]
    exceptions = [_incomplete()]
    if with_retransmission:
        received.append({**_entry("PMISSING", file_id=F2, trace="TM"), "amountCents": 2280000})
        files.append(_file(F2, status="PROCESSED", problems=False, retransmissionOf=F1,
                           contents={"entries": 412, "returns": 0, "nocs": 0}))
        exceptions = [_incomplete(status="RESOLVED")]
    c.seed("paymentExecutions", received)
    c.seed("achFiles", files)
    c.seed("exceptions", exceptions)
    return c


def _item(c, subject):
    return next(i for i in c.collections["reconciliationItems"].docs if i["subjectKey"] == subject)


def test_a_held_malformed_entry_file_reconciles_discrepant_and_explained():
    c = _a_r3()
    ach.reconcile_ach_files(c, "db", now=_NOW)
    item = _item(c, F1)
    assert item["level"] == "FILE" and item["overallResult"] == DISCREPANT
    assert item["explainedByMalformed"] is True and item["explainedGapCents"] == 2280000
    assert item["unexplainedCents"] == 0
    assert item["statedEntryCount"] == 412 and item["receivedEntryCount"] == 411
    assert "malformed" in item["legs"][0]["detail"] and "Not a fee" in item["legs"][0]["detail"]


def test_the_retransmission_closes_the_incomplete_file_as_matched():
    c = _a_r3(with_retransmission=True)
    result = ach.reconcile_ach_files(c, "db", now=_NOW)
    assert result["reconciled"] == 2
    assert _item(c, F2)["overallResult"] == RECONCILED
    original = _item(c, F1)
    assert original["overallResult"] == RECONCILED and original["retransmittedBy"] == F2
    assert "retransmission" in original["legs"][0]["detail"]


def test_a_file_item_that_was_discrepant_is_refreshed_not_duplicated_when_the_retransmission_lands():
    c = _a_r3()
    ach.reconcile_ach_files(c, "db", now=_NOW)
    retransmitted = _a_r3(with_retransmission=True)
    c.collections["paymentExecutions"].docs = retransmitted.collections["paymentExecutions"].docs
    c.collections["achFiles"].docs = retransmitted.collections["achFiles"].docs
    c.collections["exceptions"].docs = retransmitted.collections["exceptions"].docs
    ach.reconcile_ach_files(c, "db", now=_NOW)
    items = [i for i in c.collections["reconciliationItems"].docs if i["subjectKey"] == F1]
    assert len(items) == 1 and items[0]["overallResult"] == RECONCILED


def test_a_gap_no_exception_explains_is_discrepant_unexplained_with_an_escalation_note():
    c = _a_r3()
    c.collections["exceptions"].docs.clear()
    c.collections["achFiles"].docs[0].update(status="REJECTED")
    ach.reconcile_ach_files(c, "db", now=_NOW)
    item = _item(c, F1)
    assert item["overallResult"] == DISCREPANT and item["explainedByMalformed"] is False
    assert item["unexplainedCents"] == 2280000
    detail = item["legs"][0]["detail"]
    assert "escalate" in detail and "fee" in detail and "unexplained" in detail


def test_a_gap_that_differs_from_the_malformed_amount_is_not_explained():
    c = _a_r3()
    c.collections["exceptions"].docs[0] = _incomplete(cents=2000000)
    ach.reconcile_ach_files(c, "db", now=_NOW)
    item = _item(c, F1)
    assert item["explainedByMalformed"] is False and item["unexplainedCents"] == 2280000


def test_a_complete_file_matches():
    c = _a_r3()
    c.collections["exceptions"].docs.clear()
    c.collections["achFiles"].docs[0].update(status="PROCESSED")
    c.collections["achFiles"].docs[0].pop("problems")
    c.collections["achFiles"].docs[0]["controls"].update(entryCount=411, totalCreditCents=239610000)
    ach.reconcile_ach_files(c, "db", now=_NOW)
    assert _item(c, F1)["overallResult"] == RECONCILED


def test_a_stored_file_still_being_applied_is_pending_not_discrepant():
    c = _a_r3()
    c.collections["exceptions"].docs.clear()
    c.collections["achFiles"].docs[0].pop("problems")
    ach.reconcile_ach_files(c, "db", now=_NOW)
    assert _item(c, F1)["overallResult"] == PENDING


def test_return_and_noc_files_get_no_file_item():
    c = FakeConnection()
    c.seed("achFiles", [{"achFileId": "ACHF-RET", "direction": "INBOUND", "status": "PROCESSED",
                         "controls": {"entryCount": 3}, "contents": {"entries": 0, "returns": 3, "nocs": 0}},
                        {"achFileId": "ACHF-OUT", "direction": "OUTBOUND", "status": "ACKNOWLEDGED",
                         "controls": {"entryCount": 2}, "contents": {"entries": 2}}])
    result = ach.reconcile_ach_files(c, "db", now=_NOW)
    assert result["checked"] == 0


def test_a_reconciled_file_item_is_history_and_the_sweep_does_not_rewrite_it():
    c = _a_r3(with_retransmission=True)
    ach.reconcile_ach_files(c, "db", now=_NOW)
    again = ach.reconcile_ach_files(c, "db", now=_NOW)
    assert again["checked"] == 0 and len(c.collections["reconciliationItems"].docs) == 2


def test_the_gl_batch_runs_the_file_pass_next_to_the_window_pass():
    import inspect
    from workers import gl_batch
    source = inspect.getsource(gl_batch.run_one_cycle)
    assert "reconcile_ach_files(connection, db_name)" in source
