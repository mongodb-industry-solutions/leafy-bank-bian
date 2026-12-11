"""Stage 5 — execution (BIAN PaymentRail, SD 47741; Financial Gateway, SD 30542).

Doina L533-565. Two paths, and the split is hers:

* **rail-bound** (`WIRE` in Phase 1) — *"transform the canonical payment into an ISO 20022
  message **only at the rail boundary**"* (L542). Canonical payment -> mapper -> pacs.008 ->
  gateway -> acknowledgement, then the artifacts that record all of it.
* **book transfer** (`INTERNAL`) — reaches no rail, so it maps nothing and writes neither
  artifact. Two independent pieces of evidence for that: her *"only at the rail boundary"*,
  and the spec's own `internal_transfer` sample, which sits at **SETTLED** with
  `refs.paymentExecutionIds: []` and `canonicalJsonId: null`. Doc 19 B4.

## The ACID block — do not restructure

`_money_move` below is moved **unmodified** from `payments_service.py:201-277`. It performs
the money move as ONE multi-document ACID transaction: debtor balance, creditor balance,
one `transactions` doc, one notification, and the payment status flip.

It spans four aggregates — debtor account, creditor account, payment, notification — which
textbook DDD says to split into a saga. **We keep it.** Multi-document ACID across
aggregates *is the MongoDB capability being demoed* (doc 09 §5). Documented here so nobody
"corrects" it, and so the exception stays one block long instead of spreading.

## Why the SETTLED transition is conditional (stage 7, doc 21 B3)

For a synchronous internal book transfer, settlement **is** the money move — so the
`SETTLED` transition belongs inside this transaction, atomic with the two balance updates.
That is a design choice, not a leftover: a payment can never be observed as settled without
the balances having moved, or vice versa.

For an external wire, settlement is **not** simultaneous — the rail has accepted the message,
the clearing account holds the in-flight position, and settlement arrives later via a
simulated confirmation. So `_money_move` is called with `settle_atomically=False`, the money
moves but the payment stays at `IN_PROGRESS`, and `payment_settlement/settle.py` owns the
`IN_PROGRESS → SETTLED` transition. The state machine is what makes this a one-parameter
change rather than a restructure.

## External beneficiaries — the clearing account (stage 7, doc 21 B1)

Stage 1 captures a payment to a beneficiary Leafy Bank does not hold; the spec makes
`creditor.accountId` nullable and Doina's flagship `wire_domestic` scenario is exactly that
shape. Such a payment runs the **whole** of stage 5 — mapping, submission,
acknowledgement, both artifacts — and then the money moves.

The credit leg posts to the rail's **clearing account** — an `accounts` document
(`type: NOSTRO`, `gl.accountCode: 1131`) seeded by stage 7. The routing in `run` resolves
it before `_money_move` fires, so `_money_move` credits a real account with a real GL
mapping, and the ledger's `ingest_worker` sees a real `payee.accountId` — not null.

**Settlement is deferred** (doc 21 B3): `_money_move` is called with
`settle_atomically=False` for an external wire, so the money moves (customer debited,
clearing account credited, `transactions` doc written) but the payment stays at
`IN_PROGRESS`. `settle.py` owns the `IN_PROGRESS → SETTLED` transition once the simulated
settlement response arrives. An internal book transfer still settles inside the ACID block,
because for a book transfer settlement genuinely *is* simultaneous with the money move.

`IN_PROGRESS`, not a rejection: the rail has accepted the message and settlement is pending,
which is a real wire's actual state between submission and confirmation. From here the payment
can still be REJECTED until it settles (a rejection reported by the network, an intermediary or
a bank-side hold, `lifecycle._REJECTABLE_IN_FLIGHT`), and once SETTLED it can only be RETURNED
/ REVERSED / FAILED / REFUNDED.

## Gated on stage 4 (R9)

Her L538: *"This step depends on the result of Stage 4's authorization decision."* The saga
already enforces it structurally — a `REVIEW` holds at `AUTHORISED` and a `DECLINED` never
arrives — but the precondition is asserted here anyway, so an invariant that currently holds
by luck of ordering holds by test instead.

Reads  ctx: everything resolved and produced by stages 1-4; rail_gateway
Writes ctx: current_state -> SUBMITTED -> IN_PROGRESS [-> SETTLED]; result,
            payment_execution_id, payment_message_id; `paymentExecutions`,
            `canonicalJsonStorage`; `payments.clearing.*`, `payments.refs.canonicalJsonId`,
            `payments.refs.paymentExecutionIds[]`; five `payments.checks[]` entries

TODO (Phase 2): only INTERNAL and WIRE execute here. Any other rail is refused explicitly in
`run` (`rail_supported`), so a payment never falls through to the book-transfer path.
  - `adapters/ach_nacha.py` (US corridors; IAT cross-border) and `adapters/card_iso8583.py`,
    as further implementations of `ports/rail.RailGateway`. Three implementations of one port
    is the structural form of the canonical-envelope premise (doc 09 §3) — if ACH ends up
    needing its own context, the envelope has failed.
  - ACH's own status sequence (`QUEUED`/`BATCHED`/`ACCEPTED`) has no home in `currentState`;
    `paymentExecutions.railStatus` is the intended one. Q7.
  - the warehouse **release** scheduler (her L531). Stage 4 holds a future-dated payment at
    ROUTED; nothing releases it yet, so it never reaches this stage (doc 18 B9).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from bson import ObjectId
from pymongo.client_session import ClientSession

from contexts.financial_gateway.domain import pacs002
from contexts.payment_order_initiation.application import funds_reservation
from contexts.payment_order_initiation.domain import checks, lifecycle, reject_reasons
from contexts.payment_rail import documents
from contexts.payment_rail.application import gpi_tracking
from contexts.payment_rail.domain import execution_documents, gpi, pacs008, pacs009
from contexts.payment_rail.ports.rail import RailAck
from shared import business_clock
from shared import settlement_method as settlement_method_codes
from shared.refs import derive_ref
from process.payment_context import PaymentContext

logger = logging.getLogger(__name__)

STAGE = "5 execute"

# Rails that address an external network, and therefore run the mapper. Phase 1 is wires. Stage 3
# does not refuse ACH/CARD/RTP (`rail_viability.is_phase_1` only changes a check's wording), so
# `run` refuses any rail that is neither INTERNAL nor in this set (`rail_supported` check).
RAIL_BOUND = frozenset({"WIRE"})
INTERNAL_RAIL = "INTERNAL"
# ACH is not sent per payment: stage 5 queues the entry for its window, and the window job
# (`ach_origination`) builds, transmits and posts it. The payment stays APPROVED until then.
QUEUED_RAILS = frozenset({"ACH"})

# The spec's own values for a book transfer, from the `internal_transfer` sampleDocument.
# Copied rather than invented so that sample stays reproducible end to end (doc 19 B4).
INTERNAL_NETWORK_REF = "INTERNAL-BOOK-TRANSFER"
INTERNAL_NETWORK_CODE = "0000"

# Stage 7 (doc 21 B1): each external rail settles through a clearing *accounts* document.
# The credit leg of an external wire posts to this account (Dr customer deposit / Cr 1131),
# so `_money_move` and `posting_rules._principal_gl_account` both find a real `accounts` doc
# with a `gl.accountCode`. Seeded in `backend/data/sample/leafy_bank_bian.{glAccounts,accounts}.json`.
_CLEARING_ACCOUNT_BY_RAIL: dict[str, str] = {
    "WIRE": "ACC-CLEARING-WIRE",
    "ACH": "ACC-CLEARING-ACH",
}


def run(ctx: PaymentContext) -> None:
    now = datetime.now(timezone.utc)
    payment = ctx.payment_doc or {}
    recorded: list = []

    def record(name: str, result: str, detail: str, *, mode: str = checks.SYNC) -> None:
        recorded.append(
            checks.check(STAGE, name, result, mode=mode, detail=detail,
                         actor="payment-rail-service", at=now)
        )

    def refuse(name: str, detail: str) -> None:
        """Record, flush, then raise — the flush must precede the raise.

        The saga catches `ValueError` and terminates the payment, so a check written after
        that point would never exist. Same shape as `orchestrate.refuse`.
        """
        record(name, checks.FAIL, detail)
        _flush(ctx, recorded)
        raise ValueError(detail)

    # --- 1. authorization_confirmed (R9) -------------------------------------
    if ctx.current_state != lifecycle.APPROVED:
        refuse(
            "authorization_confirmed",
            f"Execution requires an approved payment; this one is at "
            f"{ctx.current_state}. Stage 4's authorization decision is the precondition "
            "for reaching the rail (her L538).",
        )
    record(
        "authorization_confirmed", checks.PASS,
        "Stage 4 authorization decision APPROVED — the bank has committed to execute "
        f"(payment order {(payment.get('refs') or {}).get('paymentOrderId')}).",
    )

    if ctx.payment_rail == INTERNAL_RAIL:
        _execute_internal(ctx, record, recorded, now)
        return

    if ctx.payment_rail in QUEUED_RAILS:
        _queue_ach_entry(ctx, record, recorded, now)
        return

    if ctx.payment_rail not in RAIL_BOUND:
        # CARD and RTP have no execution path yet. Refuse before any state change
        # rather than letting the payment run as a book transfer and fail in `_money_move`.
        refuse(
            "rail_supported",
            f"Rail {ctx.payment_rail} has no execution path yet; only "
            f"{INTERNAL_RAIL}, {', '.join(sorted(RAIL_BOUND | QUEUED_RAILS))} payments can be "
            "executed.",
        )

    _execute_rail_bound(ctx, record, recorded, now)


# --------------------------------------------------------------------------- #

def _queue_ach_entry(ctx: PaymentContext, record, recorded: list, now: datetime) -> None:
    """End the saga with the entry queued for its window. Money has not moved, the funds hold
    stays ACTIVE and the payment stays APPROVED (ACH-DR-6: no new payment status).

    The window is re-evaluated now: fraud review or an approval can finish after the Leafy
    cutoff stage 4 saw, and an entry that missed its window moves to the next one. The payment's
    `achDetails.window` is updated and the move recorded as a WARN.
    """
    # Local import: orchestrate imports routing, and this module must stay importable alone.
    from contexts.payment_orchestration import orchestrate
    from contexts.payment_orchestration.domain import ach_windows

    payment = ctx.payment_doc or {}
    ach = payment.get("achDetails") or {}
    now_et = business_clock.to_et(business_clock.ctx_now(ctx))
    effective = datetime.fromisoformat(ach["effectiveEntryDate"]).date()
    pick = ach_windows.select_window(effective, int(round(ctx.instructed_amount * 100)), now_et)
    block = orchestrate.ach_block(pick)
    assigned = ach.get("window")
    if assigned and assigned != block["window"]:
        orchestrate.restamp_ach_window(ctx, block)
        record(
            "ach_window_missed", checks.WARN,
            f"Assigned to {assigned} at stage 4, but the entry reached stage 5 after its Leafy "
            f"cut-off; it moves to {block['window']} (settles {block['settlementDate']}).",
        )
    record(
        "ach_entry_queued", checks.PASS, mode=checks.ASYNC,
        detail=f"Queued for the {block['window']} window (settles {block['settlementDate']} "
               f"{block['settlementTime']} ET). The window job batches it, builds the NACHA file "
               "and posts the origination; the payment stays APPROVED until then.",
    )
    _flush(ctx, recorded)
    ctx.stop(ctx.payment_doc)


def originate_ach_entry(ctx: PaymentContext, *, file_ref: str, execution_id: str,
                        raw_message_id: str, trace_number: str, ach_file_id: str,
                        settlement_date: str) -> dict:
    """Post one queued ACH credit at origination, after the operator acknowledged its file.

    The ACH twin of the wire path's tail: APPROVED -> SUBMITTED -> IN_PROGRESS, the customer is
    debited and the ACH clearing account (GL 1132) credited in the one ACID `_money_move`
    (Dec 3: "credits post at origination: debit customer, credit ACH clearing"), and settlement
    stays deferred to the window's settlement advice (stage 7). `_money_move` is called
    unmodified. Raises ValueError when the money cannot move; the caller records that.
    """
    now = datetime.now(timezone.utc)
    recorded: list = []
    ctx.payment_execution_id = execution_id
    ctx.payment_message_id = raw_message_id

    clearing_id = _CLEARING_ACCOUNT_BY_RAIL["ACH"]
    is_debit = ((ctx.payment_doc or {}).get("achDetails") or {}).get("direction") == "DEBIT"
    if not is_debit:
        ctx.creditor_account_ref = clearing_id
        ctx.creditor_account = ctx.collections.accounts.find_one({"accountId": clearing_id})
        if not ctx.creditor_account:
            raise ValueError(f"clearing account {clearing_id!r} not found — seed it before "
                             "originating ACH credits")

    lifecycle.advance_ctx(
        ctx, lifecycle.SUBMITTED, actor="payment-rail-service",
        reason=f"NACHA file {ach_file_id} transmitted, entry {trace_number}",
        extra={"clearing.submittedAt": now, "refs.canonicalJsonId": raw_message_id,
               "achDetails.traceNumber": trace_number},
    )
    lifecycle.advance_ctx(
        ctx, lifecycle.IN_PROGRESS, actor="payment-rail-service",
        reason=f"File acknowledged by the ACH operator ({file_ref}); settlement pending",
        extra={"clearing.networkRef": file_ref, "clearing.networkCode": "ACH",
               "clearing.statusCode": "ACK", "clearing.settlementDate": settlement_date},
    )
    if is_debit:
        # Nothing moves at origination: the customer is credited when settlement is confirmed
        # (Dec 3 stage 6, demo simplification), by `ach_settlement`.
        ctx.result = ctx.payment_doc
        detail = (f"Entry {trace_number} in {ach_file_id}: debit originated, no money has moved. "
                  "The customer is credited when the operator confirms settlement.")
    else:
        ctx.result = _money_move(ctx, settle_atomically=False)
        detail = (f"Entry {trace_number} in {ach_file_id}: customer debited, ACH clearing account "
                  f"{clearing_id} credited. Settlement follows the operator's advice for the window.")
    recorded.append(checks.check(
        STAGE, "ach_entry_originated", checks.PASS, mode=checks.SYNC, detail=detail,
        actor="payment-rail-service", at=now,
    ))
    _flush(ctx, recorded)
    return ctx.result


def _execute_internal(ctx: PaymentContext, record, recorded: list,
                      now: datetime) -> None:
    """The book transfer: no message, no artifacts, and the spec's own clearing values.

    The two SKIPs are the demo's own explanation of why an internal transfer is cheaper —
    D9's point, made by the document rather than by a slide.
    """
    strategy = ctx.execution_strategy
    record(
        "iso20022_message_generated", checks.SKIP,
        f"Rail {ctx.payment_rail} reaches no external network — a book transfer crosses no "
        "rail boundary, so no ISO 20022 message is generated (her L542).",
    )
    record(
        "canonical_payload_stored", checks.SKIP,
        "No rail message to store a canonical payload for.",
    )
    record(
        "rail_submission_acknowledged", checks.SKIP,
        "Settled on our own books — there is no rail to acknowledge the payment.",
    )
    record(
        "execution_recorded", checks.SKIP,
        "No execution artifact: the spec's own settled internal transfer records "
        "`paymentExecutionIds: []` (doc 19 B4, Q39).",
    )
    _flush(ctx, recorded)

    value_date = getattr(strategy, "value_date", None)
    lifecycle.advance_ctx(
        ctx, lifecycle.SUBMITTED,
        actor="payment-rail-service",
        reason=f"Submitted to {ctx.payment_rail} rail",
        extra={
            "clearing.submittedAt": now,
            "clearing.networkRef": INTERNAL_NETWORK_REF,
            "clearing.networkCode": INTERNAL_NETWORK_CODE,
            "clearing.settlementDate": value_date,
        },
    )
    lifecycle.advance_ctx(
        ctx, lifecycle.IN_PROGRESS,
        actor="payment-rail-service",
        reason="Rail execution started",
    )
    ctx.result = _money_move(ctx)


def _execute_rail_bound(ctx: PaymentContext, record, recorded: list,
                        now: datetime) -> None:
    """Her L544 pipeline, in her order: canonical -> mapper -> pacs.008 -> rail -> clearing."""
    payment = ctx.payment_doc or {}
    strategy = ctx.execution_strategy

    # --- both ids first, so each document carries the other's ref at insert --
    # `derive_ref` is deterministic from the oid, so pre-minting removes the only
    # forward-reference update either collection would otherwise need (her L892 asks for
    # `paymentExecutionId` on the message).
    message_oid, execution_oid = ObjectId(), ObjectId()
    message_id = derive_ref("PM", message_oid)
    execution_id = derive_ref("PE", execution_oid)

    # --- 2. iso20022_message_generated (R1, R3, R5, FR-5.2) -------------------
    # FR-5.2: the pacs.008's routing/settlement fields are read from the routingSnapshots
    # record (the immutable copy of stage 4's decision), not re-derived from the in-memory
    # strategy at execution time. Loaded via the forward pointer stage 4a stamped
    # (`refs.routingSnapshotId`); the mapper reads value date, settlement method and the
    # four agents off it, falling back to the payment doc for the standalone/test call.
    snapshot = _load_routing_snapshot(ctx, payment)
    message = pacs008.build(payment, snapshot=snapshot)
    produced = pacs008.elements(message)
    settlement_mtd = (pacs008.body(message).get("GrpHdr") or {}).get(
        "SttlmInf", {}
    ).get("SttlmMtd")
    record(
        "iso20022_message_generated", checks.PASS,
        f"{pacs008.MESSAGE_FORMAT} built at the rail boundary from the canonical payment "
        f"({len(produced)} elements, mapping {pacs008.MAPPING_VERSION}, "
        f"settlement method {settlement_mtd}).",
    )

    # --- 3. canonical_payload_stored (R7) ------------------------------------
    _insert(
        ctx, "payment_messages", execution_documents.PAYMENT_MESSAGES,
        execution_documents.payment_message(
            payment=payment,
            message=message,
            payment_execution_id=execution_id,
            settlement_mtd=settlement_mtd,
            now=now,
            oid=message_oid,
        ),
    )
    ctx.payment_message_id = message_id
    record(
        "canonical_payload_stored", checks.PASS,
        f"{message_id} holds the normalised payload, the mapping version and the "
        "transformation audit — the message/protocol representation, kept separate from "
        "the business payment (her L887-892).",
    )

    # --- 4. execution_recorded (R8) ------------------------------------------
    execution = execution_documents.payment_execution(
        payment=payment,
        strategy=strategy,
        message=message,
        payment_message_id=message_id,
        attempt=_next_attempt(ctx),
        now=now,
        oid=execution_oid,
    )
    _insert(ctx, "payment_executions", execution_documents.PAYMENT_EXECUTIONS, execution)
    ctx.payment_execution_id = execution_id
    record(
        "execution_recorded", checks.PASS,
        f"{execution_id} records attempt {execution['attempt']} against "
        f"{execution['clearingNetwork'] or ctx.payment_rail}, with the message as sent. "
        "Append-only: a repair, recall, return or retry inserts a further attempt.",
    )

    _flush(ctx, recorded)

    lifecycle.advance_ctx(
        ctx, lifecycle.SUBMITTED,
        actor="payment-rail-service",
        reason=(
            f"{pacs008.MESSAGE_FORMAT} submitted to "
            f"{getattr(strategy, 'network', None) or ctx.payment_rail}"
        ),
        extra={
            "clearing.submittedAt": now,
            "refs.canonicalJsonId": message_id,
        },
    )
    # `paymentExecutionIds` is an array because executions are append-only — so it is
    # pushed, never set. The spec's own field description says exactly that.
    ctx.collections.payments.update_one(
        {"_id": ctx.payment_oid},
        {"$push": {"refs.paymentExecutionIds": execution_id}},
    )

    # --- 5. rail_submission_acknowledged (R10, R13) --------------------------
    lever = ctx.simulated_rejection or {}
    if lever.get("point") == reject_reasons.RAIL:
        # Wire rejects D3: the demo asked the rail to refuse this message with a given code.
        reject_code = lever["reasonCode"]
        ack = RailAck(
            accepted=False, status_code="RJCT", reason=reject_reasons.text_for(reject_code),
            message_ref=f"RJCT-{payment.get('paymentId')}", simulated=True,
        )
    else:
        reject_code = gpi.REASON_INVALID_FORMAT
        ack = ctx.rail_gateway.submit(
            message,
            network=getattr(strategy, "network", None),
            payment_id=payment.get("paymentId"),
        )
    _acknowledge(ctx, execution_oid, ack, now)

    # DR-8.2 — the rail's status response is a message too: stored as an INBOUND
    # canonicalJsonStorage doc, additive to `paymentExecutions.railStatus` (which reconciliation
    # FR-8.1 still reads). Written before the refusal check so a rejection (RJCT) is recorded
    # as a status response as well. `execution` carries the request id it answers.
    _insert(
        ctx, "payment_messages", execution_documents.PAYMENT_MESSAGES,
        execution_documents.status_message(
            payment=payment, execution=execution, ack=ack, now=now,
        ),
    )

    if not ack.accepted:
        # The rail refused the message (a pacs.002 RJCT before settlement). Not the caller's
        # error and not a fraud decision. The saga terminates the payment as REJECTED, legal
        # from SUBMITTED (`lifecycle._REJECTABLE_IN_FLIGHT`), and the attempt survives on
        # `paymentExecutions` with the rail's own reason. The check is recorded before the
        # raise, per `refuse`.
        recorded.append(
            checks.check(
                STAGE, "rail_submission_acknowledged", checks.FAIL,
                detail=f"{ack.status_code}: {ack.reason}",
                actor="payment-rail-service", at=now,
            )
        )
        _flush(ctx, recorded)
        # The refusal as a pacs.002 RJCT we RECEIVED about our pacs.008 (R3). It is a message
        # record beside the attempt, not a new attempt: `attempt` is the one it answers.
        route = _route(snapshot)
        rejecting = route[1] if len(route) > 1 else {}
        received = pacs002.build_received(
            payment=payment, original_message=message,
            reason_code=reject_code,
            rejecting_bic=rejecting.get("bic"), rejecting_name=rejecting.get("name"),
            additional_info=ack.reason, now=now,
        )
        _insert(
            ctx, "payment_executions", execution_documents.PAYMENT_EXECUTIONS,
            execution_documents.status_report_execution(
                payment=payment, direction=execution_documents.RECEIVED, message=received,
                reason_code=reject_code, reason_text=ack.reason,
                message_id=pacs002.body(received)["GrpHdr"]["MsgId"],
                attempt=execution["attempt"], original_execution=execution,
                original_message_ref=execution.get("paymentMessageId"), now=now,
            ),
        )
        # GPI: the message left us (hop 1) and the first agent it reached refused it.
        # reject_at=2 is that agent's hop seq — the sender correspondent, or the creditor
        # agent on a route without one; the rail NACK is the first hop to see the message.
        gpi_tracking.track(
            ctx.collections.payments, ctx.payment_doc, now=business_clock.ctx_now(ctx),
            route=_route(snapshot), outcome=gpi.REJECTED,
            reject_at=reject_reasons.GPI_REJECT_AT.get(reject_code, 2),
            reason_code=reject_code,
        )
        raise reject_reasons.PaymentRejected(
            f"Rail rejected the payment message — {ack.status_code}: {ack.reason}",
            reason_code=reject_code,
            initiator=reject_reasons.NETWORK_OR_INTERMEDIARY,
        )

    recorded.append(
        checks.check(
            STAGE, "rail_submission_acknowledged", checks.PASS,
            detail=(
                f"{ack.status_code} from {getattr(strategy, 'network', None)} "
                f"(SIMULATED) — network reference {ack.network_ref}, "
                f"status message {ack.message_ref}."
            ),
            actor="payment-rail-service", at=now,
        )
    )
    _flush(ctx, recorded)

    if settlement_method_codes.of(payment) == settlement_method_codes.COVER:
        _execute_cover(ctx, record, recorded, payment, snapshot, execution, now)
        _flush(ctx, recorded)

    payment_doc = lifecycle.advance_ctx(
        ctx, lifecycle.IN_PROGRESS,
        actor="payment-rail-service",
        reason=(
            f"Accepted by {getattr(strategy, 'network', None) or ctx.payment_rail} "
            f"({ack.status_code}); settlement pending"
        ),
        extra={
            "clearing.networkRef": ack.network_ref,
            "clearing.networkCode": ack.network_code,
            "clearing.statusCode": ack.status_code,
            "clearing.settlementDate": ack.settlement_date
            or getattr(strategy, "value_date", None),
        },
    )

    # Stage 7 (doc 21 B1): route the external creditor's credit leg to the rail's clearing
    # account. The creditor has no Leafy Bank account (that is what `is_external_creditor`
    # means), but `_money_move` credits by `accountId` and `posting_rules` reads
    # `account.gl.accountCode`, so both need a real `accounts` doc. The clearing account IS
    # that doc — `type: NOSTRO`, `gl.accountCode: 1131`, no `customerSnapshot` (the spec's
    # `required` list omits `customerId`, so a bank-internal account is spec-conformant).
    if ctx.is_external_creditor:
        clearing_id = _CLEARING_ACCOUNT_BY_RAIL.get(ctx.payment_rail)
        if not clearing_id:
            raise ValueError(
                f"no clearing account mapped for rail {ctx.payment_rail!r}; "
                f"cannot settle an external creditor without one"
            )
        ctx.creditor_account_ref = clearing_id
        ctx.creditor_account = ctx.collections.accounts.find_one({"accountId": clearing_id})
        if not ctx.creditor_account:
            raise ValueError(
                f"clearing account {clearing_id!r} not found — seed it before "
                f"settling external {ctx.payment_rail} wires"
            )

    # Stage 7 (doc 21 B3): the money moves now — customer debited, clearing account
    # credited, `transactions` doc written, notification sent. But settlement is deferred:
    # `settle.py` owns the IN_PROGRESS → SETTLED transition once the simulated settlement
    # response arrives. The payment stays at IN_PROGRESS, which is a real wire's state
    # between submission and confirmation.
    ctx.result = _money_move(ctx, settle_atomically=not ctx.is_external_creditor)
    # GPI: our own report — forwarded to the first agent. After the money move, so a payment
    # that fails on funds never reads as SENT.
    gpi_tracking.track(
        ctx.collections.payments, ctx.payment_doc, now=business_clock.ctx_now(ctx),
        route=_route(snapshot), first_only=True,
    )


def _next_attempt(ctx: PaymentContext) -> int:
    """1-based, counted from what is already stored.

    A retry must not overwrite attempt 1 (her L862), and the count is the one thing that
    cannot be derived from the payment document — `refs.paymentExecutionIds` would do, but
    counting the collection is correct even if a push was lost.
    """
    handle = _collection(ctx, "payment_executions", execution_documents.PAYMENT_EXECUTIONS)
    if handle is None:
        return 1
    return handle.count_documents({
        "paymentId": ctx.payment_id,
        "messageType": {"$ne": execution_documents.PACS002},
        "leg": {"$ne": execution_documents.COVER_LEG},
    }) + 1


def _execute_cover(ctx: PaymentContext, record, recorded: list, payment: dict,
                   snapshot: Optional[dict], primary: dict, now: datetime) -> None:
    """The pacs.009 COV of a COVER wire: message, execution, ack, status message.

    Runs only after the pacs.008 was acknowledged, so a refused pacs.008 never leaves a cover
    message behind. It is the same attempt as the pacs.008 (`leg` COVER), carries the same UETR,
    and settles later, in stage 7. `refs.canonicalJsonId` and `ctx.payment_execution_id` stay the
    pacs.008's: the money move and the `transactions` document key off the customer message.
    """
    strategy = ctx.execution_strategy
    message_oid, execution_oid = ObjectId(), ObjectId()
    message_id = derive_ref("PM", message_oid)
    execution_id = derive_ref("PE", execution_oid)

    cover = pacs009.build(payment, snapshot=snapshot)
    chain = [h["bic"] for h in pacs009.chain(snapshot)]
    record(
        "cover_message_generated", checks.PASS,
        f"{pacs009.MESSAGE_FORMAT} COV built from the same payment ({len(pacs009.elements(cover))} "
        f"elements, mapping {pacs009.MAPPING_VERSION}), UETR shared with the pacs.008, "
        f"through {' > '.join(chain) or 'no intermediary'} (SIMULATED cover chain).",
    )
    _insert(
        ctx, "payment_messages", execution_documents.PAYMENT_MESSAGES,
        execution_documents.payment_message(
            payment=payment, message=cover, payment_execution_id=execution_id,
            settlement_mtd=pacs009.SETTLEMENT_INSTRUCTED_AGENT, now=now, oid=message_oid,
            message_type=execution_documents.PACS009,
        ),
    )
    cover_execution = execution_documents.payment_execution(
        payment=payment, strategy=strategy, message=cover, payment_message_id=message_id,
        attempt=primary["attempt"], now=now, oid=execution_oid,
        leg=execution_documents.COVER_LEG, message_type=execution_documents.PACS009,
    )
    _insert(ctx, "payment_executions", execution_documents.PAYMENT_EXECUTIONS, cover_execution)
    ctx.collections.payments.update_one(
        {"_id": ctx.payment_oid},
        {"$push": {"refs.paymentExecutionIds": execution_id}},
    )

    ack = ctx.rail_gateway.submit(
        cover, network=getattr(strategy, "network", None), payment_id=payment.get("paymentId"),
    )
    _acknowledge(ctx, execution_oid, ack, now)
    _insert(
        ctx, "payment_messages", execution_documents.PAYMENT_MESSAGES,
        execution_documents.status_message(
            payment=payment, execution=cover_execution, ack=ack, now=now,
        ),
    )
    if not ack.accepted:
        recorded.append(
            checks.check(
                STAGE, "cover_submission_acknowledged", checks.FAIL,
                detail=f"{ack.status_code}: {ack.reason}",
                actor="payment-rail-service", at=now,
            )
        )
        _flush(ctx, recorded)
        raise reject_reasons.PaymentRejected(
            f"Rail rejected the cover message — {ack.status_code}: {ack.reason}",
            reason_code=gpi.REASON_INVALID_FORMAT,
            initiator=reject_reasons.NETWORK_OR_INTERMEDIARY,
        )
    record(
        "cover_submission_acknowledged", checks.PASS,
        f"{ack.status_code} for the pacs.009 COV (SIMULATED) — {cover_execution['paymentExecutionId']}, "
        f"status message {ack.message_ref}. The cover settles in stage 7, before the beneficiary credit.",
    )


def _acknowledge(ctx: PaymentContext, execution_oid: ObjectId, ack, now: datetime) -> None:
    """The one permitted update on an execution attempt: the rail's answer to it.

    Three named fields, built by `execution_documents.acknowledge`. Anything else touching
    this collection is a bug, and the AST guard in the tests is what says so.
    """
    handle = _collection(ctx, "payment_executions", execution_documents.PAYMENT_EXECUTIONS)
    if handle is None:  # pragma: no cover - only a hand-built context lacks it
        return
    handle.update_one(
        {"_id": execution_oid},
        {"$set": execution_documents.acknowledge(ack, now=now)},
    )


def _insert(ctx: PaymentContext, attr: str, name: str, document: dict) -> None:
    """Insert-only. Neither collection has an update path except `_acknowledge`."""
    handle = _collection(ctx, attr, name)
    if handle is None:  # pragma: no cover - only a hand-built context lacks it
        return
    handle.insert_one(document)


def _collection(ctx: PaymentContext, attr: str, name: str):
    """The named handle, falling back to `db[name]`.

    Same pattern as `orchestrate._collection`: a context built before stage 5 existed carries
    neither handle, and reaching through `db` keeps it working rather than raising an
    AttributeError deep inside a stage.
    """
    collections = ctx.collections
    if collections is None:
        return None
    handle = getattr(collections, attr, None)
    if handle is not None:
        return handle
    db = getattr(collections, "db", None)
    return None if db is None else db[name]


def _load_routing_snapshot(ctx: PaymentContext, payment: dict):
    """FR-5.2 — the persisted routing decision, by the forward pointer stage 4a stamped.

    Returns the `routingSnapshots` record (`refs.routingSnapshotId`) or None when no
    collection handle is available or no pointer is set. None lets `pacs008.build` fall
    back to the payment doc + params, so a hand-built context or a test that does not reach
    stage 4 still maps a message.
    """
    handle = _collection(ctx, "routing_snapshots", "routingSnapshots")
    if handle is None:
        return None
    ref = (payment.get("refs") or {}).get("routingSnapshotId")
    if not ref:
        return None
    return handle.find_one({"routingSnapshotId": ref})


def _route(snapshot) -> list:
    """The snapshot's GPI route; [] for a legacy snapshot or none, which is never tracked."""
    snapshot = snapshot or {}
    return gpi.path_of(snapshot.get("route"), snapshot.get("clearingNetwork"))


