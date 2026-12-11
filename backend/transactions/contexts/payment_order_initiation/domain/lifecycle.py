"""The payment lifecycle state machine (decision D1).

**Nothing writes `payments.status` or `payments.lifecycle` except this module.** That is the
whole point: state, actor, reason, and timestamp only stay populated across nine stages if
there is exactly one way to change state.

## Shape

The canonical schema (`doinas-research/propose_payments.json`) is explicit:

    lifecycle.currentState is the SOURCE OF TRUTH for the payment's state; the top-level
    `status` field mirrors it for query and index compatibility.

So every transition writes both. `status` is a mirror, never an independent value.

Every transition is an **append-only** `EVENT` document in `paymentEvents` (see
`lifecycle_history.py`) — chronological, one per transition, never rewritten or reordered. A
correction is a new entry, not an edit. `payments` itself keeps only the fixed-size state and
the counter `lifecycle.eventCount`, so the payment document does not grow with its history.

## Divergence from Doina's doc, deliberate

Her sequence omits `ROUTED`. D1 inserts it after `FINAL_VALIDATED`, because a destination
must be resolved before it can be fraud-scored. Still on the "tell Doina" list (doc 10).

## The second axis

`postingStatus` and `settlementStatus` advance independently of `currentState` (D1) — the
ledger service owns posting via change streams and never touches this state machine.

**`postingStatus` is modelled as of stage 6, and NOT here.** The ledger service writes it
directly (`ledger/services/posting_writeback_service.py`), because the canonical spec assigns
the field to that service in so many words: *"Owned by the ledger service via CDC, never
written by the payment path."* It also advances `currentState` to `POSTED`, guarded on
`IN_PROGRESS`, writing the same `EVENT` shape `_event` produces below — asserted by
`test_the_written_event_matches_the_state_machines_own_shape` rather than by importing this
module across a service boundary. So the "nothing writes `payments.lifecycle` except this
module" rule above now has exactly one documented exception, and it is spec-mandated.

`settlementStatus` is still unmodelled — stage 7 owns it.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from contexts.payment_order_initiation.domain import lifecycle_history as history
from contexts.payment_order_initiation.domain import reject_reasons
from shared import business_clock


class StepUpRequired(ValueError):
    """A payment hit the step-up gate with an insufficient factor.

    NOT a rejection. The saga catches it separately from `ValueError` and HOLDS the payment
    (status stays `INITIATED`, `stepUpRequired: true`) instead of marking it REJECTED, so the
    channel can collect a second factor and resume the SAME payment — one document, one id
    (Kiran, 2026-09-09). Subclasses ValueError so it maps to a 400 at the route if it ever
    escapes the saga; the saga is expected to handle it first.
    """

logger = logging.getLogger(__name__)

# --- states ------------------------------------------------------------------

DRAFT = "DRAFT"
INITIATED = "INITIATED"
# Inbound entry state (DR-1.IN2). The peer of INITIATED, not a replacement: her L188 —
# "parallel in role to INITIATED, but reflects passive receipt rather than active customer
# submission." An inbound payment is born at DRAFT like any other, advances to RECEIVED
# instead of INITIATED, and rejoins the shared path at VALIDATED. That is why it is a side
# state off HAPPY_PATH rather than a member: adding it to the list would shift every index
# after it, and `_IN_FLIGHT_FROM` is computed from those indices.
RECEIVED = "RECEIVED"
VALIDATED = "VALIDATED"
ENRICHED = "ENRICHED"
FINAL_VALIDATED = "FINAL_VALIDATED"
ROUTED = "ROUTED"
AUTHORISED = "AUTHORISED"
APPROVED = "APPROVED"
# A REVIEW fraud decision (stage 4b) diverts here from ROUTED instead of advancing to
# AUTHORISED — the bank has not authorised a payment still under manual review (FR-4.13 /
# DR-4.2). Originally added 2026-09-11 as `PENDING_REVIEW` (Q33); renamed to Doina's own
# `MANUAL_FRAUD_REVIEW` per her DR-4.2 (Sep 15), which also adds it to the canonical
# `status` / `currentState` / `events[].state` enums — so the conformance guard no longer
# needs the `_ENUM_EXTENSIONS` admission it used while the value was unratified.
MANUAL_FRAUD_REVIEW = "MANUAL_FRAUD_REVIEW"
SUBMITTED = "SUBMITTED"
# Inbound peer of SUBMITTED (DR-5.IN1), set when the positive pacs.002 status report is
# transmitted back to the sending bank (FR-5.IN3). Like RECEIVED, a side state off
# HAPPY_PATH — but unlike RECEIVED it sits AFTER the in-flight boundary, so its legal
# terminals are the post-execution ones (a payment accepted and then returned closes as
# RETURNED, never REJECTED — DR-9.IN2 draws exactly that line). `_SIDE_STATE_RANK` is what
# tells `_terminals_for` so.
ACCEPTED = "ACCEPTED"
IN_PROGRESS = "IN_PROGRESS"
POSTED = "POSTED"
SETTLED = "SETTLED"
RECONCILED = "RECONCILED"

# Cutoff plan A2: four holds, reachable only by a tagged (demo-clock) payment. Side states off
# HAPPY_PATH for the same reason as MANUAL_FRAUD_REVIEW. Each waits for a human decision
# (`PaymentsService.approve_payment` / `recheck_funds` / `resolve_screening` /
# `decide_cutoff`); none has moved money, so all four rank before SUBMITTED.
PENDING_APPROVAL = "PENDING_APPROVAL"      # stage 2: a second signatory must approve
PENDING_FUNDS = "PENDING_FUNDS"            # stage 3: a short wire waits for funds
CUTOFF_EXCEPTION = "CUTOFF_EXCEPTION"      # stage 4a: past the internal cut-off
PENDING_SCREENING = "PENDING_SCREENING"    # stage 4b: a potential sanctions match

# Terminals. A payment in one of these never advances again.
REJECTED = "REJECTED"
FAILED = "FAILED"
RETURNED = "RETURNED"
CANCELLED = "CANCELLED"
REVERSED = "REVERSED"
REFUNDED = "REFUNDED"

TERMINALS = frozenset({REJECTED, FAILED, RETURNED, CANCELLED, REVERSED, REFUNDED})

HAPPY_PATH = [
    DRAFT, INITIATED, VALIDATED, ENRICHED, FINAL_VALIDATED, ROUTED,
    AUTHORISED, APPROVED, SUBMITTED, IN_PROGRESS, POSTED, SETTLED, RECONCILED,
]

# Which terminals are reachable depends on how far the payment has progressed.
#   before SUBMITTED — the payment can still be refused outright
#   from SUBMITTED on — a correction is a compensating outcome (returned, reversed,
#                       refunded, failed)
# A refusal is also still possible until settlement: a rail NACK, a network or intermediary
# rejection (pacs.002 RJCT) or a bank-side hold reaches the payment while it is SUBMITTED,
# IN_PROGRESS or POSTED (`_REJECTABLE_IN_FLIGHT`, Wire Processing Extensions PDF). A SETTLED
# payment can never become REJECTED; it can only be RETURNED.
_PRE_EXECUTION_TERMINALS = frozenset({REJECTED, CANCELLED, FAILED})
_POST_EXECUTION_TERMINALS = frozenset({FAILED, RETURNED, REVERSED, REFUNDED})
_REJECTABLE_IN_FLIGHT = frozenset({SUBMITTED, IN_PROGRESS, POSTED})

_IN_FLIGHT_FROM = HAPPY_PATH.index(SUBMITTED)

_FORWARD = {a: {b} for a, b in zip(HAPPY_PATH, HAPPY_PATH[1:])}
_FORWARD[RECONCILED] = set()
# MANUAL_FRAUD_REVIEW is a side state off the happy path: a REVIEW decision (stage 4b) diverts
# ROUTED -> MANUAL_FRAUD_REVIEW instead of ROUTED -> AUTHORISED. An operator's later approve
# resumes MANUAL_FRAUD_REVIEW -> AUTHORISED -> APPROVED; a manual decline sends it to REJECTED
# (a pre-execution terminal — no money has moved). Not in HAPPY_PATH on purpose, so the
# happy-path ordering and the _IN_FLIGHT_FROM index stay unchanged.
_FORWARD[ROUTED] = {AUTHORISED, MANUAL_FRAUD_REVIEW}
_FORWARD[MANUAL_FRAUD_REVIEW] = {AUTHORISED}

# --- the inbound path (incoming wire) ----------------------------------------
# Two side states carry an inbound payment; everything between them is the SHARED path.
#
#   DRAFT -> RECEIVED -> VALIDATED -> ENRICHED -> FINAL_VALIDATED -> ACCEPTED -> IN_PROGRESS
#            \_ stage 1                \_ stages 2/3, unchanged      \_ stages 4/5   \_ 6/7/8
#
# RECEIVED replaces INITIATED (passive receipt, not customer submission) and ACCEPTED
# replaces the ROUTED/AUTHORISED/APPROVED/SUBMITTED run — her L823: inbound has no
# rail-selection or execution-path decision, only a binary accept/reject, so those four
# outbound states have no inbound meaning. From IN_PROGRESS on, the two directions share
# one path: stage 6 posting, stage 7 settlement and stage 8 reconciliation are the same
# machinery with the legs mirrored (FR-6.IN1 / FR-7.IN1 / FR-8.IN1).
_FORWARD[DRAFT] = {INITIATED, RECEIVED}
_FORWARD[RECEIVED] = {VALIDATED}
_FORWARD[FINAL_VALIDATED] = {ROUTED, ACCEPTED}
_FORWARD[ACCEPTED] = {IN_PROGRESS}

# POSTED is stamped by the ledger service, asynchronously, and may arrive after SETTLED —
# the posting axis is independent (D1). Allow IN_PROGRESS -> SETTLED to skip it.
_FORWARD[IN_PROGRESS] = {POSTED, SETTLED}

# --- the cutoff holds (tagged payments only) ---------------------------------
# A held payment resumes onto the path it left. PENDING_APPROVAL can still fall short on
# funds when validation re-runs; PENDING_SCREENING can still divert to manual fraud review,
# or to CUTOFF_EXCEPTION when the analyst clears it after the internal cut-off. The
# PENDING_SCREENING -> ROUTED edge is the warehouse of a screening hold whose next value date
# was already chosen (HoldNextValueDate): ROUTED is where every warehoused payment waits.
_FORWARD[INITIATED] = {VALIDATED, PENDING_APPROVAL, PENDING_FUNDS}
_FORWARD[PENDING_APPROVAL] = {VALIDATED, PENDING_FUNDS}
_FORWARD[PENDING_FUNDS] = {VALIDATED}
_FORWARD[FINAL_VALIDATED] = {ROUTED, ACCEPTED, CUTOFF_EXCEPTION}
_FORWARD[ROUTED] = {AUTHORISED, MANUAL_FRAUD_REVIEW, PENDING_SCREENING}
_FORWARD[PENDING_SCREENING] = {AUTHORISED, MANUAL_FRAUD_REVIEW, CUTOFF_EXCEPTION, ROUTED}
_FORWARD[CUTOFF_EXCEPTION] = {ROUTED}


# Where each side state sits relative to the in-flight boundary, expressed as the happy-path
# state it stands in for. A side state is not IN HAPPY_PATH (adding it would shift every
# later index and `_IN_FLIGHT_FROM` with them), so it cannot be ranked by position — this
# map is that rank, and `_terminals_for` reads it instead of defaulting every side state to
# "pre-execution", which was true while MANUAL_FRAUD_REVIEW was the only one.
#
# ⚠️ ACCEPTED is the reason this map exists. It sits AFTER the boundary: by the time the
# pacs.002 is away, Leafy Bank has told the sender it will apply the funds. Left on the old
# default it would have been eligible for REJECTED, and DR-9.IN2 is explicit that a payment
# which was accepted and later returned closes as RETURNED — REJECTED means never accepted.
_SIDE_STATE_RANK = {
    MANUAL_FRAUD_REVIEW: ROUTED,     # before SUBMITTED — no money has moved
    RECEIVED: INITIATED,             # inbound entry, peer of INITIATED
    ACCEPTED: SUBMITTED,             # inbound peer of SUBMITTED — in flight
    PENDING_APPROVAL: INITIATED,     # the cutoff holds: none has moved money
    PENDING_FUNDS: INITIATED,
    CUTOFF_EXCEPTION: FINAL_VALIDATED,
    PENDING_SCREENING: ROUTED,
}


def _terminals_for(state: str) -> frozenset:
    if state not in HAPPY_PATH:
        # A side state is ranked by the happy-path state it stands in for. Unknown side
        # states keep the old conservative default (pre-execution).
        stand_in = _SIDE_STATE_RANK.get(state)
        if stand_in is None:
            return _PRE_EXECUTION_TERMINALS
        state = stand_in
    idx = HAPPY_PATH.index(state)
    return _POST_EXECUTION_TERMINALS if idx >= _IN_FLIGHT_FROM else _PRE_EXECUTION_TERMINALS


TRANSITIONS = {
    state: frozenset(successors | _terminals_for(state))
    for state, successors in _FORWARD.items()
}
for _s in _REJECTABLE_IN_FLIGHT:
    TRANSITIONS[_s] = TRANSITIONS[_s] | {REJECTED}
# An incoming payment held at RECEIVED as Unable to Apply has its funds in suspense: the bank holds
# them, so it can return them (wire returns plan D6). The only pre-acceptance edge to RETURNED.
TRANSITIONS[RECEIVED] = TRANSITIONS[RECEIVED] | {RETURNED}
# An incoming ACH entry the RDFI holds before posting sits in one of these states; the operator can
# still return it (R-code), so each has the same edge. Nothing else about them changes.
for _s in (VALIDATED, ENRICHED, FINAL_VALIDATED):
    TRANSITIONS[_s] = TRANSITIONS[_s] | {RETURNED}
for _t in TERMINALS:
    TRANSITIONS[_t] = frozenset()


class IllegalTransition(RuntimeError):
    """Raised when a stage tries to move a payment somewhere it cannot go.

    A bug, not a business outcome — business rejections go through `reject()`.
    """


# --- transitions -------------------------------------------------------------

CAPTURE_ACTOR = "transactions-service"
CAPTURE_REASON = "Payment instruction captured"


def initial_block(*, now: datetime) -> dict:
    """The `lifecycle{}` block for a payment being created at DRAFT.

    Pure — used by `payment_document.build`, which does no I/O. The DRAFT `EVENT` is not in
    the block; `insert_payment` writes it in the same transaction as the payment itself.
    """
    return {
        "currentState": DRAFT,
        "stateEnteredAt": now,
        "eventCount": 1,
        "checkCount": 0,
    }


def insert_payment(payments, payment_doc: dict, *, session=None) -> None:
    """Insert a new payment and its DRAFT `EVENT` atomically.

    Raises `DuplicateKeyError` (unchanged from a bare `insert_one`) when the idempotency
    index rejects the payment; the transaction aborts, so no orphan DRAFT event remains.
    """
    draft = _event(
        DRAFT, CAPTURE_ACTOR, "SERVICE", CAPTURE_REASON, payment_doc["lifecycle"]["stateEnteredAt"])

    def work(s):
        payments.insert_one(payment_doc, session=s)
        history.collection(payments).insert_one(
            history.event_document(payment_doc, 1, draft), session=s)

    history.run_in_transaction(payments, session, work)


def advance(
    payments,
    payment_oid,
    to_state: str,
    *,
    actor: str,
    reason: str,
    actor_type: str = "SERVICE",
    from_state: Optional[str] = None,
    allowed_from: Optional[frozenset] = None,
    session=None,
    extra: Optional[dict] = None,
    at: Optional[datetime] = None,
    rejection: Optional[dict] = None,
    returned: Optional[dict] = None,
) -> dict:
    """Move a persisted payment to `to_state`. Returns the updated document.

    `returned` (RETURNED only) is the structured return record from `build_return_record`. Stored
    like `rejection`: as `return{}` on the RETURNED event and as the `payments.return` pointer.

    `rejection` (REJECTED only) is the structured reject record from `build_rejection`. It is
    stored twice in the one transaction: as `rejection{}` on the REJECTED event, and as the
    `payments.rejection` pointer (with `rejectedAt` and the event's id).

    `from_state` is the caller's expectation. When given it is enforced as a guard in the
    query itself, so a concurrent advance loses rather than silently double-transitioning.

    `allowed_from` is the looser form, for a caller that does not know the current state
    (`reject`): the query matches only when the payment is in one of these states.

    `extra` is merged into the `$set` — for stage-owned fields written at the same moment as
    the transition (`clearing.settledAt`, a fraud block), so the state change and the data it
    attests to land in one write.

    `at` is the transition time; None means real UTC. `advance_ctx` passes business time, so
    a demo-clock payment's events read on the same clock as its checks.
    """
    if to_state not in TRANSITIONS:
        raise IllegalTransition(f"unknown state {to_state!r}")
    if rejection is not None and to_state != REJECTED:
        raise IllegalTransition(f"a rejection record belongs to {REJECTED}, not {to_state}")
    if returned is not None and to_state != RETURNED:
        raise IllegalTransition(f"a return record belongs to {RETURNED}, not {to_state}")

    now = at or datetime.now(timezone.utc)
    query = {"_id": payment_oid}
    if from_state is not None:
        if to_state not in TRANSITIONS[from_state]:
            raise IllegalTransition(f"{from_state} -> {to_state} is not a legal transition")
        query["lifecycle.currentState"] = from_state
    elif allowed_from is not None:
        query["lifecycle.currentState"] = {"$in": sorted(allowed_from)}

    update = {
        "$set": {
            "lifecycle.currentState": to_state,
            "lifecycle.stateEnteredAt": now,
            # The schema's mirror rule: `status` follows `currentState`, never leads it.
            "status": to_state,
            "updatedAt": now,
            **(extra or {}),
        },
        # The post-update counter is the new event's `seq`.
        "$inc": {"lifecycle.eventCount": 1},
    }
    event = _event(to_state, actor, actor_type, reason, now)
    if rejection is not None:
        event["rejection"] = {"type": REJECTION_TYPE, **rejection}
        update["$set"]["rejection"] = {**rejection, "rejectedAt": now}
    if returned is not None:
        event["return"] = {"type": RETURN_TYPE, **returned}
        update["$set"]["return"] = {**returned, "returnedAt": now}

    def work(s):
        updated = payments.find_one_and_update(
            query, update, session=s, return_document=True)
        if updated is None:
            # Either the payment vanished or its state was not `from_state`. Both are bugs at
            # this layer — a lost race on a state transition is not a business outcome. Raised
            # before any history insert, so a lost race leaves no event behind.
            raise IllegalTransition(
                f"could not advance {payment_oid} to {to_state}"
                + (f" from {from_state}" if from_state else "")
            )
        seq = updated["lifecycle"]["eventCount"]
        history.collection(payments).insert_one(
            history.event_document(updated, seq, event),
            session=s,
        )
        if rejection is not None:
            # The event id needs the post-update counter, so it is written after the
            # transition, inside the same transaction.
            event_id = history.history_id(updated["paymentId"], history.EVENT, seq)
            payments.update_one(
                {"_id": payment_oid}, {"$set": {"rejection.eventId": event_id}}, session=s)
            updated["rejection"]["eventId"] = event_id
        if returned is not None:
            event_id = history.history_id(updated["paymentId"], history.EVENT, seq)
            payments.update_one(
                {"_id": payment_oid}, {"$set": {"return.eventId": event_id}}, session=s)
            updated["return"]["eventId"] = event_id
        return updated

    return history.run_in_transaction(payments, session, work)


REJECTION_TYPE = "REJECT"
RETURN_TYPE = "RETURN"


def build_return_record(
    *,
    reason_code: str,
    reason_text: str,
    initiator: str,
    return_payment_id: Optional[str] = None,
    additional_text: Optional[str] = None,
    originating_stage: Optional[str] = None,
    message_ref: Optional[str] = None,
) -> dict:
    """The structured return record. Pure; omits what the caller did not know (an ACH return has no
    return payment, so no `return_payment_id`)."""
    record = {
        "reasonCode": reason_code,
        "reasonText": reason_text,
        "additionalText": additional_text,
        "initiator": initiator,
        "originatingStage": originating_stage,
        "messageId": message_ref,
        "paymentId": return_payment_id,
    }
    return {k: v for k, v in record.items() if v is not None}


def build_rejection(
    *,
    reason: str,
    reason_code: Optional[str] = None,
    initiator: Optional[str] = None,
    originating_stage: Optional[str] = None,
    message_ref: Optional[str] = None,
) -> dict:
    """The structured reject record. Pure; omits what the caller did not know.

    `reasonText` is the catalog text when `reason_code` is a catalog code, else the caller's
    free-text `reason` (an internal validation failure has no ISO code).
    """
    record = {
        "reasonCode": reason_code,
        "reasonText": reject_reasons.text_for(reason_code) or reason,
        "initiator": initiator,
        "originatingStage": originating_stage,
        "messageId": message_ref,
    }
    return {k: v for k, v in record.items() if v is not None}


def reject(
    payments,
    payment_oid,
    *,
    reason: str,
    actor: str = "transactions-service",
    to_state: str = REJECTED,
    session=None,
    reason_code: Optional[str] = None,
    initiator: Optional[str] = None,
    originating_stage: Optional[str] = None,
    message_ref: Optional[str] = None,
) -> Optional[dict]:
    """Terminate a payment. Tolerant by design — never masks the original failure.

    Called by the saga when a stage raises, so it must not raise itself: the caller is
    already re-raising the real error, and a bookkeeping failure here would replace a useful
    business message with a confusing one.

    The transition is guarded in the query against the payment's CURRENT state (not the
    caller's copy, which the ledger's async POSTED can outrun): only a state with a legal
    edge to `to_state` matches. A REJECTED aimed at a SETTLED payment therefore records
    nothing and returns None, and the original state and history stay intact.

    A REJECTED transition also writes the structured reject record (see `advance`). The
    optional arguments describe it; a caller with no code still gets `reasonText` and
    `rejectedAt`.
    """
    rejection = None
    if to_state == REJECTED:
        rejection = build_rejection(
            reason=reason, reason_code=reason_code, initiator=initiator,
            originating_stage=originating_stage, message_ref=message_ref)
    try:
        return advance(
            payments, payment_oid, to_state,
            actor=actor, reason=reason, session=session,
            allowed_from=_sources_of(to_state), rejection=rejection,
        )
    except Exception:  # noqa: BLE001 - deliberate; see the docstring
        logger.exception("could not record %s for payment %s", to_state, payment_oid)
        return None


def _sources_of(to_state: str) -> frozenset:
    """Every state with a legal edge to `to_state`."""
    return frozenset(s for s, successors in TRANSITIONS.items() if to_state in successors)


def rejectable_states() -> frozenset:
    """States a payment can still be REJECTED from (never SETTLED, RECONCILED or ACCEPTED)."""
    return _sources_of(REJECTED)


def _event(state: str, actor: str, actor_type: str, reason: str, at: datetime) -> dict:
    return {
        "state": state,
        "at": at,
        "actor": actor,
        "actorType": actor_type,
        "reason": reason,
    }


def advance_ctx(ctx, to_state: str, *, actor: str, reason: str, session=None, extra=None,
                rejection=None) -> dict:
    """`advance` for a stage holding a `PaymentContext`.

    Threads `from_state` from the context and keeps it in sync, so a stage does not repeat
    that bookkeeping. Duck-typed on purpose — this module imports nothing from `process/`,
    keeping the dependency pointing inward.
    """
    updated = advance(
        ctx.collections.payments,
        ctx.payment_oid,
        to_state,
        actor=actor,
        reason=reason,
        from_state=ctx.current_state,
        session=session,
        extra=extra,
        at=business_clock.ctx_now(ctx),
        rejection=rejection,
    )
    ctx.current_state = to_state
    ctx.payment_doc = updated
    return updated
