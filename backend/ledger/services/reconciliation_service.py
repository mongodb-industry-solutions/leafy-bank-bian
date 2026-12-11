"""Reconciliation service — verify subledger ↔ journal integrity.

Implements the reconciliation expression:
  Σ subLedgerEntries WHERE controlAccountCode = X  ==  Σ journalEntries.entries[].amount WHERE accountCode = X

Both sums are signed (DR positive, CR negative) using the DR+/CR- convention throughout the
pipeline.

The subledger side is filtered to *journaled* rows only (status == POSTED AND journalEntryId
set). subLedgerEntries are born POSTED at projection (before the batch journal write, per design
Step 4.5), so filtering on status alone would count rows whose journal does not yet exist and
report a false mismatch during the projection→journal lag. journalEntryId is stamped at journal
write, so both sides move together and the check is trustworthy at any time. Note: this means a
row permanently stuck in projection (never journaled) is NOT flagged by this sum — that is a
separate "stuck rows" metric (see DN-2 in schema-bian-deviation.md), not a DR/CR imbalance.

Run period-scoped (period_code kwarg) for continuous monitoring; bounds the aggregation to
monthly volume via idx_period_code + idx_entries_account_code.
Run all-time (period_code=None) only for end-of-period audits — O(all-history).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from database.connection import MongoDBConnection
from services import payment_events
from shared import settlement_method as settlement_method_codes
from shared.settlement_legs import COVER as COVER_LEG, PRIMARY_LEG_FILTER, RETURN as RETURN_LEG
from services.exceptions_service import (
    ACTION_RECHECK,
    CATEGORY_RECONCILIATION_DISCREPANCY,
    CATEGORY_RECONCILIATION_MISSING,
    SERVICE_LEDGER,
    STATUS_OPEN,
    STATUS_RESOLVED,
    SOURCE_STAGE_RECONCILE,
    record_exception,
)

logger = logging.getLogger(__name__)


# --- Stage 8: three-way reconciliation (doc 22) --------------------------------
#
# The pre-existing code below this block (`reconcile_account`, `reconcile_all_accounts`, …)
# checks **internal GL integrity** — Σ subLedgerEntries == Σ journalEntries per GL account —
# which is the pre-batch *gate*. Doina's stage 8 (L640-644) is a different thing: a **three-way
# tie-out per payment** that asks whether the instruction, the rail, and the GL all agree. It runs
# *post*-batch and stamps `RECONCILED` on the payment when all three legs pass. The two share the
# signed-amount convention (DR+/CR-) but nothing else.
#
# The three legs (doc 22 B2):
#   1. Payment ↔ Rail         — did the rail process what we sent?
#   2. Rail ↔ Settlement       — did cash actually move (settlementPositions vs the settlement
#                                ledgerEvent)?
#   3. Settlement ↔ GL         — does the GL agree with external settlement (the settlement
#                                position == its settlement-leg journal entry, journal posted,
#                                and the clearing account nets to zero)?
# Legs 1 and 2 are NOT_APPLICABLE for an internal book transfer (no rail artifact, no settlement
# run — doc 21 B3, Q39); leg 3 then reduces to "the principal journal posted".

# Reconciliation status on `payments.lifecycle.reconciliationStatus` (Q57). PENDING is a
# *transient* check result, never a persisted status — a payment that is not yet checkable stays
# at null/UNRECONCILED and is retried next batch.
RECONCILED = "RECONCILED"
# Wire rejects D4: a rejected payment settled nothing, so RECONCILED would be wrong. Its checks
# agree (rail refused or never reached, no position, posting reversed), and the item closes as
# this. A `reconciliationItems.overallResult` only: the payment itself stays REJECTED.
CLOSED_REJECTED = "CLOSED_REJECTED"
# Wire returns: a returned payment settled and was then sent back, so RECONCILED would be wrong
# too. Its original and reverse legs agree and net to zero; the item closes as this, and the
# payment itself stays RETURNED (`lifecycle.reconciliationStatus` carries it).
CLOSED_RETURNED = "CLOSED_RETURNED"
DISCREPANT = "DISCREPANT"
PENDING = "PENDING"

# Per-leg results.
LEG_MATCH = "MATCH"
LEG_MISMATCH = "MISMATCH"
LEG_NOT_APPLICABLE = "NOT_APPLICABLE"
LEG_PENDING = "PENDING"
REASON_AWAITING_STATEMENT = "AWAITING_STATEMENT"
# Plan A4 D2 — POST_ADJUSTMENT was approved but the `-ADJ` event has not posted yet.
REASON_AWAITING_ADJUSTMENT = "AWAITING_ADJUSTMENT"

LEG_PAYMENT_RAIL = "PAYMENT_RAIL"
LEG_RAIL_SETTLEMENT = "RAIL_SETTLEMENT"
LEG_SETTLEMENT_GL = "SETTLEMENT_GL"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _majors_to_minors(amount) -> Optional[int]:
    """Convert a major-unit amount (float/int, what `payments.amount` stores) to signed minor
    units (int) for comparison against `ledgerEvents.debitLeg.amount` (minors).

    Returns None for a None/missing input so the caller can raise a PENDING leg rather than a
    false zero. Rounds to the nearest minor unit — the repo stores majors as float dollars.
    """
    if amount is None:
        return None
    return int(round(float(amount) * 100))


LEVEL_ENTRY, LEVEL_FILE, LEVEL_WINDOW = "ENTRY", "FILE", "WINDOW"


@dataclass(frozen=True)
class LegResult:
    leg: str
    result: str
    left_amount: Optional[int] = None   # minor units, signed where applicable
    right_amount: Optional[int] = None  # minor units
    detail: str = ""
    # Machine-readable cause for a PENDING leg (plan A3), so callers never string-match
    # `detail`. Only AWAITING_STATEMENT is set today.
    reason: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "leg": self.leg,
            "result": self.result,
            "leftAmount": self.left_amount,
            "rightAmount": self.right_amount,
            "detail": self.detail,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ReconciliationCheck:
    payment_id: str
    legs: list[LegResult] = field(default_factory=list)
    overall: str = PENDING            # RECONCILED | DISCREPANT | PENDING
    journal_entry_id: Optional[str] = None
    settlement_position_id: Optional[str] = None
    # settlementPositions.expectedWindow.by — when the statement line is due (plan A3).
    expected_window_by: Optional[datetime] = None
    checked_at: datetime = field(default_factory=_now_utc)

    @property
    def awaiting_statement(self) -> bool:
        return any(lg.reason == REASON_AWAITING_STATEMENT for lg in self.legs)

    @property
    def is_reconciled(self) -> bool:
        return self.overall == RECONCILED

    def as_dict(self) -> dict:
        return {
            "paymentId": self.payment_id,
            "legs": [lg.as_dict() for lg in self.legs],
            "overallResult": self.overall,
            "journalEntryId": self.journal_entry_id,
            "settlementPositionId": self.settlement_position_id,
            "checkedAt": self.checked_at,
        }


def _signed_leg_amount(leg: Optional[dict]) -> int:
    """Signed minor-unit amount for a ledgerEvent leg, DR+/CR- (the pipeline convention)."""
    if not leg:
        return 0
    amt = int(leg.get("amount") or 0)
    # The side is inferred from which named leg it is: debitLeg is DR (+), creditLeg is CR (-).
    # `ledgerEvents` stores one debitLeg and one creditLeg (decisions.md 2026-06-18), not a
    # `side` field on each, so the caller passes the leg plus its sign.
    return amt


def _clearing_account_net(events: list[dict], clearing_code: str) -> int:
    """Σ signed amounts for `glAccountCode == clearing_code` across the payment's ledgerEvents.

    DR legs are positive, CR legs negative (the DR+/CR- convention `reconcile_account` uses).
    A settled external wire credits the clearing account in the principal event and debits it in
    the settlement event, so the net is zero — which is R10's *"holding account cleared"* proof.
    """
    total = 0
    for evt in events:
        debit = evt.get("debitLeg") or {}
        credit = evt.get("creditLeg") or {}
        if debit.get("glAccountCode") == clearing_code:
            total += int(debit.get("amount") or 0)
        if credit.get("glAccountCode") == clearing_code:
            total -= int(credit.get("amount") or 0)
    return total


def _check_cover_position(leg: "LegResult", cover: Optional[dict], primary: Optional[dict],
                          payment_amount_minors: Optional[int]) -> "LegResult":
    """A matched leg 2 of a COVER wire, or the reason the cover does not stand behind it."""
    def mismatch(detail: str) -> "LegResult":
        return LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH, left_amount=leg.left_amount,
                         right_amount=leg.right_amount, detail=detail)

    if cover is None:
        return mismatch("COVER wire settled with no cover settlement position: the pacs.009 funds "
                        "never settled.")
    if cover.get("settlementStatus") != "SETTLED":
        return mismatch(f"Cover settlement position is {cover.get('settlementStatus')}, not SETTLED.")
    if _majors_to_minors(cover.get("grossAmount")) != payment_amount_minors:
        return mismatch("Cover settlement amount differs from the payment amount.")
    if (cover.get("createdAt") and (primary or {}).get("createdAt")
            and cover["createdAt"] > primary["createdAt"]):
        return mismatch("Cover settled after the beneficiary credit position was written; the "
                        "cover must settle first.")
    return LegResult(LEG_RAIL_SETTLEMENT, LEG_MATCH, left_amount=leg.left_amount,
                     right_amount=leg.right_amount,
                     detail=leg.detail + " Cover (pacs.009) settled before the credit.")


def _rail_confirmation(payment: dict, connection: MongoDBConnection, db_name: str,
                       payment_amount_minors: Optional[int]) -> Optional[tuple[bool, Optional[int], str]]:
    """The rail's confirmed outcome for leg 2: (accepted, confirmed_amount_minors, label).

    Inbound: the transmitted pacs.002 (stage 5). It carries no amount, so the amount it
    confirmed is the payment's own. Outbound: the last `paymentExecutions` attempt's
    `railStatus` (the rail's pacs.002 answer) and its amount. Returns None while the rail has
    confirmed nothing (leg 2 then waits — it cannot be compared against a missing outcome).
    """
    payment_id = payment.get("paymentId")
    if payment.get("direction") == "INBOUND":
        response = connection.get_collection(db_name, "canonicalJsonStorage").find_one(
            {"paymentId": payment_id, "purpose": "STATUS_RESPONSE"})
        if response is None or not response.get("statusCode"):
            return None
        code = response["statusCode"]
        return code == "ACCP", payment_amount_minors, f"pacs.002 {code}"
    # A pacs.002 status-report record (messageType) is not an attempt; `$ne` keeps pre-R3
    # attempts, which carry no messageType. A cover-leg message is not the payment's attempt.
    executions = list(connection.get_collection(db_name, "paymentExecutions")
                      .find({"paymentId": payment_id, "messageType": {"$ne": "pacs.002"},
                             "leg": {"$ne": "COVER"}},
                            {"_id": 0}).sort("attempt", 1))
    code = ((executions[-1].get("railStatus") or {}).get("code")) if executions else None
    if not code:
        return None
    return code != "RJCT", _majors_to_minors(executions[-1].get("amount")), f"rail status {code}"


_REJECTED_STATE = "REJECTED"
_PACS002 = "pacs.002"


def _compute_rejected(payment: dict, connection: MongoDBConnection,
                      db_name: str) -> ReconciliationCheck:
    """The tie-out for a REJECTED payment (wire rejects plan 2.7). Pure reads.

    The expectation is the opposite of a settled wire: leg 1 the rail's answer agrees with the
    rejection (or the rail was never reached), leg 2 no settlement position exists, leg 3 the
    principal and its `-REV` reversal net the clearing account to zero (or nothing was posted).
    All legs agreeing closes the item as CLOSED_REJECTED, never RECONCILED.
    """
    payment_id = payment["paymentId"]
    amount_minors = _majors_to_minors(payment.get("amount"))
    legs: list[LegResult] = []

    # --- leg 1 -------------------------------------------------------------------
    if payment.get("rail") == "INTERNAL":
        legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_NOT_APPLICABLE,
                              detail="Book transfer — no rail artifact."))
    elif payment.get("direction") == "INBOUND":
        response = connection.get_collection(db_name, "canonicalJsonStorage").find_one(
            {"paymentId": payment_id, "purpose": "STATUS_RESPONSE"})
        code = (response or {}).get("statusCode")
        if response is None or not code:
            legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_PENDING,
                                  detail="No transmitted pacs.002 yet — the sender has not been told."))
        elif code == "RJCT":
            legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_MATCH,
                                  detail="The transmitted pacs.002 is RJCT, matching the rejected payment."))
        else:
            legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_MISMATCH,
                                  detail=f"The transmitted pacs.002 says {code}, but the payment is REJECTED."))
    else:
        executions = list(connection.get_collection(db_name, "paymentExecutions").find(
            {"paymentId": payment_id, "messageType": {"$ne": _PACS002}, "leg": {"$ne": "COVER"}},
            {"_id": 0}
        ).sort("attempt", 1))
        if not executions:
            legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_NOT_APPLICABLE,
                                  detail="Rejected before the rail was reached."))
        else:
            execution = executions[-1]
            code = (execution.get("railStatus") or {}).get("code")
            rail_minors = _majors_to_minors(execution.get("amount"))
            if code == "RJCT":
                legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_MATCH,
                                      left_amount=amount_minors, right_amount=rail_minors,
                                      detail="The rail refused the message (RJCT), matching the rejected payment."))
            elif not code:
                legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_PENDING,
                                      detail="Rail has not acknowledged the execution (railStatus.code is null)."))
            elif amount_minors == rail_minors:
                legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_MATCH,
                                      left_amount=amount_minors, right_amount=rail_minors,
                                      detail=f"Rail accepted ({code}) the message the instruction produced; "
                                             "the payment was rejected downstream (leg 3 shows the reversal)."))
            else:
                legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_MISMATCH,
                                      left_amount=amount_minors, right_amount=rail_minors,
                                      detail="Instruction amount != execution amount."))

    # --- leg 2: a rejected payment has no settlement position ---------------------
    positions = list(connection.get_collection(db_name, "settlementPositions")
                     .find({"paymentId": payment_id}, {"_id": 0}).sort("createdAt", 1))
    if positions:
        legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH,
                              detail="A settlement position exists for a rejected payment; "
                                     "a rejection must be recorded before any settlement."))
    else:
        legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_NOT_APPLICABLE,
                              detail="Rejected — no settlement run, as expected."))

    # --- leg 3: the principal and its reversal net to zero ------------------------
    events = list(connection.get_collection(db_name, "ledgerEvents").find(
        {"idempotencyKey": {"$in": [payment_id, f"{payment_id}-REV"]}}, {"_id": 0}))
    principal = next((e for e in events if e.get("idempotencyKey") == payment_id), None)
    reversal = next((e for e in events if e.get("idempotencyKey") == f"{payment_id}-REV"), None)
    money_moved = connection.get_collection(db_name, "transactions").find_one(
        {"paymentId": payment_id}, {"_id": 1}) is not None

    if principal is None and reversal is None and not money_moved:
        legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_NOT_APPLICABLE,
                              detail="Rejected before posting — nothing to reverse."))
    elif principal is None:
        legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_PENDING,
                              detail="No principal ledgerEvent yet — awaiting CDC."))
    elif reversal is None:
        legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_PENDING,
                              detail="Principal posted but its reversal (-REV) has not been derived yet."))
    elif principal.get("postingStatus") != "POSTED" or reversal.get("postingStatus") != "POSTED":
        legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_PENDING,
                              detail="Principal or reversal ledgerEvent not yet posted — awaiting the GL batch."))
    else:
        clearing_code = (principal.get("creditLeg") or {}).get("glAccountCode")
        net = _clearing_account_net(events, clearing_code) if clearing_code else None
        if net == 0:
            legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_MATCH,
                                  detail=f"Principal and reversal net clearing account {clearing_code} to zero."))
        else:
            legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_MISMATCH,
                                  detail=f"Clearing account {clearing_code} nets to {net}, not zero, "
                                         "after the reversal."))

    results = [lg.result for lg in legs]
    if LEG_MISMATCH in results:
        overall = DISCREPANT
    elif LEG_PENDING in results:
        overall = PENDING
    else:
        overall = CLOSED_REJECTED
    return ReconciliationCheck(
        payment_id=payment_id, legs=legs, overall=overall,
        settlement_position_id=(positions[-1].get("settlementPositionId") if positions else None),
    )


_RETURNED_STATE = "RETURNED"
_SETTLED = "SETTLED"
_POSTED = "POSTED"


def _has_return(payment: dict) -> bool:
    """A wire return is a linked RETURN payment. An ACH return is not (it is a `nacha.return`
    execution on the original), so a RETURNED outgoing ACH entry counts without the link."""
    if (payment.get("lifecycle") or {}).get("currentState") != _RETURNED_STATE:
        return False
    if payment.get("rail") == "ACH":
        return payment.get("direction") != "INBOUND"
    return bool((payment.get("refs") or {}).get("returnPaymentId"))


def _compute_returned(payment: dict, connection: MongoDBConnection,
                      db_name: str) -> ReconciliationCheck:
    """The tie-out for a RETURNED payment and its RETURN payment (wire returns plan D8). Pure reads.

    Expectation: leg 1 the return's pacs.004 record exists for the original amount; leg 2 the
    original's PRIMARY position and the RETURN position are both SETTLED for the same amount (they
    net to zero); leg 3 the original's two ledger events and the return's two all posted, with the
    clearing account netting to zero across the four. Closes as CLOSED_RETURNED, never RECONCILED.
    """
    payment_id = payment["paymentId"]
    return_id = payment["refs"]["returnPaymentId"]
    return_payment = connection.get_collection(db_name, "payments").find_one(
        {"paymentId": return_id}, {"_id": 0, "returnOf": 1}) or {}
    incoming = bool((return_payment.get("returnOf") or {}).get("suspenseRelease"))
    # An incoming original was never settled through the pipeline: its funds sat in suspense, and
    # the amount to return is the amount held.
    held = payment.get("suspense") or {}
    amount_minors = _majors_to_minors(held.get("amount") if incoming else payment.get("amount"))
    legs: list[LegResult] = []
    positions_coll = connection.get_collection(db_name, "settlementPositions")

    # --- leg 1: the return message -----------------------------------------------
    message = connection.get_collection(db_name, "paymentExecutions").find_one(
        {"paymentId": return_id, "messageType": "pacs.004"}, {"_id": 0})
    if message is None:
        legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_PENDING,
                              detail="No pacs.004 record for the return yet."))
    elif _majors_to_minors(message.get("amount")) != amount_minors:
        legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_MISMATCH, left_amount=amount_minors,
                              right_amount=_majors_to_minors(message.get("amount")),
                              detail="The pacs.004 amount differs from the original payment's."))
    else:
        legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_MATCH, left_amount=amount_minors,
                              right_amount=amount_minors,
                              detail=f"pacs.004 ({message.get('direction')}) returns the full "
                                     f"original amount, reason {message.get('reasonCode')}."))

    # --- leg 2: original position + reverse position net to zero ------------------
    primary = positions_coll.find_one({"paymentId": payment_id, **PRIMARY_LEG_FILTER}, {"_id": 0})
    reverse = positions_coll.find_one({"paymentId": return_id, "leg": RETURN_LEG}, {"_id": 0})
    primary_minors = _majors_to_minors((primary or {}).get("actualAmount", (primary or {}).get("expectedAmount")))
    reverse_minors = _majors_to_minors((reverse or {}).get("actualAmount", (reverse or {}).get("expectedAmount")))
    if incoming:
        if reverse is None:
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_PENDING,
                                  detail="The return's reverse settlement position is not written yet."))
        elif reverse.get("settlementStatus") != _SETTLED or reverse_minors != amount_minors:
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH,
                                  left_amount=amount_minors, right_amount=reverse_minors,
                                  detail="The reverse position is not SETTLED for the amount held in suspense."))
        else:
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MATCH,
                                  left_amount=amount_minors, right_amount=reverse_minors,
                                  detail="The RETURN position equals the amount held in suspense "
                                         "(an incoming payment has no original position)."))
    elif primary is None:
        legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH,
                              detail="The returned payment has no settlement position of its own."))
    elif reverse is None:
        legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_PENDING,
                              detail="The return's reverse settlement position is not written yet."))
    elif primary.get("settlementStatus") != _SETTLED or reverse.get("settlementStatus") != _SETTLED:
        legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH,
                              left_amount=primary_minors, right_amount=reverse_minors,
                              detail="The original or the reverse position is not SETTLED."))
    elif primary_minors != reverse_minors:
        legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH,
                              left_amount=primary_minors, right_amount=reverse_minors,
                              detail="The reverse position does not equal the original position."))
    else:
        legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MATCH,
                              left_amount=primary_minors, right_amount=reverse_minors,
                              detail="Original position and reverse (RETURN) position match and net to zero."))

    # --- leg 3: the four events post and clearing nets to zero ---------------------
    keys = ([f"{payment_id}-SUSP", return_id] if incoming else
            [payment_id, f"{payment_id}-SETTLEMENT", return_id, f"{return_id}-SETTLEMENT"])
    events = list(connection.get_collection(db_name, "ledgerEvents").find(
        {"idempotencyKey": {"$in": keys}}, {"_id": 0}))
    by_key = {e.get("idempotencyKey"): e for e in events}
    missing = [k for k in keys if k not in by_key]
    if missing:
        legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_PENDING,
                              detail=f"Awaiting ledger events: {', '.join(missing)}."))
    elif any(e.get("postingStatus") != "POSTED" for e in events):
        legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_PENDING,
                              detail="A ledger event of the original or the return is not yet posted."))
    else:
        # outgoing: clearing nets to zero; incoming: the suspense account does
        clearing_code = (by_key[keys[0]].get("creditLeg") or {}).get("glAccountCode")
        net = _clearing_account_net(events, clearing_code) if clearing_code else None
        if net == 0:
            legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_MATCH,
                                  detail=f"The original and its return net account "
                                         f"{clearing_code} to zero."))
        else:
            legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_MISMATCH,
                                  detail=f"Account {clearing_code} nets to {net}, not zero, "
                                         "across the original and its return."))

    results = [lg.result for lg in legs]
    overall = DISCREPANT if LEG_MISMATCH in results else PENDING if LEG_PENDING in results \
        else CLOSED_RETURNED
    return ReconciliationCheck(
        payment_id=payment_id, legs=legs, overall=overall,
        settlement_position_id=(reverse or {}).get("settlementPositionId"),
    )


def compute_reconciliation(
    payment_id: str,
    connection: MongoDBConnection,
    db_name: str,
) -> Optional[ReconciliationCheck]:
    """Doina's three-way reconciliation for one payment (doc 22 B2). Pure reads, no writes.

    Returns None if the payment does not exist. A payment whose downstream artifacts are not all
    present yet (e.g. the settlement journal has not posted) returns a check with
    `overall = PENDING` — the post-batch pass retries it next cycle rather than flagging a
    discrepancy.
    """
    payments = connection.get_collection(db_name, "payments")
    payment = payments.find_one({"paymentId": payment_id}, {"_id": 0})
    if payment is None:
        return None

    from services import ach_reconciliation
    if ach_reconciliation.is_ach(payment):
        return ach_reconciliation.compute_entry(payment, connection, db_name)

    if (payment.get("lifecycle") or {}).get("currentState") == _REJECTED_STATE:
        return _compute_rejected(payment, connection, db_name)
    if _has_return(payment):
        return _compute_returned(payment, connection, db_name)

    rail = payment.get("rail")
    is_internal = rail == "INTERNAL"
    payment_amount_minors = _majors_to_minors(payment.get("amount"))
    legs: list[LegResult] = []

    # --- the payment's ledgerEvents (principal / fee / settlement) ---------------
    le_coll = connection.get_collection(db_name, "ledgerEvents")
    all_events = list(le_coll.find(
        {"idempotencyKey": {"$in": [
            payment_id,
            f"{payment_id}-FEE",
            f"{payment_id}-SETTLEMENT",
            f"{payment_id}-ADJ",
        ]}},
        {"_id": 0},
    ))
    principal_event = next(
        (e for e in all_events if e.get("idempotencyKey") == payment_id), None
    )
    settlement_event = next(
        (e for e in all_events if e.get("idempotencyKey") == f"{payment_id}-SETTLEMENT"), None
    )
    adjustment_event = next(
        (e for e in all_events if e.get("idempotencyKey") == f"{payment_id}-ADJ"), None
    )

    # --- Leg 1: Payment ↔ Rail ---------------------------------------------------
    # N/A for an internal transfer (no execution artifact by design, Q39).
    if is_internal:
        legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_NOT_APPLICABLE,
                              detail="Book transfer — no rail artifact (Q39)."))
    elif payment.get("direction") == "INBOUND":
        # FR-8.IN1 — an inbound payment has NO execution record by design (her L944:
        # `paymentExecutions` tracks outbound rail submissions only), so leg 1 compares
        # what inbound DOES have: the received pacs.008 (stage 1) and the transmitted
        # pacs.002 status report (stage 5) against the posted ledger entry (the principal
        # event's clearing debit — the amount actually credited).
        #
        # Without this branch every inbound payment sat at leg-1 PENDING forever
        # ("No paymentExecutions doc yet") — rescanned each batch, never RECONCLED.
        # The message-side constants are mirrored from the transactions service's
        # `inbound_documents` / `pacs002` (no cross-service import; same discipline as
        # the exceptions stub's twin).
        pm_coll = connection.get_collection(db_name, "canonicalJsonStorage")
        received = pm_coll.find_one({
            "paymentId": payment_id, "direction": "INBOUND",
            "purpose": "CREDIT_TRANSFER",
        })
        response = pm_coll.find_one({
            "paymentId": payment_id, "purpose": "STATUS_RESPONSE",
        })
        if received is None:
            legs.append(LegResult(
                LEG_PAYMENT_RAIL, LEG_PENDING,
                detail="No stored inbound pacs.008 yet — the gateway has not recorded the message."))
        elif response is None:
            legs.append(LegResult(
                LEG_PAYMENT_RAIL, LEG_PENDING,
                detail="No transmitted pacs.002 yet — stage 5 has not confirmed to the sender."))
        elif response.get("statusCode") != "ACCP":
            legs.append(LegResult(
                LEG_PAYMENT_RAIL, LEG_MISMATCH,
                left_amount=payment_amount_minors,
                detail=f"The transmitted pacs.002 says {response.get('statusCode')}, not ACCP — "
                       "the sender was not told this payment would be applied."))
        elif principal_event is None:
            legs.append(LegResult(
                LEG_PAYMENT_RAIL, LEG_PENDING,
                detail="The credit has not posted yet (no principal ledgerEvent)."))
        else:
            posted_minors = principal_event.get("debitLeg", {}).get("amount")
            if payment_amount_minors is None or posted_minors is None:
                legs.append(LegResult(
                    LEG_PAYMENT_RAIL, LEG_PENDING,
                    detail="Amount missing on the payment or the posted credit leg."))
            elif payment_amount_minors == posted_minors:
                legs.append(LegResult(
                    LEG_PAYMENT_RAIL, LEG_MATCH,
                    left_amount=payment_amount_minors,
                    right_amount=posted_minors,
                    detail="Received inbound message (stage 1) and transmitted pacs.002 ACCP (stage 5) "
                           "match the posted ledger entry: credited amount == posted clearing debit."))
            else:
                legs.append(LegResult(
                    LEG_PAYMENT_RAIL, LEG_MISMATCH,
                    left_amount=payment_amount_minors,
                    right_amount=posted_minors,
                    detail="Credited amount != posted clearing debit."))
    else:
        pe_coll = connection.get_collection(db_name, "paymentExecutions")
        executions = list(pe_coll.find(
            {"paymentId": payment_id, "messageType": {"$ne": "pacs.002"}, "leg": {"$ne": "COVER"}},
            {"_id": 0}).sort("attempt", 1))
        if not executions:
            legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_PENDING,
                                  detail="No paymentExecutions doc yet — rail has not recorded the attempt."))
        else:
            # The last attempt is the current one (append-only, doc 19 B3).
            execution = executions[-1]
            rail_amt_minors = _majors_to_minors(execution.get("amount"))
            rail_status = execution.get("railStatus") or {}
            acknowledged = bool(rail_status.get("code"))
            if payment_amount_minors is None or rail_amt_minors is None:
                legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_PENDING,
                                      detail="Amount missing on the payment or the execution."))
            elif payment_amount_minors == rail_amt_minors and acknowledged:
                legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_MATCH,
                                      left_amount=payment_amount_minors,
                                      right_amount=rail_amt_minors,
                                      detail=f"Rail acknowledged {rail_status.get('code')}; instruction amount == execution amount "
                                             "(payment vs paymentExecutions + rail status)."))
            elif payment_amount_minors != rail_amt_minors:
                legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_MISMATCH,
                                      left_amount=payment_amount_minors,
                                      right_amount=rail_amt_minors,
                                      detail="Instruction amount != execution amount."))
            else:
                legs.append(LegResult(LEG_PAYMENT_RAIL, LEG_PENDING,
                                      detail="Rail has not acknowledged the execution (railStatus.code is null)."))

    # --- Leg 2: Rail ↔ Settlement account ----------------------------------------
    # Compares the external settlement record (settlementPositions, stage 7) against the
    # settlement ledgerEvent (what we posted to the clearing/settlement accounts). N/A for an
    # internal transfer (no settlement run). This leg IS the mirror account (doc 22 B3 / Q58):
    # expected (grossAmount) vs actual (the posted leg).
    sp_coll = connection.get_collection(db_name, "settlementPositions")
    positions = list(sp_coll.find({"paymentId": payment_id, **PRIMARY_LEG_FILTER}, {"_id": 0})
                     .sort("createdAt", 1))
    position = positions[-1] if positions else None

    if is_internal:
        legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_NOT_APPLICABLE,
                              detail="Book transfer — no external settlement run."))
    elif position is None:
        legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_PENDING,
                              detail="No settlementPositions doc yet — stage 7 has not settled."))
    elif settlement_event is None:
        legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_PENDING,
                              detail="Settlement response received but the settlement ledgerEvent has not been derived yet (awaiting CDC)."))
    else:
        # FR-7.4: compare the stored expected (clearing amount) vs the posted settlement
        # debit leg. Fall back to grossAmount for positions written before the FR-7.4 fix
        # (expectedAmount absent) — safe because those are all USD-USD wires where the two
        # are equal.
        expected = position.get("expectedAmount", position.get("grossAmount"))
        expected_minors = _majors_to_minors(expected)
        posted_minors = _signed_leg_amount(settlement_event.get("debitLeg"))
        settled = position.get("settlementStatus") == "SETTLED"
        # Sep 17 L1264-1270: the rail can settle short ($24,975) while the GL settlement
        # posting carries the full $25,000. Compare what actually settled, when recorded.
        actual_minors = _majors_to_minors(position.get("actualAmount"))
        # Plan A4 D2 — an approved DEBT correction (Dr 5214 / Cr nostro) books the charge the
        # correspondent debited on top of the wire, so the nostro moved by posted + adjustment,
        # which is what the statement shows. Reconciliation closes the leg itself; the action
        # never does.
        if adjustment_event is not None:
            posted_minors += _signed_leg_amount(adjustment_event.get("creditLeg"))
        if (settled and adjustment_event is None and position.get("adjustmentPending")
                and actual_minors is not None and actual_minors != posted_minors):
            # Approved but not yet posted. Without this the sweep would read MISMATCH and
            # open a fresh DISCREPANCY behind the one POST_ADJUSTMENT just closed (B1 class).
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_PENDING,
                                  left_amount=posted_minors,
                                  right_amount=actual_minors,
                                  detail="Correspondent-charge adjustment approved; awaiting its ledger event.",
                                  reason=REASON_AWAITING_ADJUSTMENT))
        elif settled and actual_minors is not None and actual_minors != posted_minors:
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH,
                                  left_amount=posted_minors,
                                  right_amount=actual_minors,
                                  detail=(f"Statement booked {position.get('actualAmount')} "
                                          f"against GL settlement posting {expected}.")))
        elif (settled and actual_minors is None
              and payment.get("direction") != "INBOUND"):
            # Reconciliation plan A2 — an outbound wire's actual amount comes only from the
            # correspondent's camt.053 line (`statement_matching`). Until one is matched the
            # external record is missing, so the leg waits. Inbound positions carry their
            # actual at arrival and never appear on a statement, so they skip this.
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_PENDING,
                                  left_amount=posted_minors,
                                  detail="Awaiting the correspondent statement line for this settlement.",
                                  reason=REASON_AWAITING_STATEMENT))
        elif settled and adjustment_event is not None:
            # Reached only when actual == posted + adjustment (the mismatch branch above
            # took every other case), so the correction ties the nostro out.
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MATCH,
                                  left_amount=posted_minors,
                                  right_amount=actual_minors,
                                  detail=(f"Statement actual {position.get('actualAmount')} == settlement "
                                          "posting plus the approved correspondent-charge adjustment.")))
        elif expected_minors is None:
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_PENDING,
                                  detail="settlementPositions.expectedAmount is missing."))
        elif expected_minors == posted_minors and settled:
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MATCH,
                                  left_amount=expected_minors,
                                  right_amount=posted_minors,
                                  detail=f"Expected (mirror) {expected} == posted settlement leg; settlementStatus SETTLED."))
        elif expected_minors != posted_minors:
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH,
                                  left_amount=expected_minors,
                                  right_amount=posted_minors,
                                  detail="Settlement position expectedAmount != settlement ledgerEvent leg amount."))
        else:
            legs.append(LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH,
                                  left_amount=expected_minors,
                                  right_amount=posted_minors,
                                  detail=f"Amounts match but settlementStatus is {position.get('settlementStatus')}, not SETTLED."))

    # Doina: leg 2 also compares the rail's confirmed outcome (pacs.002 inbound; rail status
    # outbound) with the actual settlement position. Applied only to a leg that passed the
    # position-vs-ledger checks above, so it can add a MISMATCH/PENDING but never hides one.
    # Mismatch = (a) the rail refused but the position says SETTLED, or (b) the rail-confirmed
    # amount != the position's actual amount (net of an approved correspondent-charge
    # adjustment: the statement line carries the claimed charge on top of the principal the
    # rail confirmed).
    if legs[-1].leg == LEG_RAIL_SETTLEMENT and legs[-1].result == LEG_MATCH:
        confirmation = _rail_confirmation(payment, connection, db_name, payment_amount_minors)
        adj_minors = _signed_leg_amount(adjustment_event.get("creditLeg")) if adjustment_event else 0
        if confirmation is None:
            legs[-1] = LegResult(LEG_RAIL_SETTLEMENT, LEG_PENDING,
                                 left_amount=legs[-1].left_amount, right_amount=legs[-1].right_amount,
                                 detail="The rail has not confirmed an outcome yet — nothing to compare the settlement position against.")
        else:
            accepted, confirmed_minors, label = confirmation
            if not accepted:
                legs[-1] = LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH,
                                     left_amount=confirmed_minors, right_amount=actual_minors,
                                     detail=f"The rail's confirmed outcome is {label} (not accepted) but the settlement position is SETTLED.")
            elif confirmed_minors is not None and actual_minors is not None \
                    and confirmed_minors != actual_minors - adj_minors:
                legs[-1] = LegResult(LEG_RAIL_SETTLEMENT, LEG_MISMATCH,
                                     left_amount=confirmed_minors, right_amount=actual_minors,
                                     detail=f"Rail-confirmed amount ({label}) != the settlement position's actual amount.")
            else:
                legs[-1] = LegResult(LEG_RAIL_SETTLEMENT, LEG_MATCH,
                                     left_amount=legs[-1].left_amount, right_amount=legs[-1].right_amount,
                                     detail=f"Rail confirmed {label}; its outcome matches the actual settlement position. "
                                            + legs[-1].detail)

    # A COVER wire's funds settle on their own position before the beneficiary credit. The cover
    # adds no GL event (one `-SETTLEMENT` event per payment), so it is checked here, on the leg
    # that already tied the PRIMARY position to the ledger, and only once that leg matched.
    if (legs[-1].leg == LEG_RAIL_SETTLEMENT and legs[-1].result == LEG_MATCH
            and settlement_method_codes.of(payment) == settlement_method_codes.COVER):
        legs[-1] = _check_cover_position(
            legs[-1], sp_coll.find_one({"paymentId": payment_id, "leg": COVER_LEG}, {"_id": 0}),
            position, payment_amount_minors)

    # --- Leg 3: Settlement account ↔ GL ------------------------------------------
    # External: the settlement journal posted AND the clearing account nets to zero across the
    # payment's events (the in-flight position is cleared — R10). Internal: the principal
    # journal posted (the only journal an internal transfer produces).
    if is_internal:
        if principal_event is None:
            legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_PENDING,
                                  detail="No principal ledgerEvent yet — awaiting CDC from the transactions insert."))
        elif principal_event.get("postingStatus") != "POSTED":
            legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_PENDING,
                                  detail="Principal ledgerEvent not yet posted — awaiting the GL batch."))
        else:
            legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_MATCH,
                                  detail="Principal journal posted (book transfer — no clearing account to clear)."))
    else:
        if settlement_event is None:
            legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_PENDING,
                                  detail="No settlement ledgerEvent yet — awaiting CDC from the settlement transition."))
        elif settlement_event.get("postingStatus") != "POSTED":
            legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_PENDING,
                                  detail="Settlement ledgerEvent not yet posted — awaiting the GL batch."))
        else:
            clearing_code = (position or {}).get("clearingAccountCode")
            if not clearing_code:
                legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_MISMATCH,
                                      detail="Settlement posted but settlementPositions.clearingAccountCode is missing — cannot verify the clearing account nets to zero."))
            else:
                # Doina: compare the settlement position against its settlement-leg journal
                # entry (the second ledger event, stage 7). left = the position's actual
                # amount (its expected amount while an outbound statement line is awaited —
                # leg 2 owns that wait); right = the booked settlement debit plus an approved
                # correspondent-charge adjustment exactly as leg 2 reads it.
                # The clearing-net-zero invariant stays a second, independent condition.
                position_minors = _majors_to_minors(
                    position.get("actualAmount") if position.get("actualAmount") is not None
                    else position.get("expectedAmount", position.get("grossAmount")))
                booked_minors = _signed_leg_amount(settlement_event.get("debitLeg"))
                if adjustment_event is not None:
                    booked_minors += _signed_leg_amount(adjustment_event.get("creditLeg"))
                net = _clearing_account_net(all_events, clearing_code)
                amounts_equal = position_minors is not None and position_minors == booked_minors
                if (adjustment_event is None and position.get("adjustmentPending")
                        and position_minors != booked_minors):
                    legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_PENDING,
                                          left_amount=position_minors, right_amount=booked_minors,
                                          detail="Correspondent-charge adjustment approved; awaiting its ledger event.",
                                          reason=REASON_AWAITING_ADJUSTMENT))
                elif amounts_equal and net == 0:
                    legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_MATCH,
                                          left_amount=position_minors,
                                          right_amount=booked_minors,
                                          detail=f"Settlement position == settlement-leg journal entry ({booked_minors / 100:,.2f}); "
                                                 f"clearing account {clearing_code} nets to zero across the payment's events."))
                else:
                    problems = []
                    if not amounts_equal:
                        problems.append("settlement position amount != settlement-leg journal entry amount")
                    if net != 0:
                        problems.append(f"clearing account {clearing_code} nets to {net}, not zero — in-flight position not cleared")
                    legs.append(LegResult(LEG_SETTLEMENT_GL, LEG_MISMATCH,
                                          left_amount=position_minors,
                                          right_amount=booked_minors,
                                          detail="Settlement journal posted but " + "; ".join(problems) + "."))

    # --- overall -----------------------------------------------------------------
    results = [lg.result for lg in legs]
    if LEG_MISMATCH in results:
        overall = DISCREPANT
    elif LEG_PENDING in results:
        overall = PENDING
    else:
        overall = RECONCILED  # all MATCH or NOT_APPLICABLE

    # Evidence pointers for the reconciliationItems doc and the payments refs.
    journal_entry_id = None
    if settlement_event is not None:
        # DR-7.3: reference the settlement-leg journal entry from `settlementPositions`
        # (written back by the ledger when the settlement event posts). Fall back to the
        # settlement event's subLedgerEntries for pre-DR-7.3 records that predate the write-back.
        journal_entry_id = (position or {}).get("journalEntryId")
        if not journal_entry_id:
            sl_coll = connection.get_collection(db_name, "subLedgerEntries")
            sl = sl_coll.find_one(
                {"sourceReference.sourceId": settlement_event.get("eventId")},
                {"_id": 0, "journalEntryId": 1},
            )
            journal_entry_id = (sl or {}).get("journalEntryId") or None
    elif principal_event is not None:
        journal_entry_id = (payment.get("refs") or {}).get("journalEntryId")

    settlement_position_id = (position or {}).get("settlementPositionId")

    return ReconciliationCheck(
        payment_id=payment_id,
        legs=legs,
        overall=overall,
        journal_entry_id=journal_entry_id,
        settlement_position_id=settlement_position_id,
        expected_window_by=((position or {}).get("expectedWindow") or {}).get("by"),
    )


# --- the post-batch pass (doc 22 B5 / step 3) ---------------------------------
#
# Runs at the end of `gl_batch.run_one_cycle`, AFTER `run_batch` posts journals. Sweeps every
# payment that is SETTLED (external) or POSTED (internal) and not yet RECONCILED, computes the
# three legs, and either:
#   - stamps RECONCILED + writes reconciliationItems, when all legs MATCH / NOT_APPLICABLE; or
#   - stamps DISCREPANT + writes reconciliationItems, when any leg MISMATCH; or
#   - does nothing, when any leg is PENDING (retried next batch — the settlement journal may
#     not have posted yet).
#
# The RECONCILED write mirrors `posting_writeback_service._write_back`'s POSTED write: a direct
# `$set` of `currentState`/`status`/`reconciliationStatus` + one `EVENT` document in
# `paymentEvents` (same transaction, `services/payment_events.py`), guarded on `currentState` in the query so a FAILED/RETURNED payment can never reach it.
# It does NOT import the transactions service's `lifecycle` module (mirror-drift, defects.md
# 2026-06-18); the event shape is mirrored and asserted by
# `test_the_reconciled_event_matches_the_state_machines_own_shape`.

_RECONCILED_STATE = "RECONCILED"
_ACTOR = "ledger-service"
_ACTOR_TYPE = "SERVICE"
_SOURCE_SYSTEM = "ledger-service"
_ELIGIBLE_STATES = ("SETTLED", "POSTED")
# clientReference prefix of the cut-off demo wires: reconciled, but never raised as MISSING.
CUTOFF_DEMO_REF_PREFIX = "CUTOFF-DEMO-"


def _upsert_reconciliation_item(ri_coll, check: ReconciliationCheck) -> dict:
    """Write the check onto the payment's one open `reconciliationItems` doc (B4 shape).

    Plan A3: a DISCREPANT or overdue payment is re-checked every batch, and inserting each
    time grew one item per payment per cycle. The open item (any result but RECONCILED) is
    updated in place, so `reconciliationItemId` stays stable across re-checks; a RECONCILED
    item is history and never rewritten. Not unique-indexed — a `$ne` filter cannot be a
    unique key — so a sweep racing `POST /pipeline/reconcile/{id}` can at worst leave a second
    open item, never lose one.
    """
    from bson import ObjectId
    from pymongo import ReturnDocument
    from shared.refs import PREFIX_RECONCILIATION_ITEM, derive_ref
    oid = ObjectId()
    return ri_coll.find_one_and_update(
        {"paymentId": check.payment_id, "overallResult": {"$ne": RECONCILED}},
        {
            "$set": {
                "legs": [lg.as_dict() for lg in check.legs],
                "overallResult": check.overall,
                "journalEntryId": check.journal_entry_id,
                "settlementPositionId": check.settlement_position_id,
                "checkedAt": check.checked_at,
                "sourceSystem": _SOURCE_SYSTEM,
            },
            "$setOnInsert": {
                "_id": oid,
                "reconciliationItemId": derive_ref(PREFIX_RECONCILIATION_ITEM, oid),
                # ACH-DR-5: items exist at ENTRY, FILE and WINDOW level. This sweep only
                # writes ENTRY items keyed by paymentId; an item with no `level` reads as ENTRY.
                "level": LEVEL_ENTRY,
                "subjectKey": check.payment_id,
            },
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )


def _stamp_reconciled(payments, payment_id: str, check: ReconciliationCheck, ri_coll) -> None:
    """Advance a SETTLED/POSTED payment to RECONCILED and record the reconciliation item.

    Guarded on `currentState` in the query, so a concurrent transition to a terminal state loses
    rather than double-transitioning. Idempotent: a payment already RECONCILED is excluded by the
    sweep filter, so this only fires once per payment.
    """
    now = _now_utc()
    item = _upsert_reconciliation_item(ri_coll, check)

    payment_events.advance_with_event(
        payments,
        {"paymentId": payment_id, "lifecycle.currentState": {"$in": list(_ELIGIBLE_STATES)}},
        {
            "lifecycle.currentState": _RECONCILED_STATE,
            "lifecycle.stateEnteredAt": now,
            "lifecycle.reconciliationStatus": RECONCILED,
            "status": _RECONCILED_STATE,
            "updatedAt": now,
            "refs.reconciliationItemId": item["reconciliationItemId"],
            "refs.settlementPositionId": check.settlement_position_id,
        },
        {
            "state": _RECONCILED_STATE,
            "at": now,
            "actor": _ACTOR,
            "actorType": _ACTOR_TYPE,
            "reason": f"Three-way reconciliation passed — {item['reconciliationItemId']}",
        },
    )


def _stamp_closed_rejected(payments, payment_id: str, check: ReconciliationCheck, ri_coll) -> None:
    """Close a rejected payment's item. The payment is NOT advanced (RECONCILED is illegal from
    REJECTED); `refs.reconciliationItemId` is the marker that takes it out of the sweep."""
    item = _upsert_reconciliation_item(ri_coll, check)
    payments.update_one(
        {"paymentId": payment_id},
        {"$set": {"refs.reconciliationItemId": item["reconciliationItemId"],
                  "updatedAt": _now_utc()}},
    )


def _stamp_closed_returned(payments, payment_id: str, check: ReconciliationCheck, ri_coll) -> None:
    """Close a returned payment's item. The payment is NOT advanced (RETURNED is terminal); its
    `reconciliationStatus` is the sweep marker. The RETURN payment, which the sweep never checks on
    its own, closes with it: SETTLED -> RECONCILED."""
    item = _upsert_reconciliation_item(ri_coll, check)
    now = _now_utc()
    original = payments.find_one({"paymentId": payment_id}, {"refs": 1}) or {}
    payments.update_one(
        {"paymentId": payment_id},
        {"$set": {"lifecycle.reconciliationStatus": CLOSED_RETURNED,
                  "refs.returnReconciliationItemId": item["reconciliationItemId"],
                  "updatedAt": now}},
    )
    return_id = (original.get("refs") or {}).get("returnPaymentId")
    if return_id:
        payment_events.advance_with_event(
            payments,
            {"paymentId": return_id, "lifecycle.currentState": _SETTLED},
            {
                "lifecycle.currentState": _RECONCILED_STATE,
                "lifecycle.stateEnteredAt": now,
                "lifecycle.reconciliationStatus": RECONCILED,
                "status": _RECONCILED_STATE,
                "updatedAt": now,
                "refs.reconciliationItemId": item["reconciliationItemId"],
            },
            {
                "state": _RECONCILED_STATE, "at": now, "actor": _ACTOR, "actorType": _ACTOR_TYPE,
                "reason": f"Closed with the return of {payment_id} — {item['reconciliationItemId']}",
            },
        )


def _discrepancy_detail(mismatch: Optional[LegResult]) -> dict:
    if mismatch is None:
        return {"discrepancyAmount": None,
                "discrepancyReason": "DISCREPANT (no single mismatched leg)",
                "expectedAmount": None, "actualAmount": None,
                "returnCode": None, "duplicateOf": None}
    expected_min = int(mismatch.left_amount or 0)
    actual_min = int(mismatch.right_amount or 0)
    return {"discrepancyAmount": (expected_min - actual_min) / 100.0,
            "discrepancyReason": mismatch.detail or f"Leg {mismatch.leg} MISMATCH",
            "expectedAmount": expected_min / 100.0, "actualAmount": actual_min / 100.0,
            "returnCode": None, "duplicateOf": None}


def _stamp_discrepant(payments, payment_id: str, check: ReconciliationCheck, ri_coll, exc_coll) -> None:
    """Record a discrepancy without advancing state. The payment stays at SETTLED/POSTED and
    feeds stage 9's exception queue (doc 24 B3 site 4)."""
    item = _upsert_reconciliation_item(ri_coll, check)
    mismatch = next((lg for lg in check.legs if lg.result == LEG_MISMATCH), None)
    discrepancy = _discrepancy_detail(mismatch)

    # The payment carries the discrepancy itself, not only its exception: a reader of the
    # canonical record must not see DISCREPANT with no amount or reason.
    payments.update_one(
        {"paymentId": payment_id},
        {
            "$set": {
                "lifecycle.reconciliationStatus": DISCREPANT,
                "clearing.discrepancyAmount": discrepancy["discrepancyAmount"],
                "clearing.discrepancyReason": discrepancy["discrepancyReason"],
                "updatedAt": _now_utc(),
                "refs.reconciliationItemId": item["reconciliationItemId"],
            },
        },
    )

    # Stage 9 — queue the discrepancy. The mismatched leg's leftAmount/rightAmount (minor
    # units, the pipeline convention) become the exception detail in MAJOR units, so the
    # Operations queue row shows the gap exactly as the tie-out saw it. `discrepancyAmount` is
    # books − statement: positive when the nostro moved less than we posted, negative when it
    # moved more (a claimed charge). Idempotent on (paymentId, category, OPEN) — a DISCREPANT
    # payment re-checked next batch does not double-insert (B3).
    detail = discrepancy
    record_exception(
        exc_coll, payment_id, CATEGORY_RECONCILIATION_DISCREPANCY, detail,
        source={"stage": SOURCE_STAGE_RECONCILE, "service": SERVICE_LEDGER},
    )


