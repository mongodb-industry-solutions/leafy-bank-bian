"""ACH reconciliation (phase 4.10): entry level and window level. Pure reads except the window sweep.

ENTRY (one per payment, ACH-DR-5). The same three legs as every payment, but the evidence is the
ACH one, because an ACH position is a NET over a window and carries no `paymentId`:

1. Payment <-> Rail: the entry execution is ACKNOWLEDGED, and its trace number sits in the stored
   file with the payment's amount.
2. Rail <-> Settlement: the payment is in a SETTLED window position and its settlement ledger
   event carries its amount. The window's own totals are the WINDOW item's job.
3. Settlement <-> GL: the settlement event posted and the clearing account nets to zero across
   the payment's events.

An INBOUND entry (Leafy as RDFI, phase 6) has the same three legs on its own evidence: leg 1 the
inbound entry execution is SETTLED (posted) for the payment's amount, leg 2 the payment is in a
SETTLED inbound position (`flow INBOUND`) with its settlement event, leg 3 the principal and
settlement events net the clearing account to zero. A RETURNED inbound entry that never posted (held,
then returned) has nothing to settle or reverse: legs 2 and 3 are NOT_APPLICABLE and say why; one that
posted needs its `-REV` event and nets clearing, the settlement account AND the customer to zero.

A rejected entry settles nothing. It closes as CLOSED_REJECTED once the operator-approved reversal
(`-REV`) posted and nets clearing to zero. Until an operator approves, it reads PENDING with
reason AWAITING_REVERSAL_APPROVAL: the customer is still debited and that is a known, explained state.

WINDOW (one per position, level WINDOW, subjectKey = position id): the operator's advice against
the position and against the ledger. A gap equal to the sum of entries the operator rejected is
EXPLAINED and named. Any other gap is DISCREPANT with `unexplainedCents`. It is never classified
as a fee (guardrail: no relabelling of unexplained gaps). An inbound window is the net of what the
operator delivered, held entries included, so its advice equals its expected amount and the gap is
between the advice and what the ledger posted: entries held, or returned before they posted, explain
it (simple accounting, phase 6 decision 8).

FILE (one per inbound payment file, level FILE, subjectKey = achFileId): the file's stated controls
against the entries Leafy received from it. A gap equal to the malformed entries an open
`ACH_FILE_INCOMPLETE` names is DISCREPANT and explained (`explainedByMalformed`); the retransmission
that ties out closes it (MATCHED). Any other gap is DISCREPANT with `unexplainedCents` and an escalation
note, never a fee.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from database.connection import MongoDBConnection
from services import reconciliation_service as rs

logger = logging.getLogger(__name__)

ACH_ENTRY = "nacha.entry"
ACH_RETURN = "nacha.return"
ACH_FILE_PURPOSE = "ACH_FILE"
REASON_AWAITING_REVERSAL_APPROVAL = "AWAITING_REVERSAL_APPROVAL"
REASON_AWAITING_ADVICE = "AWAITING_ADVICE"
LEG_ENTRY_VS_FILE = rs.LEG_PAYMENT_RAIL
LEG_WINDOW_VS_ADVICE = "WINDOW_VS_ADVICE"
LEG_ADVICE_VS_LEDGER = "ADVICE_VS_LEDGER"
ACH_NOC = "nacha.noc"
LEG_FILE_VS_ENTRIES = "FILE_VS_ENTRIES"
INBOUND = "INBOUND"
_SETTLED = "SETTLED"
_HELD = "HELD"
_ACKNOWLEDGED = "ACKNOWLEDGED"
_IN_FLIGHT = ("QUEUED", "BATCHED", "TRANSMITTED")


def is_ach(payment: dict) -> bool:
    return payment.get("rail") == "ACH"


# --- ENTRY --------------------------------------------------------------------

def compute_entry(payment: dict, connection: MongoDBConnection,
                  db_name: str) -> rs.ReconciliationCheck:
    if payment.get("direction") == INBOUND:
        return _compute_inbound_entry(payment, connection, db_name)
    payment_id = payment["paymentId"]
    state = (payment.get("lifecycle") or {}).get("currentState")
    rejected = state == "REJECTED"
    entry = connection.get_collection(db_name, "paymentExecutions").find_one(
        {"paymentId": payment_id, "messageType": ACH_ENTRY}, {"_id": 0})
    events = list(connection.get_collection(db_name, "ledgerEvents").find(
        {"idempotencyKey": {"$in": [payment_id, f"{payment_id}-SETTLEMENT", f"{payment_id}-REV"]}},
        {"_id": 0}))
    by_key = {e["idempotencyKey"]: e for e in events}
    position = connection.get_collection(db_name, "settlementPositions").find_one(
        {"rail": "ACH", "paymentIds": payment_id}, {"_id": 0})

    if rejected:
        debit = (payment.get("achDetails") or {}).get("direction") == "DEBIT"
        legs = [_rejected_rail_leg(entry), _rejected_position_leg(position),
                _rejected_debit_gl_leg() if debit else _rejected_gl_leg(by_key, payment_id)]
        overall = _overall(legs, closed=rs.CLOSED_REJECTED)
    elif state == "RETURNED":
        returned = connection.get_collection(db_name, "paymentExecutions").find_one(
            {"paymentId": payment_id, "messageType": ACH_RETURN}, {"_id": 0})
        legs = [_returned_rail_leg(payment, entry, returned), _returned_position_leg(position),
                _returned_gl_leg(by_key, payment_id)]
        overall = _overall(legs, closed=rs.CLOSED_RETURNED)
    else:
        legs = [_rail_leg(payment, entry, connection, db_name),
                _settlement_leg(payment, position, by_key.get(f"{payment_id}-SETTLEMENT")),
                _gl_leg(by_key)]
        overall = _overall(legs, closed=rs.RECONCILED)
    return rs.ReconciliationCheck(
        payment_id=payment_id, legs=legs, overall=overall,
        settlement_position_id=(position or {}).get("settlementPositionId"))



# --- ENTRY, inbound (Leafy as RDFI) ---------------------------------------------

def _compute_inbound_entry(payment: dict, connection: MongoDBConnection,
                           db_name: str) -> rs.ReconciliationCheck:
    """Entry-level legs for an entry Leafy received. Pure reads. The `nacha.noc` and `nacha.return`
    executions Leafy SENT are other documents (messageType), so the `nacha.entry` lookups never see
    them."""
    payment_id = payment["paymentId"]
    state = (payment.get("lifecycle") or {}).get("currentState")
    executions = connection.get_collection(db_name, "paymentExecutions")
    entry = executions.find_one({"paymentId": payment_id, "messageType": ACH_ENTRY}, {"_id": 0})
    events = list(connection.get_collection(db_name, "ledgerEvents").find(
        {"idempotencyKey": {"$in": [payment_id, f"{payment_id}-SETTLEMENT", f"{payment_id}-REV"]}},
        {"_id": 0}))
    by_key = {e["idempotencyKey"]: e for e in events}
    position = connection.get_collection(db_name, "settlementPositions").find_one(
        {"rail": "ACH", "flow": INBOUND, "paymentIds": payment_id}, {"_id": 0})

    if state == "RETURNED":
        sent = executions.find_one({"paymentId": payment_id, "messageType": ACH_RETURN,
                                    "direction": "OUTBOUND"}, {"_id": 0})
        legs = [_inbound_returned_rail_leg(payment, sent)]
        if (entry or {}).get("status") == _SETTLED:
            legs += [_returned_position_leg(position),
                     _returned_gl_leg(by_key, payment_id, inbound=True)]
        else:
            held = _held_evidence(connection, db_name, payment_id)
            legs += [rs.LegResult(rs.LEG_RAIL_SETTLEMENT, rs.LEG_NOT_APPLICABLE, detail=held),
                     rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_NOT_APPLICABLE, detail=held)]
        overall = _overall(legs, closed=rs.CLOSED_RETURNED)
    else:
        legs = [_inbound_rail_leg(payment, entry),
                _settlement_leg(payment, position, by_key.get(f"{payment_id}-SETTLEMENT")),
                _gl_leg(by_key)]
        overall = _overall(legs, closed=rs.RECONCILED)
    return rs.ReconciliationCheck(
        payment_id=payment_id, legs=legs, overall=overall,
        settlement_position_id=(position or {}).get("settlementPositionId"))


def _held_evidence(connection: MongoDBConnection, db_name: str, payment_id: str) -> str:
    """Why a returned inbound entry has no postings: it never posted, and why (the hold's cause)."""
    hold = connection.get_collection(db_name, "exceptions").find_one(
        {"paymentId": payment_id, "category": {"$in": ["ACH_INBOUND_HELD", "UTA"]}}, {"_id": 0})
    if hold is None:
        return ("Returned before it posted: Leafy applied nothing for this entry, so there is "
                "nothing to settle or reverse.")
    cause = (hold.get("detail") or {}).get("cause") or "UNABLE_TO_APPLY"
    return (f"Held ({cause}) and then returned: Leafy applied nothing for this entry, so there is "
            "nothing to settle or reverse. The window position keeps it as an explained gap.")


def _inbound_rail_leg(payment: dict, entry: Optional[dict]) -> rs.LegResult:
    amount = rs._majors_to_minors(payment.get("amount"))
    if entry is None:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            detail="The payment settled but no inbound entry execution exists.")
    if entry.get("status") != _SETTLED:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            detail=f"The inbound entry execution is {entry.get('status')}, but the "
                                   "payment went on to settle.")
    if entry.get("amountCents") != amount:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            right_amount=entry.get("amountCents"),
                            detail="Payment amount != inbound entry execution amount.")
    return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MATCH, left_amount=amount, right_amount=amount,
                        detail=f"Entry {entry.get('traceNumber')} received in file "
                               f"{entry.get('achFileId')} and posted for the payment's amount.")