def _flush(ctx: PaymentContext, recorded: list) -> None:
    checks.append_checks(ctx.collections.payments, ctx.payment_oid, recorded)
    recorded.clear()


def _debtor_borne_fee(ctx: PaymentContext) -> float:
    """The charge the debtor bears, for the ledger's fee leg (stage 6, doc 20 B3).

    `chargedTo` of `DEBTOR` or `SHARED` is carried. From the sending bank's ledger
    perspective, `SHAR` (shared) means the debtor's bank charges the debtor its fee — the
    creditor's half is a receivable on the receiving end, not a deduction here. Only
    `CREDITOR` is skipped: which account a creditor-borne fee debits is Doina's call (Q44),
    so it is not posted to the wrong account. Skipping is visible in the log, not silent.

    Returns 0.0 when there is no fee, which is every internal transfer: stage 3 levies a
    charge on `rail == "WIRE"` only.
    """
    total = 0.0
    skipped = []
    for fee in (ctx.payment_doc or {}).get("fees") or []:
        charged_to = fee.get("chargedTo")
        if charged_to in ("DEBTOR", "SHARED"):
            total += float(fee.get("amount") or 0.0)
        else:
            skipped.append(f"{fee.get('type')} chargedTo={charged_to}")
    if skipped:
        logger.info(
            "payment %s: %d fee(s) not carried to the ledger (%s) — creditor-borne "
            "charges do not post in phase 1 (Q44)",
            ctx.payment_id, len(skipped), "; ".join(skipped),
        )
    return total