def _stamp_missing(check: ReconciliationCheck, ri_coll, exc_coll) -> None:
    """Plan A3 watchdog — the wire settled but the correspondent's statement line did not
    arrive by `expectedWindow.by` (Sep 17's flagship agent case). Records the overdue check
    and queues `RECONCILIATION_MISSING`; the payment's `reconciliationStatus` is untouched —
    missing is "not yet", not DISCREPANT, so the sweep keeps re-checking and a late line
    still reconciles it."""
    _upsert_reconciliation_item(ri_coll, check)
    leg = next((lg for lg in check.legs if lg.reason == REASON_AWAITING_STATEMENT), None)
    expected_min = leg.left_amount if leg is not None else None
    by = check.expected_window_by
    record_exception(
        exc_coll, check.payment_id, CATEGORY_RECONCILIATION_MISSING,
        {
            "discrepancyAmount": None,
            "discrepancyReason": f"No correspondent statement line by {by.isoformat() if by else 'the expected window'}.",
            "expectedAmount": expected_min / 100.0 if expected_min is not None else None,
            "actualAmount": None,
            "returnCode": None,
            "duplicateOf": None,
            "expectedWindowBy": by,
            "settlementPositionId": check.settlement_position_id,
        },
        source={"stage": SOURCE_STAGE_RECONCILE, "service": SERVICE_LEDGER},
    )