def _inbound_returned_rail_leg(payment: dict, sent: Optional[dict]) -> rs.LegResult:
    amount = rs._majors_to_minors(payment.get("amount"))
    if sent is None:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            detail="The payment is RETURNED but no return execution was recorded.")
    if sent.get("status") != _ACKNOWLEDGED:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_PENDING, left_amount=amount,
                            detail=f"The return is {sent.get('status')}; the operator has not "
                                   "acknowledged it.")
    trace = (payment.get("achDetails") or {}).get("traceNumber")
    if sent.get("originalTraceNumber") != trace or sent.get("amountCents") != amount:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            right_amount=sent.get("amountCents"),
                            detail="The return execution does not match the entry's trace number "
                                   "and amount.")
    return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MATCH, left_amount=amount, right_amount=amount,
                        detail=f"Return {sent.get('returnReasonCode')} sent for entry {trace} and "
                               "acknowledged by the operator, for the entry's amount.")


def _overall(legs: list, *, closed: str) -> str:
    results = [leg.result for leg in legs]
    if rs.LEG_MISMATCH in results:
        return rs.DISCREPANT
    if rs.LEG_PENDING in results:
        return rs.PENDING
    return closed


def _rail_leg(payment, entry, connection, db_name) -> rs.LegResult:
    amount = rs._majors_to_minors(payment.get("amount"))
    if entry is None:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_PENDING,
                            detail="No ACH entry execution yet — stage 1 has not recorded it.")
    status = entry.get("status")
    if status in _IN_FLIGHT:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_PENDING, left_amount=amount,
                            detail=f"The entry is {status}; the operator has not acknowledged its file.")
    if status != _ACKNOWLEDGED:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            detail=f"The entry execution is {status}, but the payment went on to settle.")
    if entry.get("amountCents") != amount:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            right_amount=entry.get("amountCents"),
                            detail="Instruction amount != entry execution amount.")
    raw = connection.get_collection(db_name, "canonicalJsonStorage").find_one(
        {"achFileId": entry.get("achFileId"), "purpose": ACH_FILE_PURPOSE}, {"_id": 0})
    if raw is None or not raw.get("parsed"):
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_PENDING, left_amount=amount,
                            detail=f"The stored file {entry.get('achFileId')} has no parsed record to check the trace number against.")
    in_file = next((e for b in raw["parsed"].get("batches") or [] for e in b.get("entries") or []
                    if e.get("traceNumber") == entry.get("traceNumber")), None)
    if in_file is None:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            detail=f"Trace number {entry.get('traceNumber')} is not in file {entry.get('achFileId')}.")
    if in_file.get("amountCents") != amount:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            right_amount=in_file.get("amountCents"),
                            detail="Instruction amount != the amount written in the NACHA file.")
    return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MATCH, left_amount=amount, right_amount=amount,
                        detail=f"Entry {entry['traceNumber']} acknowledged; it is in file "
                               f"{entry['achFileId']} for the instructed amount.")


