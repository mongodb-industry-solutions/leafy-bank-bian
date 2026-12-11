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
    rejected = (payment.get("lifecycle") or {}).get("currentState") == "REJECTED"
    entry = connection.get_collection(db_name, "paymentExecutions").find_one(
        {"paymentId": payment_id, "messageType": ACH_ENTRY}, {"_id": 0})
    events = list(connection.get_collection(db_name, "ledgerEvents").find(
        {"idempotencyKey": {"$in": [payment_id, f"{payment_id}-SETTLEMENT", f"{payment_id}-REV"]}},
        {"_id": 0}))
    by_key = {e["idempotencyKey"]: e for e in events}
    position = connection.get_collection(db_name, "settlementPositions").find_one(
        {"rail": "ACH", "paymentIds": payment_id}, {"_id": 0})

    if rejected:
        legs = [_rejected_rail_leg(entry), _rejected_position_leg(position),
                _rejected_gl_leg(by_key, payment_id)]
        overall = _overall(legs, closed=rs.CLOSED_REJECTED)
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
    clearing = (principal.get("creditLeg") or {}).get("glAccountCode")
    net = rs._clearing_account_net([principal, event], clearing)
    if net == 0:
        return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MATCH,
                            detail=f"Clearing account {clearing} nets to zero across the principal and settlement events.")
    return rs.LegResult(rs.LEG_SETTLEMENT_GL, rs.LEG_MISMATCH,
                        detail=f"Clearing account {clearing} nets to {net}, not zero.")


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