def _resolve_missing(exc_coll, payment_id: str, now: datetime) -> None:
    """Plan A3 D2 — the statement line has arrived, so an open MISSING is no longer true.
    Conditional on OPEN, so an operator who resolved it first wins cleanly."""
    result = exc_coll.update_one(
        {"paymentId": payment_id, "category": CATEGORY_RECONCILIATION_MISSING, "status": STATUS_OPEN},
        {"$set": {
            "status": STATUS_RESOLVED,
            "resolution": {"action": ACTION_RECHECK, "by": _ACTOR, "at": now,
                           "note": "Correspondent statement line arrived."},
            "updatedAt": now,
        }},
    )
    if result.matched_count:
        logger.info("reconciliation: RECONCILIATION_MISSING auto-resolved for %s", payment_id)


def _is_overdue(check: ReconciliationCheck, now: datetime) -> bool:
    by = check.expected_window_by
    if not check.awaiting_statement or by is None:
        return False  # pre-A2 positions carry no window — never raised
    if by.tzinfo is None:  # PyMongo returns naive UTC datetimes by default
        by = by.replace(tzinfo=timezone.utc)
    return by < now


# Outcomes of one `reconcile_payment` call (plus CLOSED_REJECTED, defined with the statuses).
OUTCOME_MISSING = "MISSING"