def _settlement_leg(payment, position, event) -> rs.LegResult:
    amount = rs._majors_to_minors(payment.get("amount"))
    if position is None:
        return rs.LegResult(rs.LEG_RAIL_SETTLEMENT, rs.LEG_PENDING,
                            detail="The payment is in no ACH window position yet.")
    if position.get("settlementStatus") != "SETTLED":
        return rs.LegResult(rs.LEG_RAIL_SETTLEMENT, rs.LEG_PENDING, reason=REASON_AWAITING_ADVICE,
                            detail=f"Window {position['window']} is {position.get('settlementStatus')}; "
                                   "the operator's settlement advice has not settled it.")
    if event is None:
        return rs.LegResult(rs.LEG_RAIL_SETTLEMENT, rs.LEG_PENDING,
                            detail="Window settled; the settlement ledgerEvent has not been derived yet (awaiting CDC).")
    posted = rs._signed_leg_amount(event.get("debitLeg"))
    if posted != amount:
        return rs.LegResult(rs.LEG_RAIL_SETTLEMENT, rs.LEG_MISMATCH, left_amount=amount,
                            right_amount=posted,
                            detail="Instruction amount != the settlement posting for this entry.")
    return rs.LegResult(rs.LEG_RAIL_SETTLEMENT, rs.LEG_MATCH, left_amount=amount, right_amount=posted,
                        detail=f"In settled window {position['window']} "
                               f"({position['settlementPositionId']}); its settlement posting equals the instruction.")


def _gl_leg(by_key: dict) -> rs.LegResult:
    principal = next((e for k, e in by_key.items() if not k.endswith(("-SETTLEMENT", "-REV"))), None)
    event = next((e for k, e in by_key.items() if k.endswith("-SETTLEMENT")), None)
    if event is None:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_PENDING,
                            detail="No settlement ledgerEvent yet — awaiting CDC from the settlement transition.")
    if event.get("postingStatus") != "POSTED" or (principal or {}).get("postingStatus") != "POSTED":
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_PENDING,
                            detail="Principal or settlement ledgerEvent not yet posted — awaiting the GL batch.")
    clearing = _clearing_code(principal, event)
    if clearing is None:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MISMATCH,
                            detail="The principal and settlement events share no clearing account.")
    net = rs._clearing_account_net([principal, event], clearing)
    if net == 0:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MATCH,
                            detail=f"Clearing account {clearing} nets to zero across the principal and settlement events.")
    return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MISMATCH,
                        detail=f"Clearing account {clearing} nets to {net}, not zero.")


def _clearing_code(principal: dict, settlement: dict) -> Optional[str]:
    """The clearing account's GL code: the one code the principal and settlement events share. A
    credit posts it on the principal's credit leg, a debit on its debit leg; the shared code is
    the same either way."""
    principal_codes = {(principal.get("debitLeg") or {}).get("glAccountCode"),
                       (principal.get("creditLeg") or {}).get("glAccountCode")}
    for leg in ("debitLeg", "creditLeg"):
        code = (settlement.get(leg) or {}).get("glAccountCode")
        if code in principal_codes:
            return code
    return None


