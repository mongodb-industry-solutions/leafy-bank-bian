"""ACH reconciliation (phase 4.10): entry level and window level. Pure reads except the window sweep.

ENTRY (one per payment, ACH-DR-5). The same three legs as every payment, but the evidence is the
ACH one, because an ACH position is a NET over a window and carries no `paymentId`:

1. Payment <-> Rail: the entry execution is ACKNOWLEDGED, and its trace number sits in the stored
   file with the payment's amount.
2. Rail <-> Settlement: the payment is in a SETTLED window position and its settlement ledger
   event carries its amount. The window's own totals are the WINDOW item's job.
3. Settlement <-> GL: the settlement event posted and the clearing account nets to zero across
   the payment's events.

A rejected entry settles nothing. It closes as CLOSED_REJECTED once the operator-approved reversal
(`-REV`) posted and nets clearing to zero. Until an operator approves, it reads PENDING with
reason AWAITING_REVERSAL_APPROVAL: the customer is still debited and that is a known, explained state.

WINDOW (one per position, level WINDOW, subjectKey = position id): the operator's advice against
the position and against the ledger. A gap equal to the sum of entries the operator rejected is
EXPLAINED and named. Any other gap is DISCREPANT with `unexplainedCents`. It is never classified
as a fee (guardrail: no relabelling of unexplained gaps).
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
_ACKNOWLEDGED = "ACKNOWLEDGED"
_IN_FLIGHT = ("QUEUED", "BATCHED", "TRANSMITTED")


def is_ach(payment: dict) -> bool:
    return payment.get("rail") == "ACH" and payment.get("direction") != "INBOUND"


# --- ENTRY --------------------------------------------------------------------

def compute_entry(payment: dict, connection: MongoDBConnection,
                  db_name: str) -> rs.ReconciliationCheck:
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


def _returned_gl_leg(by_key: dict, payment_id: str) -> rs.LegResult:
    principal = by_key.get(payment_id)
    settlement = by_key.get(f"{payment_id}-SETTLEMENT")
    reversal = by_key.get(f"{payment_id}-REV")
    if principal is None or settlement is None:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_PENDING,
                            detail="The principal or settlement ledgerEvent is not there yet "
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
    if clearing_net == 0 and fed_net == 0:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MATCH,
                            detail=f"Clearing {clearing} and settlement account {fed} each net to "
                                   "zero across the principal, settlement and reversal events.")
    return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MISMATCH,
                        detail=f"After the reversal clearing {clearing} nets to {clearing_net} and "
                               f"settlement account {fed} to {fed_net}; both must be zero.")


# --- WINDOW -------------------------------------------------------------------

def compute_window(position: dict, connection: MongoDBConnection, db_name: str) -> dict:
    """The WINDOW item's evidence: `{overallResult, legs, ...cents}`. Pure reads."""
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
        if items.find_one({"level": rs.LEVEL_WINDOW, "subjectKey": key,
                           "overallResult": rs.RECONCILED}):
            continue
        evidence = compute_window(position, connection, db_name)
        oid = ObjectId()
        items.find_one_and_update(
            {"level": rs.LEVEL_WINDOW, "subjectKey": key, "overallResult": {"$ne": rs.RECONCILED}},
            {"$set": {
                "legs": [leg.as_dict() for leg in evidence["legs"]],
                "overallResult": evidence["overallResult"], "checkedAt": now,
                "settlementPositionId": key,
                **{k: evidence[k] for k in ("expectedAmountCents", "actualAmountCents",
                                            "rejectedAmountCents", "explainedGapCents",
                                            "unexplainedCents")},
                "sourceSystem": rs._SOURCE_SYSTEM},
             "$setOnInsert": {"_id": oid, "reconciliationItemId": derive_ref(PREFIX_RECONCILIATION_ITEM, oid),
                              "level": rs.LEVEL_WINDOW, "subjectKey": key}},
            upsert=True, return_document=ReturnDocument.AFTER)
        result["checked"] += 1
        outcome = evidence["overallResult"]
        result[{rs.RECONCILED: "reconciled", rs.DISCREPANT: "discrepant"}.get(outcome, "pending")] += 1
    return result