def reconcile_payment(payment_id: str, connection: MongoDBConnection, db_name: str,
                      now: Optional[datetime] = None, *, raise_missing: bool = True,
                      ) -> tuple[Optional[ReconciliationCheck], Optional[str]]:
    """Check one payment and stamp the result. Returns (check, outcome), where outcome is
    RECONCILED | DISCREPANT | PENDING | MISSING; (None, None) if the payment does not exist.

    Shared by the post-batch sweep and `POST /pipeline/reconcile/{paymentId}` (plan A3, the
    spec's "re-run reconciliation" step). The caller decides eligibility, and whether an
    overdue statement line may raise MISSING (`raise_missing`).
    """
    now = now or _now_utc()
    payments = connection.get_collection(db_name, "payments")
    ri_coll = connection.get_collection(db_name, "reconciliationItems")
    exc_coll = connection.get_collection(db_name, "exceptions")

    # A RETURN payment is never reconciled on its own: its original's item covers both.
    own = payments.find_one({"paymentId": payment_id}, {"returnOf": 1}) or {}
    if own.get("returnOf"):
        payment_id = own["returnOf"]["paymentId"]

    check = compute_reconciliation(payment_id, connection, db_name)
    if check is None:
        return None, None
    if not check.awaiting_statement:
        _resolve_missing(exc_coll, payment_id, now)

    if check.overall == RECONCILED:
        _stamp_reconciled(payments, payment_id, check, ri_coll)
        logger.info("reconciliation RECONCILED paymentId=%s", payment_id)
        return check, RECONCILED
    if check.overall == CLOSED_REJECTED:
        _stamp_closed_rejected(payments, payment_id, check, ri_coll)
        logger.info("reconciliation CLOSED_REJECTED paymentId=%s", payment_id)
        return check, CLOSED_REJECTED
    if check.overall == CLOSED_RETURNED:
        _stamp_closed_returned(payments, payment_id, check, ri_coll)
        logger.info("reconciliation CLOSED_RETURNED paymentId=%s", payment_id)
        return check, CLOSED_RETURNED
    if check.overall == DISCREPANT:
        _stamp_discrepant(payments, payment_id, check, ri_coll, exc_coll)
        logger.warning(
            "reconciliation DISCREPANT paymentId=%s — legs: %s",
            payment_id, [lg.result for lg in check.legs],
        )
        return check, DISCREPANT
    if raise_missing and _is_overdue(check, now):
        _stamp_missing(check, ri_coll, exc_coll)
        logger.warning("reconciliation MISSING paymentId=%s — statement line overdue", payment_id)
        return check, OUTCOME_MISSING
    return check, PENDING