def _settlement_code(settlement: dict, clearing: Optional[str]) -> Optional[str]:
    """The settlement account's GL code: the settlement event's leg that is not clearing."""
    for leg in ("debitLeg", "creditLeg"):
        code = (settlement.get(leg) or {}).get("glAccountCode")
        if code != clearing:
            return code
    return None


def _rejected_rail_leg(entry) -> rs.LegResult:
    code = ((entry or {}).get("railStatus") or {}).get("code")
    if entry is None:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_NOT_APPLICABLE,
                            detail="Rejected before an entry was recorded.")
    if entry.get("status") == "REJECTED":
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MATCH,
                            detail=f"The operator rejected the entry ({code}), matching the rejected payment.")
    return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH,
                        detail=f"The payment is REJECTED but its entry is {entry.get('status')}.")


def _rejected_position_leg(position) -> rs.LegResult:
    where = (f"window {position['window']}'s expected amount; the operator's advice is short by "
             "exactly this entry") if position else "no window"
    return rs.LegResult(rs.LEG_RAIL_SETTLEMENT, rs.LEG_NOT_APPLICABLE,
                        detail=f"A rejected entry does not settle. It stays in {where}.")


def _rejected_debit_gl_leg() -> rs.LegResult:
    return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_NOT_APPLICABLE,
                        detail="A rejected ACH debit moved no money (the customer is credited only "
                               "at settlement), so there is nothing to post or reverse.")


def _rejected_gl_leg(by_key: dict, payment_id: str) -> rs.LegResult:
    principal, reversal = by_key.get(payment_id), by_key.get(f"{payment_id}-REV")
    if principal is None:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_PENDING,
                            detail="No principal ledgerEvent yet — awaiting CDC.")
    if reversal is None:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_PENDING, reason=REASON_AWAITING_REVERSAL_APPROVAL,
                            detail="Rejected by the operator; the customer posting stays until an operator "
                                   "approves REVERSE_POSTING.")
    if principal.get("postingStatus") != "POSTED" or reversal.get("postingStatus") != "POSTED":
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_PENDING,
                            detail="Principal or reversal ledgerEvent not yet posted — awaiting the GL batch.")
    clearing = (principal.get("creditLeg") or {}).get("glAccountCode")
    net = rs._clearing_account_net([principal, reversal], clearing)
    if net == 0:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MATCH,
                            detail=f"Principal and reversal net clearing account {clearing} to zero.")
    return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MISMATCH,
                        detail=f"Clearing account {clearing} nets to {net}, not zero, after the reversal.")


def _returned_rail_leg(payment, entry, returned) -> rs.LegResult:
    amount = rs._majors_to_minors(payment.get("amount"))
    if entry is None or entry.get("status") != _ACKNOWLEDGED:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            detail="The payment is RETURNED but its entry execution is "
                                   f"{(entry or {}).get('status') or 'missing'}, not ACKNOWLEDGED.")
    if returned is None:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            detail="The payment is RETURNED but no return execution was recorded.")
    if returned.get("originalTraceNumber") != entry.get("traceNumber") \
            or returned.get("amountCents") != amount:
        return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MISMATCH, left_amount=amount,
                            right_amount=returned.get("amountCents"),
                            detail="The return execution does not match the entry's trace number "
                                   "and amount.")
    return rs.LegResult(rs.LEG_PAYMENT_RAIL, rs.LEG_MATCH, left_amount=amount, right_amount=amount,
                        detail=f"Return {returned.get('returnReasonCode')} matched entry "
                               f"{entry['traceNumber']} by trace number, for the entry's amount.")


def _returned_position_leg(position) -> rs.LegResult:
    if position is None or position.get("settlementStatus") != "SETTLED":
        return rs.LegResult(rs.LEG_RAIL_SETTLEMENT, rs.LEG_PENDING, reason=REASON_AWAITING_ADVICE,
                            detail="The entry's window position is not SETTLED, so a return of it "
                                   "is not yet explained.")
    return rs.LegResult(rs.LEG_RAIL_SETTLEMENT, rs.LEG_MATCH,
                        detail=f"The entry settled in window {position['window']} "
                               f"({position['settlementPositionId']}); the return does not "
                               "reopen it.")