def _money_move(ctx: PaymentContext, *, settle_atomically: bool = True) -> dict:
    c = ctx.collections
    now = ctx.now
    amount = ctx.instructed_amount

    def callback(session: ClientSession) -> dict:
        # Stage 3 reserved this amount (available -> hold). Release it, then post the debit,
        # in this one transaction. A payment with no reservation (created before reservations
        # existed) skips the release and debits as before.
        funds_reservation.release(
            c.db, ctx.payment_id, reason="Released at posting; debit follows",
            session=session, at=now,
        )
        debtor_after = c.accounts.find_one_and_update(
            {
                "accountId": ctx.debtor_account_ref,
                "balance.available": {"$gte": amount},
            },
            {
                "$inc": {
                    "balance.current": -amount,
                    "balance.available": -amount,
                    "balance.ledger": -amount,
                },
                "$set": {"balance.updatedAt": now, "updatedAt": now},
            },
            session=session,
            return_document=True,
        )
        if debtor_after is None:
            raise ValueError("Insufficient funds at settlement time.")
        creditor_after = c.accounts.find_one_and_update(
            {"accountId": ctx.creditor_account_ref},
            {
                "$inc": {
                    "balance.current": amount,
                    "balance.available": amount,
                    "balance.ledger": amount,
                },
                "$set": {"balance.updatedAt": now, "updatedAt": now},
            },
            session=session,
            return_document=True,
        )
        # A no-match here means the debit committed and the credit did not — money
        # destroyed. The clearing-account routing in `run` makes this unreachable for
        # external wires (it resolves the clearing account before this callback), and a
        # matched creditor makes it unreachable for internal transfers. This assertion is
        # what keeps it that way: it aborts the transaction instead of silently succeeding.
        # Never remove it to "handle" a missing creditor.
        if creditor_after is None:
            raise ValueError(
                f"Creditor account {ctx.creditor_account_ref} did not match at settlement "
                "time — the money move was rolled back."
            )

        txn_doc = documents.transaction_doc(
            payment_oid=ctx.payment_oid,
            payment_id=ctx.payment_id,
            debtor_account=ctx.debtor_account,
            debtor_customer=ctx.debtor_customer,
            creditor_account=ctx.creditor_account,
            creditor_customer=ctx.creditor_customer,
            debtor_after=debtor_after,
            amount=amount,
            currency=ctx.instructed_currency,
            payment_rail=ctx.payment_rail,
            txn_code=ctx.txn_code,
            is_internal=ctx.is_internal,
            payment_execution_id=ctx.payment_execution_id,
            fee_amount=_debtor_borne_fee(ctx),
            fee_currency=ctx.instructed_currency,
            now=now,
        )
        c.transactions.insert_one(txn_doc, session=session)

        notif_docs = documents.build_notifications(
            payment_oid=ctx.payment_oid,
            payment_id=ctx.payment_id,
            txn_id=txn_doc["txnId"],
            debtor_account=ctx.debtor_account,
            creditor_account=ctx.creditor_account,
            debtor_customer=ctx.debtor_customer,
            debtor_after=debtor_after,
            amount=amount,
            currency=ctx.instructed_currency,
            payment_rail=ctx.payment_rail,
            is_internal=ctx.is_internal,
            now=now,
        )
        if notif_docs:
            c.notifications.insert_many(notif_docs, session=session)

        if settle_atomically:
            # A book transfer settles in the same atomic unit as the money move — the
            # balances and the SETTLED state can never be observed apart (doc 21 B3).
            return lifecycle.advance_ctx(
                ctx, lifecycle.SETTLED,
                actor="transactions-service",
                reason="Book transfer settled",
                session=session,
                extra={"clearing.settledAt": now},
            )
        # An external wire's money has moved (customer debited, clearing account credited)
        # but settlement is deferred — `settle.py` owns the IN_PROGRESS → SETTLED transition
        # once the simulated settlement response arrives (doc 21 B3). The payment stays at
        # IN_PROGRESS, which is a real wire's state between submission and confirmation.
        return ctx.payment_doc

    with c.db.client.start_session() as session:
        return session.with_transaction(callback)