def _rejected_needs_check(payment: dict) -> bool:
    """A REJECTED payment is checked until its item closes; a DISCREPANT one is re-checked."""
    lifecycle = payment.get("lifecycle") or {}
    if lifecycle.get("currentState") != _REJECTED_STATE:
        return False
    closed = (payment.get("refs") or {}).get("reconciliationItemId") is not None
    return not closed or lifecycle.get("reconciliationStatus") == DISCREPANT


def _returned_needs_check(payment: dict) -> bool:
    """A RETURNED payment with a return is checked until its item closes; DISCREPANT is re-checked."""
    return _has_return(payment) and \
        (payment.get("lifecycle") or {}).get("reconciliationStatus") != CLOSED_RETURNED


def is_eligible(payment: dict) -> bool:
    """SETTLED (external) or POSTED (internal) and not yet RECONCILED, REJECTED and not yet closed,
    or RETURNED and not yet closed. A RETURN payment is never eligible: its original covers it."""
    if payment.get("returnOf"):
        return False
    lifecycle = payment.get("lifecycle") or {}
    return ((lifecycle.get("currentState") in _ELIGIBLE_STATES
             and lifecycle.get("reconciliationStatus") != RECONCILED)
            or _rejected_needs_check(payment) or _returned_needs_check(payment))