def _returned_gl_leg(by_key: dict, payment_id: str, *, inbound: bool = False) -> rs.LegResult:
    principal = by_key.get(payment_id)
    settlement = by_key.get(f"{payment_id}-SETTLEMENT")
    reversal = by_key.get(f"{payment_id}-REV")
    if principal is None or settlement is None:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_PENDING,
                            detail="The principal or settlement ledgerEvent is not there yet "
                                   "— awaiting CDC.")
    if reversal is None and inbound:
        # Leafy reverses an inbound entry in the return's own transaction; no approval is awaited.
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_PENDING,
                            detail="Returned by Leafy; the reversal ledgerEvent is not there yet "
                                   "— awaiting CDC.")
    if reversal is None:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_PENDING, reason=REASON_AWAITING_REVERSAL_APPROVAL,
                            detail="Returned by the receiving bank; the customer posting stays until "
                                   "an operator approves REVERSE_POSTING.")
    if any(e.get("postingStatus") != "POSTED" for e in (principal, settlement, reversal)):
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_PENDING,
                            detail="An event of the entry or its reversal is not yet posted "
                                   "— awaiting the GL batch.")
    events = [principal, settlement, reversal]
    clearing = _clearing_code(principal, settlement)
    if clearing is None:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MISMATCH,
                            detail="The principal and settlement events share no clearing account.")
    fed = _settlement_code(settlement, clearing)
    clearing_net = rs._clearing_account_net(events, clearing)
    fed_net = rs._clearing_account_net(events, fed)
    customer = _customer_code(principal, clearing)
    customer_net = rs._clearing_account_net([principal, reversal], customer) if customer else 0
    if clearing_net == 0 and fed_net == 0 and customer_net == 0:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MATCH,
                            detail=f"Clearing {clearing} and settlement account {fed} each net to "
                                   "zero across the principal, settlement and reversal events, and "
                                   f"the customer account {customer} nets to zero across the "
                                   "principal and the reversal.")
    return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MISMATCH,
                        detail=f"After the reversal clearing {clearing} nets to {clearing_net}, "
                               f"settlement account {fed} to {fed_net} and the customer account "
                               f"{customer} to {customer_net}; all three must be zero.")


def _customer_code(principal: dict, clearing: str) -> Optional[str]:
    """The customer deposit control's GL code: the principal's leg that is not clearing."""
    for leg in ("debitLeg", "creditLeg"):
        code = (principal.get(leg) or {}).get("glAccountCode")
        if code != clearing:
            return code
    return None


# --- WINDOW -------------------------------------------------------------------

def compute_window(position: dict, connection: MongoDBConnection, db_name: str) -> dict:
    """The WINDOW item's evidence: `{overallResult, legs, ...cents}`. Pure reads."""
    if position.get("flow") == INBOUND:
        return _compute_inbound_window(position, connection, db_name)
    payment_ids = position.get("paymentIds") or []
    expected = int(position.get("expectedAmountCents") or 0)
    actual = position.get("actualAmountCents")
    executions = list(connection.get_collection(db_name, "paymentExecutions").find(
        {"paymentId": {"$in": payment_ids}, "messageType": ACH_ENTRY}, {"_id": 0}))
    rejected = sum(int(e.get("amountCents") or 0) for e in executions if e.get("status") == "REJECTED")
    settling = [e["paymentId"] for e in executions if e.get("status") == _ACKNOWLEDGED]
    base = {"expectedAmountCents": expected, "actualAmountCents": actual,
            "rejectedAmountCents": rejected, "explainedGapCents": 0, "unexplainedCents": 0}

    if position.get("settlementStatus") == "PENDING" or actual is None:
        leg = rs.LegResult(LEG_WINDOW_VS_ADVICE, rs.LEG_PENDING, left_amount=expected,
                           reason=REASON_AWAITING_ADVICE,
                           detail=f"The operator has not delivered settlement advice (outcome {position.get('outcome')}).")
        return {**base, "overallResult": rs.PENDING, "legs": [leg]}

    gap = expected - actual
    unexplained = gap - rejected
    base.update(explainedGapCents=min(gap, rejected) if gap > 0 else 0, unexplainedCents=unexplained)
    if unexplained == 0:
        detail = (f"Expected {expected} less {rejected} rejected by the operator == advised {actual}."
                  if rejected else f"Expected {expected} == advised {actual}.")
        advice_leg = rs.LegResult(LEG_WINDOW_VS_ADVICE, rs.LEG_MATCH, left_amount=expected - rejected,
                                  right_amount=actual, detail=detail)
    else:
        advice_leg = rs.LegResult(
            LEG_WINDOW_VS_ADVICE, rs.LEG_MISMATCH, left_amount=expected - rejected, right_amount=actual,
            detail=(f"Advised {actual} against expected {expected} less {rejected} rejected: "
                    f"{unexplained} cents unexplained. Not attributed to any fee."))

    events = connection.get_collection(db_name, "ledgerEvents").find(
        {"idempotencyKey": {"$in": [f"{p}-SETTLEMENT" for p in settling]}}, {"_id": 0})
    posted = [e for e in events if e.get("postingStatus") == "POSTED"]
    ledger = sum(rs._signed_leg_amount(e.get("debitLeg")) for e in posted)
    if position.get("outcome") == "EXCEPTION":
        ledger_leg = rs.LegResult(LEG_ADVICE_VS_LEDGER, rs.LEG_MATCH, left_amount=actual, right_amount=ledger,
                                  detail="The operator settled nothing; no entries were posted to settlement.")
    elif len(posted) < len(settling):
        ledger_leg = rs.LegResult(LEG_ADVICE_VS_LEDGER, rs.LEG_PENDING, left_amount=actual, right_amount=ledger,
                                  detail=f"{len(posted)} of {len(settling)} settlement ledger events posted; awaiting the rest.")
    elif ledger == actual:
        ledger_leg = rs.LegResult(LEG_ADVICE_VS_LEDGER, rs.LEG_MATCH, left_amount=actual, right_amount=ledger,
                                  detail=f"The advice equals the sum of the settled entries' postings ({ledger}).")
    else:
        ledger_leg = rs.LegResult(LEG_ADVICE_VS_LEDGER, rs.LEG_MISMATCH, left_amount=actual, right_amount=ledger,
                                  detail="The advice != the sum of the settled entries' ledger postings.")
    legs = [advice_leg, ledger_leg]
    return {**base, "overallResult": _overall(legs, closed=rs.RECONCILED), "legs": legs}



def _compute_inbound_window(position: dict, connection: MongoDBConnection, db_name: str) -> dict:
    """An inbound window. The operator advises the net of everything it delivered, held entries
    included, so the advice is held to `expectedAmountCents` and the ledger leg carries the
    explanation: advised less the entries held or returned before they posted == what posted.
    Entries are classed from their executions, not from the position's `heldAmountCents`, which a
    retried hold decrements by `$inc` and a later settlement run recomputes."""
    payment_ids = position.get("paymentIds") or []
    expected = int(position.get("expectedAmountCents") or 0)
    actual = position.get("actualAmountCents")
    executions = list(connection.get_collection(db_name, "paymentExecutions").find(
        {"paymentId": {"$in": payment_ids}, "messageType": ACH_ENTRY, "direction": INBOUND},
        {"_id": 0}))
    # Returned = Leafy sent a `nacha.return` for it (an execution, so this stays off `payments`).
    returned_ids = {r["paymentId"] for r in connection.get_collection(db_name, "paymentExecutions").find(
        {"paymentId": {"$in": payment_ids}, "messageType": ACH_RETURN, "direction": "OUTBOUND"},
        {"_id": 0, "paymentId": 1})}
    posted_ids, held, returned, open_ids = [], 0, 0, []
    for entry in executions:
        cents = int(entry.get("amountCents") or 0)
        if entry.get("status") == _SETTLED:
            posted_ids.append(entry["paymentId"])
        elif entry["paymentId"] in returned_ids:
            returned += cents
        elif entry.get("status") == _HELD:
            held += cents
        else:
            open_ids.append(entry["paymentId"])
    explained = held + returned
    base = {"expectedAmountCents": expected, "actualAmountCents": actual, "rejectedAmountCents": 0,
            "explainedGapCents": explained, "unexplainedCents": 0, "flow": INBOUND,
            "heldAmountCents": held, "returnedAmountCents": returned}

    if position.get("settlementStatus") == "PENDING" or actual is None:
        leg = rs.LegResult(LEG_WINDOW_VS_ADVICE, rs.LEG_PENDING, left_amount=expected,
                           reason=REASON_AWAITING_ADVICE,
                           detail=f"The operator has not delivered settlement advice (outcome {position.get('outcome')}).")
        return {**base, "overallResult": rs.PENDING, "legs": [leg]}

    advice_gap = expected - actual
    base["unexplainedCents"] = advice_gap
    if advice_gap == 0:
        advice_leg = rs.LegResult(LEG_WINDOW_VS_ADVICE, rs.LEG_MATCH, left_amount=expected,
                                  right_amount=actual,
                                  detail=f"Expected {expected} == advised {actual} (the operator "
                                         "settles every entry it delivered, held ones included).")
    else:
        advice_leg = rs.LegResult(
            LEG_WINDOW_VS_ADVICE, rs.LEG_MISMATCH, left_amount=expected, right_amount=actual,
            detail=(f"Advised {actual} against expected {expected}: {advice_gap} cents unexplained. "
                    "Not attributed to any fee."))

    events = connection.get_collection(db_name, "ledgerEvents").find(
        {"idempotencyKey": {"$in": [f"{p}-SETTLEMENT" for p in posted_ids]}}, {"_id": 0})
    posted = [e for e in events if e.get("postingStatus") == "POSTED"]
    ledger = sum(rs._signed_leg_amount(e.get("debitLeg")) for e in posted)
    if position.get("outcome") == "EXCEPTION":
        ledger_leg = rs.LegResult(LEG_ADVICE_VS_LEDGER, rs.LEG_MATCH, left_amount=actual, right_amount=ledger,
                                  detail="The operator settled nothing; no entries were posted to settlement.")
    elif open_ids or len(posted) < len(posted_ids):
        waiting = len(open_ids) + len(posted_ids) - len(posted)
        ledger_leg = rs.LegResult(LEG_ADVICE_VS_LEDGER, rs.LEG_PENDING, left_amount=actual, right_amount=ledger,
                                  detail=f"{waiting} entries of the window are not posted yet "
                                         "(awaiting a settlement run or the ledger).")
    elif ledger == actual - explained:
        detail = (f"Advised {actual} less {held} held and {returned} returned before posting == the "
                  f"settled entries' postings ({ledger})." if explained else
                  f"The advice equals the sum of the settled entries' postings ({ledger}).")
        ledger_leg = rs.LegResult(LEG_ADVICE_VS_LEDGER, rs.LEG_MATCH, left_amount=actual - explained,
                                  right_amount=ledger, detail=detail)
    else:
        ledger_leg = rs.LegResult(LEG_ADVICE_VS_LEDGER, rs.LEG_MISMATCH, left_amount=actual - explained,
                                  right_amount=ledger,
                                  detail=f"Advised {actual} less {explained} held or returned != the "
                                         f"settled entries' ledger postings ({ledger}).")
        if not advice_gap:
            base["unexplainedCents"] = actual - explained - ledger
    legs = [advice_leg, ledger_leg]
    return {**base, "overallResult": _overall(legs, closed=rs.RECONCILED), "legs": legs}