def reconcile_settled_payments(connection: MongoDBConnection, db_name: str,
                               now: Optional[datetime] = None) -> dict:
    """Post-batch: reconcile every eligible payment. Returns a counts dict.

    Eligible = `currentState` in {SETTLED, POSTED} AND `reconciliationStatus != RECONCILED`.
    A payment whose legs are not all checkable yet (PENDING) is left for the next cycle — this
    is why RECONCILED arrives one batch after the settlement journal posts, like POSTED. A
    PENDING outbound wire past its statement window is raised as MISSING (plan A3).
    """
    now = now or _now_utc()
    payments = connection.get_collection(db_name, "payments")
    eligible = list(payments.find(
        {
            "lifecycle.currentState": {"$in": list(_ELIGIBLE_STATES)},
            "lifecycle.reconciliationStatus": {"$ne": RECONCILED},
            "returnOf": {"$exists": False},
        },
        {"_id": 0, "paymentId": 1, "clientReference": 1},
    ))
    eligible += [
        {"paymentId": d.get("paymentId")} for d in payments.find(
            {"lifecycle.currentState": _RETURNED_STATE},
            {"_id": 0, "paymentId": 1, "lifecycle": 1, "refs": 1, "rail": 1, "direction": 1},
        ) if _returned_needs_check(d)
    ]
    eligible += [
        {"paymentId": d.get("paymentId")} for d in payments.find(
            {"lifecycle.currentState": _REJECTED_STATE},
            {"_id": 0, "paymentId": 1, "lifecycle": 1, "refs": 1},
        ) if _rejected_needs_check(d)
    ]

    counts = {RECONCILED: 0, DISCREPANT: 0, PENDING: 0, OUTCOME_MISSING: 0, CLOSED_REJECTED: 0,
              CLOSED_RETURNED: 0}
    for doc in eligible:
        payment_id = doc.get("paymentId")
        if not payment_id:
            continue
        try:
            # Cut-off demo wires are booked on the simulated statement so they reconcile, but
            # the walkthrough must not surface a MISSING exception if that line runs late.
            is_cutoff_demo = (doc.get("clientReference") or "").startswith(CUTOFF_DEMO_REF_PREFIX)
            _, outcome = reconcile_payment(payment_id, connection, db_name, now=now,
                                           raise_missing=not is_cutoff_demo)
        except Exception:  # noqa: BLE001 — one payment must not abort the sweep; it is retried next cycle
            logger.exception("reconciliation failed for %s; retried next cycle", payment_id)
            continue
        if outcome is not None:
            counts[outcome] += 1

    if eligible:
        logger.info(
            "post-batch reconciliation: %d reconciled, %d discrepant, %d pending (%d missing) of %d eligible",
            counts[RECONCILED], counts[DISCREPANT], counts[PENDING] + counts[OUTCOME_MISSING],
            counts[OUTCOME_MISSING], len(eligible),
        )
    # `pending` keeps its old meaning (not yet reconcilable) and includes the overdue ones.
    return {"reconciled": counts[RECONCILED], "discrepant": counts[DISCREPANT],
            "pending": counts[PENDING] + counts[OUTCOME_MISSING],
            "missing": counts[OUTCOME_MISSING], "closedRejected": counts[CLOSED_REJECTED],
            "closedReturned": counts[CLOSED_RETURNED],
            "eligible": len(eligible)}