def reconcile_ach_windows(connection: MongoDBConnection, db_name: str,
                          now: Optional[datetime] = None) -> dict:
    """Sweep every ACH position that has no RECONCILED WINDOW item; write or refresh its item."""
    from bson import ObjectId
    from pymongo import ReturnDocument
    from shared.refs import PREFIX_RECONCILIATION_ITEM, derive_ref

    now = now or datetime.now(timezone.utc)
    items = connection.get_collection(db_name, "reconciliationItems")
    result = {"checked": 0, "reconciled": 0, "discrepant": 0, "pending": 0}
    for position in list(connection.get_collection(db_name, "settlementPositions").find(
            {"rail": "ACH"}, {"_id": 0})):
        key = position["settlementPositionId"]
        done = items.find_one({"level": rs.LEVEL_WINDOW, "subjectKey": key,
                               "overallResult": rs.RECONCILED})
        # A reconciled inbound window that explained a gap by held entries is re-read: a held entry
        # retried after the window settled posts later and changes the explanation.
        refresh = done is not None and position.get("flow") == INBOUND and bool(done.get("explainedGapCents"))
        if done and not refresh:
            continue
        evidence = compute_window(position, connection, db_name)
        oid = ObjectId()
        match = {"level": rs.LEVEL_WINDOW, "subjectKey": key}
        items.find_one_and_update(
            match if refresh else {**match, "overallResult": {"$ne": rs.RECONCILED}},
            {"$set": {
                "legs": [leg.as_dict() for leg in evidence["legs"]],
                "overallResult": evidence["overallResult"], "checkedAt": now,
                "settlementPositionId": key,
                **{k: evidence[k] for k in ("expectedAmountCents", "actualAmountCents",
                                            "rejectedAmountCents", "explainedGapCents",
                                            "unexplainedCents", "flow", "heldAmountCents",
                                            "returnedAmountCents") if k in evidence},
                "sourceSystem": rs._SOURCE_SYSTEM},
             "$setOnInsert": {"_id": oid, "reconciliationItemId": derive_ref(PREFIX_RECONCILIATION_ITEM, oid),
                              "level": rs.LEVEL_WINDOW, "subjectKey": key}},
            upsert=True, return_document=ReturnDocument.AFTER)
        result["checked"] += 1
        outcome = evidence["overallResult"]
        result[{rs.RECONCILED: "reconciled", rs.DISCREPANT: "discrepant"}.get(outcome, "pending")] += 1
    return result


# --- FILE (inbound payment files) -----------------------------------------------

def _is_payment_file(file_doc: dict) -> bool:
    """A payment file carries plain entries (applied or held); a return or NOC file carries none and
    Leafy's own outbound files are not `direction INBOUND`."""
    contents = file_doc.get("contents") or {}
    if contents.get("returns") or contents.get("nocs"):
        return False
    return bool(contents.get("entries") or contents.get("held") or file_doc.get("problems"))


def _delivering_files(file_doc: dict, connection: MongoDBConnection, db_name: str) -> list[str]:
    """This file and the incomplete files it retransmits, oldest last. Entries a retransmission
    repeats are absorbed into the payment the first file created, which keeps that file's id, so a
    complete file's entries sit under every file in its chain."""
    files = connection.get_collection(db_name, "achFiles")
    chain, seen, current = [], set(), file_doc
    while current is not None and current["achFileId"] not in seen:
        seen.add(current["achFileId"])
        chain.append(current["achFileId"])
        previous = current.get("retransmissionOf")
        current = files.find_one({"achFileId": previous}, {"_id": 0}) if previous else None
    return chain


def _received(file_ids: list[str], connection: MongoDBConnection, db_name: str) -> tuple[int, int]:
    """`(entries, cents)` Leafy holds as payments for these files."""
    rows = connection.get_collection(db_name, "paymentExecutions").find(
        {"achFileId": {"$in": file_ids}, "messageType": ACH_ENTRY, "direction": INBOUND},
        {"_id": 0, "amountCents": 1})
    amounts = [int(row.get("amountCents") or 0) for row in rows]
    return len(amounts), sum(amounts)


def _malformed_held(connection: MongoDBConnection, db_name: str, ach_file_id: str) -> Optional[dict]:
    """The `ACH_FILE_INCOMPLETE` evidence for a file: the count and cents of the records that did not parse."""
    exception = connection.get_collection(db_name, "exceptions").find_one(
        {"paymentId": ach_file_id, "category": "ACH_FILE_INCOMPLETE"}, {"_id": 0})
    if exception is None:
        return None
    gap = ((exception.get("detail") or {}).get("evidence") or {}).get("explainedDifference") or {}
    return {"entryCount": int(gap.get("entryCount") or 0),
            "cents": int(gap.get("totalCreditCents") or 0) + int(gap.get("totalDebitCents") or 0),
            "status": exception.get("status")}


def compute_file(file_doc: dict, connection: MongoDBConnection, db_name: str) -> dict:
    """The FILE item's evidence: stated controls against the entries received. Pure reads."""
    ach_file_id = file_doc["achFileId"]
    controls = file_doc.get("controls") or {}
    stated_count = int(controls.get("entryCount") or 0)
    stated_cents = int(controls.get("totalCreditCents") or 0) + int(controls.get("totalDebitCents") or 0)
    count, cents = _received(_delivering_files(file_doc, connection, db_name), connection, db_name)
    gap_count, gap_cents = stated_count - count, stated_cents - cents
    base = {"achFileId": ach_file_id, "statedEntryCount": stated_count,
            "statedAmountCents": stated_cents, "receivedEntryCount": count,
            "receivedAmountCents": cents, "explainedGapCents": 0, "unexplainedCents": 0,
            "explainedByMalformed": False}
    if file_doc.get("retransmissionOf"):
        base["retransmissionOf"] = file_doc["retransmissionOf"]

    def leg(result: str, detail: str) -> dict:
        return {**base, "overallResult": {rs.LEG_MATCH: rs.RECONCILED, rs.LEG_MISMATCH: rs.DISCREPANT,
                                          rs.LEG_PENDING: rs.PENDING}[result],
                "legs": [rs.LegResult(LEG_FILE_VS_ENTRIES, result, left_amount=stated_cents,
                                      right_amount=cents, detail=detail)]}

    retransmission = connection.get_collection(db_name, "achFiles").find_one(
        {"retransmissionOf": ach_file_id}, {"_id": 0})
    if retransmission is not None:
        later = compute_file(retransmission, connection, db_name)
        if later["overallResult"] == rs.RECONCILED:
            return {**base, "retransmittedBy": retransmission["achFileId"],
                    "overallResult": rs.RECONCILED,
                    "legs": [rs.LegResult(
                        LEG_FILE_VS_ENTRIES, rs.LEG_MATCH, left_amount=stated_cents,
                        right_amount=later["receivedAmountCents"],
                        detail=f"This file was incomplete; retransmission {retransmission['achFileId']} "
                               "carries every entry and ties out to the stated controls.")]}

    if gap_count == 0 and gap_cents == 0:
        how = (f"retransmission of {file_doc['retransmissionOf']}, complete" if file_doc.get("retransmissionOf")
               else "every stated entry was received")
        return leg(rs.LEG_MATCH, f"Stated {stated_count} entries and {stated_cents} cents; {how}.")
    if file_doc.get("status") == "RECEIVED" and not file_doc.get("problems"):
        return leg(rs.LEG_PENDING, "The file is stored but its entries are not all applied yet.")

    held = _malformed_held(connection, db_name, ach_file_id)
    if held and held["entryCount"] == gap_count and held["cents"] == gap_cents:
        base.update(explainedGapCents=gap_cents, explainedByMalformed=True)
        return leg(rs.LEG_MISMATCH,
                   f"Stated {stated_count} entries and {stated_cents} cents; {count} entries and {cents} "
                   f"cents received. The {gap_count} malformed record(s) account for the {gap_cents} "
                   "cents exactly; they are held out of posting until a retransmission arrives. "
                   "Not a fee, not written off.")
    base["unexplainedCents"] = gap_cents
    return leg(rs.LEG_MISMATCH,
               f"Stated {stated_count} entries and {stated_cents} cents; {count} entries and {cents} "
               f"cents received: {gap_count} entries and {gap_cents} cents unexplained. Not attributed "
               "to any fee or write-off; escalate to the operator and the originating bank.")


def reconcile_ach_files(connection: MongoDBConnection, db_name: str,
                        now: Optional[datetime] = None) -> dict:
    """Sweep every inbound payment file that has no RECONCILED FILE item; write or refresh its item.
    Reads `achFiles`, `paymentExecutions` and `exceptions`, never `payments`."""
    from bson import ObjectId
    from pymongo import ReturnDocument
    from shared.refs import PREFIX_RECONCILIATION_ITEM, derive_ref

    now = now or datetime.now(timezone.utc)
    items = connection.get_collection(db_name, "reconciliationItems")
    result = {"checked": 0, "reconciled": 0, "discrepant": 0, "pending": 0}
    for file_doc in list(connection.get_collection(db_name, "achFiles").find(
            {"direction": INBOUND}, {"_id": 0})):
        if not _is_payment_file(file_doc):
            continue
        key = file_doc["achFileId"]
        if items.find_one({"level": rs.LEVEL_FILE, "subjectKey": key, "overallResult": rs.RECONCILED}):
            continue
        evidence = compute_file(file_doc, connection, db_name)
        oid = ObjectId()
        fields = {k: v for k, v in evidence.items() if k not in ("legs", "overallResult")}
        items.find_one_and_update(
            {"level": rs.LEVEL_FILE, "subjectKey": key, "overallResult": {"$ne": rs.RECONCILED}},
            {"$set": {"legs": [leg.as_dict() for leg in evidence["legs"]],
                      "overallResult": evidence["overallResult"], "checkedAt": now, **fields,
                      "sourceSystem": rs._SOURCE_SYSTEM},
             "$setOnInsert": {"_id": oid, "reconciliationItemId": derive_ref(PREFIX_RECONCILIATION_ITEM, oid),
                              "level": rs.LEVEL_FILE, "subjectKey": key}},
            upsert=True, return_document=ReturnDocument.AFTER)
        result["checked"] += 1
        outcome = evidence["overallResult"]
        result[{rs.RECONCILED: "reconciled", rs.DISCREPANT: "discrepant"}.get(outcome, "pending")] += 1
    return result