def signed_amount(amount: int, side: str) -> int:
    """Apply DR+/CR- sign convention to an unsigned minor-unit amount."""
    return amount if side == "DEBIT" else -amount


@dataclass(frozen=True)
class ReconciliationResult:
    account_code: str
    period_code: Optional[str]   # None = all-time
    subledger_sum: int           # Σ SL signed (minor units, journaled rows only)
    journal_sum: int             # Σ JNL entries signed (minor units)
    checked_at: datetime

    @property
    def subledger_journal_match(self) -> bool:
        return self.subledger_sum == self.journal_sum

    @property
    def is_reconciled(self) -> bool:
        return self.subledger_journal_match


def _subledger_signed_sum(sl_coll, account_code: str, period_code: Optional[str]) -> int:
    """Σ subLedgerEntries.amount (signed, journaled only) for the given account + optional period."""
    match: dict = {
        "controlAccountCode": account_code,
        "status": "POSTED",
        "journalEntryId": {"$ne": ""},
    }
    if period_code:
        match["periodCode"] = period_code

    pipeline = [
        {"$match": match},
        {"$group": {
            "_id": None,
            "signedSum": {"$sum": {"$cond": [
                {"$eq": ["$side", "DEBIT"]},
                "$amount",
                {"$multiply": [-1, "$amount"]},
            ]}},
        }},
    ]
    result = list(sl_coll.aggregate(pipeline))
    return int(result[0]["signedSum"]) if result else 0


def _journal_signed_sum(jnl_coll, account_code: str, period_code: Optional[str]) -> int:
    """Σ journalEntries.entries[].amount (signed) for the given accountCode + optional period.

    With period_code: hits idx_period_code first (document-level), then
    idx_entries_account_code on the unwound entries — aggregation is bounded to monthly volume.

    Without period_code: hits idx_entries_account_code only — O(all-history). Use for
    end-of-period audits, not continuous monitoring.
    """
    pipeline: list[dict] = []
    if period_code:
        pipeline.append({"$match": {"periodCode": period_code}})
    pipeline += [
        {"$unwind": "$entries"},
        {"$match": {"entries.accountCode": account_code}},
        {"$group": {
            "_id": None,
            "signedSum": {"$sum": {"$cond": [
                {"$eq": ["$entries.side", "DEBIT"]},
                "$entries.amount",
                {"$multiply": [-1, "$entries.amount"]},
            ]}},
        }},
    ]
    result = list(jnl_coll.aggregate(pipeline))
    return int(result[0]["signedSum"]) if result else 0


def reconcile_account(
    account_code: str,
    connection: MongoDBConnection,
    db_name: str,
    *,
    period_code: Optional[str] = None,
) -> ReconciliationResult:
    """Reconcile one account: subledger sum vs journal sum.

    Args:
        account_code: GL account code (e.g. "2000", "2100").
        period_code: "YYYY-MM" to scope to one period; None for all-time audit.
    """
    sl_coll = connection.get_collection(db_name, "subLedgerEntries")
    jnl_coll = connection.get_collection(db_name, "journalEntries")

    sl_sum = _subledger_signed_sum(sl_coll, account_code, period_code)
    jnl_sum = _journal_signed_sum(jnl_coll, account_code, period_code)

    result = ReconciliationResult(
        account_code=account_code,
        period_code=period_code,
        subledger_sum=sl_sum,
        journal_sum=jnl_sum,
        checked_at=_now_utc(),
    )

    if not result.is_reconciled:
        logger.warning(
            "reconciliation FAIL account=%s period=%s sl=%d jnl=%d",
            account_code,
            period_code or "ALL-TIME",
            sl_sum,
            jnl_sum,
        )
    else:
        logger.debug(
            "reconciliation OK account=%s period=%s sum=%d",
            account_code,
            period_code or "ALL-TIME",
            sl_sum,
        )

    return result


def reconcile_all_accounts(
    connection: MongoDBConnection,
    db_name: str,
    *,
    period_code: Optional[str] = None,
) -> list[ReconciliationResult]:
    """Reconcile every posting account that has journaled subLedgerEntries in the given period."""
    sl_coll = connection.get_collection(db_name, "subLedgerEntries")

    match: dict = {"status": "POSTED", "journalEntryId": {"$ne": ""}}
    if period_code:
        match["periodCode"] = period_code

    account_codes = sl_coll.distinct("controlAccountCode", match)
    return [
        reconcile_account(code, connection, db_name, period_code=period_code)
        for code in account_codes
    ]


def reconcile_all_accounts_batched(
    connection: MongoDBConnection,
    db_name: str,
    *,
    period_codes: list[str],
) -> list[ReconciliationResult]:
    """Reconcile every journaled account across the given periods in two aggregations.

    Equivalent to calling reconcile_all_accounts once per period and concatenating
    the results, but replaces the (periods × accounts × 2) aggregation fan-out with
    exactly two grouped aggregations — one per collection. Use this for the dashboard
    roll-up, where only the reconciled/break tally is needed.

    The checked set mirrors reconcile_all_accounts: one result per
    (controlAccountCode, period) that has journaled subLedgerEntries in that period.
    """
    if not period_codes:
        return []

    sl_coll = connection.get_collection(db_name, "subLedgerEntries")
    jnl_coll = connection.get_collection(db_name, "journalEntries")

    # Subledger signed sums grouped by (period, controlAccountCode), journaled rows only.
    sl_pipeline = [
        {"$match": {
            "status": "POSTED",
            "journalEntryId": {"$ne": ""},
            "periodCode": {"$in": period_codes},
        }},
        {"$group": {
            "_id": {"period": "$periodCode", "account": "$controlAccountCode"},
            "signedSum": {"$sum": {"$cond": [
                {"$eq": ["$side", "DEBIT"]},
                "$amount",
                {"$multiply": [-1, "$amount"]},
            ]}},
        }},
    ]
    sl_sums: dict[tuple[str, str], int] = {
        (r["_id"]["period"], r["_id"]["account"]): int(r["signedSum"])
        for r in sl_coll.aggregate(sl_pipeline)
    }

    # Journal signed sums grouped by (period, entries.accountCode).
    jnl_pipeline = [
        {"$match": {"periodCode": {"$in": period_codes}}},
        {"$unwind": "$entries"},
        {"$group": {
            "_id": {"period": "$periodCode", "account": "$entries.accountCode"},
            "signedSum": {"$sum": {"$cond": [
                {"$eq": ["$entries.side", "DEBIT"]},
                "$entries.amount",
                {"$multiply": [-1, "$entries.amount"]},
            ]}},
        }},
    ]
    jnl_sums: dict[tuple[str, str], int] = {
        (r["_id"]["period"], r["_id"]["account"]): int(r["signedSum"])
        for r in jnl_coll.aggregate(jnl_pipeline)
    }

    checked_at = _now_utc()
    results: list[ReconciliationResult] = []
    for (period, account), sl_sum in sl_sums.items():
        jnl_sum = jnl_sums.get((period, account), 0)
        result = ReconciliationResult(
            account_code=account,
            period_code=period,
            subledger_sum=sl_sum,
            journal_sum=jnl_sum,
            checked_at=checked_at,
        )
        if not result.is_reconciled:
            logger.warning(
                "reconciliation FAIL account=%s period=%s sl=%d jnl=%d",
                account, period, sl_sum, jnl_sum,
            )
        results.append(result)
    return results
