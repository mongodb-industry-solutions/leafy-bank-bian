"""Stage 4a — payment orchestration.

BIAN PaymentOrchestration (SD 48782). Verified against the v14 landscape: the SD exists and
carries **no published semantic API**, so D8 governs its URL (`POST
/PaymentOrchestration/Initiate`) and the two documents it writes are ours to shape
(doc 18 B1, Q28).

Doina L487: orchestration decides **how** to execute within the rail the customer already
chose in stage 1 — never which rail. `rail` is read here and never written, and
`test_orchestration_never_changes_the_rail` holds that line (R1).

Reads  ctx: payment_doc, payment_rail, priority, instructed_amount/currency,
            requested_execution_date, reference_data, is_external_creditor,
            payment_oid, current_state, collections
Writes ctx: current_state -> ROUTED; execution_strategy, routing_snapshot_id, warehoused;
            `routingSnapshots` (insert-only); `payments.wireDetails.network`,
            `payments.correspondent.{correspondentBic,intermediaryBic,instructedAgentBic}`,
            `payments.refs.routingSnapshotId`; six `payments.checks[]` entries

## What refuses here, and what warns

The stage-3 rule carries forward (doc 17 B7): **we refuse on the caller's error, warn on
ours.** Orchestration owns almost no caller error — by the time it runs, stage 3 has
already refused everything structurally wrong — so the only refusal here is a payment with
no viable execution path at all. A thin correspondent table, a missing directory row, a
missed cut-off: all WARN. One absent reference row must not fail every international wire
(the 2026-07-01 lesson on permanent vs transient failure).

## The warehouse halt

Her L536 Key Feature is *"Manage scheduled payments (Payment Warehousing - Release)"*. A
future-dated payment is routed, recorded, and then **held at ROUTED** via `ctx.stop()` —
the same mechanism stage 5's external-creditor halt uses. The release scheduler is
deliberately deferred (doc 18 B9): a new interval worker is the most defect-prone surface
in this repo, and the hold is what makes the captured date mean something.

⚠️ **A future-dated payment therefore never reaches the GL.** The manual gate must use a
same-day `requestedExecutionDate`, or it will look like a regression.
"""

from __future__ import annotations

import dataclasses
import logging
from datetime import date, datetime

from contexts.payment_order_initiation.domain import bank_identity, checks, lifecycle
from contexts.payment_orchestration.domain import ach_windows, cutoff_policy, documents, routing
from process.payment_context import PaymentContext
from shared import business_clock
from shared import settlement_method as settlement_method_codes

STAGE = "4 orchestrate"

logger = logging.getLogger(__name__)


def run(ctx: PaymentContext) -> None:
    now = business_clock.ctx_now(ctx)
    now_et = business_clock.to_et(now)
    recorded: list = []
    payment = ctx.payment_doc or {}

    def record(name: str, result: str, detail: str, *, mode: str = checks.SYNC) -> None:
        recorded.append(
            checks.check(STAGE, name, result, mode=mode, detail=detail,
                         actor="orchestration-service", at=now)
        )

    def refuse(name: str, detail: str) -> None:
        """Record, flush, then raise — the flush must precede the raise.

        The saga catches `ValueError` and marks the payment REJECTED, so a check written
        after that point would never exist. Same shape as stage 2's `authenticate.refuse`
        and stage 3's `validation.refuse`.
        """
        record(name, checks.FAIL, detail)
        _flush(ctx, recorded)
        raise ValueError(detail)

    creditor = payment.get("creditor") or {}
    wire = payment.get("wireDetails") or {}

    # --- 1. execution_strategy_selected (R2, R3) -----------------------------
    try:
        strategy = routing.decide(
            rail=ctx.payment_rail,
            wire_type=wire.get("wireType"),
            priority=payment.get("priority") or ctx.priority,
            amount=payment.get("amount") or ctx.instructed_amount,
            currency=payment.get("currency") or ctx.instructed_currency,
            creditor_country=creditor.get("bankCountry"),
            creditor_bic=creditor.get("bic"),
            requested_execution_date=ctx.requested_execution_date,
            now=now_et.date(),
            now_hour_et=now_et.hour,
            settlement_method=settlement_method_codes.of(payment),
        )
    except routing.CoverUnavailable as exc:
        refuse("execution_strategy_selected", str(exc))
    ach_block = None
    if ctx.payment_rail == "ACH":
        strategy, ach_block = _select_ach_window(ctx, payment, strategy, now_et, record)
    ctx.execution_strategy = strategy

    if strategy.strategy is None:  # pragma: no cover - `decide` is total by construction
        refuse(
            "execution_strategy_selected",
            f"No execution strategy exists for rail {ctx.payment_rail}.",
        )
    record(
        "execution_strategy_selected", checks.PASS,
        f"{strategy.strategy} at {strategy.cost_rank} relative cost. {strategy.rationale}",
    )

    # --- 2. clearing_network_selected (R25) ----------------------------------
    # `wireDetails.network` is wire-only, and the contract already reserves it for this
    # stage: `api_models.py` rejects a caller-supplied value as "a routing decision made in
    # stage 4". This is where that promise is kept.
    updates: dict = {}
    if strategy.network:
        updates["wireDetails.network"] = strategy.network
        record(
            "clearing_network_selected", checks.PASS,
            f"{strategy.network} selected for a {wire.get('wireType') or ctx.payment_rail} "
            f"payment. Value date {strategy.value_date}.",
        )
    else:
        record(
            "clearing_network_selected", checks.SKIP,
            f"Rail {ctx.payment_rail} addresses no clearing network — "
            f"{strategy.strategy}.",
        )

    # --- 3. correspondent_resolved (R26) — WARN on a miss, never a refusal ---
    resolved_correspondent = _resolve_correspondent(ctx, strategy, record)
    # A COVER wire's pacs.008 goes direct to the beneficiary bank: no intermediary agent and
    # no instructed correspondent on it. The correspondents appear on the pacs.009 chain, which
    # reads the snapshot's COVER_INTERMEDIARY hops.
    cover = strategy.settlement_method == settlement_method_codes.COVER
    if strategy.correspondent_bic:
        updates["correspondent.correspondentBic"] = strategy.correspondent_bic
        # An intermediary hop exists only when our correspondent is NOT the beneficiary's
        # own bank. When they are the same institution the payment lands in one hop, and
        # stamping an intermediary would describe a hop that does not happen.
        if not cover and (creditor.get("bic") or "").upper() != strategy.correspondent_bic.upper():
            updates["correspondent.intermediaryBic"] = strategy.correspondent_bic
    # The first hop out of Leafy Bank (GPI plan §1b). A NEW field on purpose:
    # `correspondentBic` keeps meaning the country correspondent, which reconciliation and
    # the chargePolicy fee evidence key on.
    if strategy.sender_correspondent_bic and not cover:
        updates["correspondent.instructedAgentBic"] = strategy.sender_correspondent_bic
    route = _resolve_route(ctx, strategy, creditor)

    # --- 4. within_cutoff (R2's cut-off input) -------------------------------
    if ctx.payment_rail == "ACH":
        pass  # `_select_ach_window` recorded the window's own cut-off check
    elif strategy.cutoff_hour_et is None:
        record(
            "within_cutoff", checks.SKIP,
            f"{strategy.network or strategy.strategy} has no cut-off window.",
        )
    elif strategy.within_cutoff:
        record(
            "within_cutoff", checks.PASS,
            f"Submitted before the {strategy.cutoff_hour_et:02d}:00 ET "
            f"{strategy.network} cut-off; value date {strategy.value_date}.",
        )
    else:
        record(
            "within_cutoff", checks.WARN,
            f"Past the {strategy.cutoff_hour_et:02d}:00 ET {strategy.network} cut-off — "
            f"value date rolls to {strategy.value_date}.",
        )

    # --- 5. routing_snapshot_written (R7) -----------------------------------
    snapshot = documents.routing_snapshot(
        payment=payment,
        strategy=strategy,
        resolved_correspondent=resolved_correspondent,
        now=now,
        route=route,
        ach=ach_block,
    )
    if ach_block is not None:
        updates.update({f"achDetails.{k}": ach_block[k]
                        for k in ("window", "settlementDate", "overLimit")})
    _insert_snapshot(ctx, snapshot)
    ctx.routing_snapshot_id = snapshot["routingSnapshotId"]
    updates["refs.routingSnapshotId"] = snapshot["routingSnapshotId"]
    record(
        "routing_snapshot_written", checks.PASS,
        f"{snapshot['routingSnapshotId']} records the network, the beneficiary agent and "
        "the correspondent as selected at this moment. Immutable — never updated.",
    )

    # --- 6. warehoused_for_release (R18) ------------------------------------
    ctx.warehoused = _is_future_dated(ctx, now)
    if ctx.warehoused:
        record(
            "warehoused_for_release", checks.PASS, mode=checks.ASYNC,
            detail=(
                f"Requested execution date {ctx.requested_execution_date} is in the "
                "future — the payment is routed and warehoused, awaiting release. "
                "Release is not automated in Phase 1 (doc 18 B9)."
            ),
        )
    else:
        record(
            "warehoused_for_release", checks.SKIP,
            "Same-day execution — no warehousing.",
        )

    # --- 7. cutoff_window (tagged payments only, cutoff plan A2 D3) ------------
    # Untagged payments get no new check: `within_cutoff` above stays their whole story.
    cutoff_block = None
    if ctx.clock_run_id and not ctx.warehoused:
        cutoff_block = _cutoff_block(ctx, payment, now)
    if cutoff_block is not None:
        if cutoff_block["phaseAtCheck"] == cutoff_policy.BEFORE_INTERNAL:
            record("cutoff_window", checks.PASS,
                   f"Before the {cutoff_block['wireType']} internal cut-off "
                   f"({_et_hhmm(cutoff_block['internalCutoffAt'])} ET).")
        else:
            record("cutoff_window", checks.WARN,
                   f"Past the {cutoff_block['wireType']} internal cut-off "
                   f"({_et_hhmm(cutoff_block['internalCutoffAt'])} ET); external cut-off "
                   f"{_et_hhmm(cutoff_block['externalCutoffAt'])} ET — held at "
                   "CUTOFF_EXCEPTION for an expedite or next-value-date decision.")
        updates.update({f"cutoff.{k}": v for k, v in cutoff_block.items()})

    _flush(ctx, recorded)

    if cutoff_block is not None and cutoff_block["phaseAtCheck"] != cutoff_policy.BEFORE_INTERNAL:
        updates.update({"cutoff.trippedAt": now, "cutoff.resumeFrom": "4a"})
        lifecycle.advance_ctx(
            ctx, lifecycle.CUTOFF_EXCEPTION,
            actor="orchestration-service",
            reason=f"Past the {cutoff_block['wireType']} internal cut-off; awaiting a "
                   "cut-off decision.",
            extra=updates,
        )
        ctx.stop(ctx.payment_doc)
        return

    payment_doc = lifecycle.advance_ctx(
        ctx, lifecycle.ROUTED,
        actor="orchestration-service",
        reason=(
            f"Execution path resolved within the {ctx.payment_rail} rail: "
            f"{strategy.strategy}"
            + (f" via {strategy.network}" if strategy.network else "")
        ),
        extra=updates,
    )

    if ctx.warehoused:
        # Held here on purpose. Authorization (4b) is what commits the bank, and committing
        # to execute a payment days before its value date would be a fiction.
        ctx.stop(payment_doc)


# --------------------------------------------------------------------------- #

def _resolve_correspondent(ctx, strategy, record):
    """Look the chosen correspondent up in the directory. A miss is a WARN.

    The routing decision is made without this lookup — `routing.decide` is pure and picks
    the correspondent from its own (SIMULATED) table. This call *verifies* the choice
    against `correspondentBanks` and enriches the snapshot with the resolved row, so a
    snapshot is self-contained. That ordering matters: routing must not fail because a
    directory row is missing.
    """
    if not strategy.requires_correspondent:
        record(
            "correspondent_resolved", checks.SKIP,
            f"{strategy.strategy} needs no correspondent — "
            f"{'domestic' if strategy.network else 'intrabank'} settlement.",
        )
        return None

    if not strategy.correspondent_bic:
        record(
            "correspondent_resolved", checks.WARN,
            "No correspondent is configured for this destination country. SWIFT was "
            "selected without a named correspondent; the routing snapshot records the "
            "gap rather than inventing a relationship.",
        )
        return None

    bank = ctx.reference_data.bank_by_bic(strategy.correspondent_bic)
    if bank is None:
        record(
            "correspondent_resolved", checks.WARN,
            f"Correspondent {strategy.correspondent_bic} is not in the bank directory. "
            "The routing decision stands; the snapshot records it as unresolved.",
        )
        return None

    record(
        "correspondent_resolved", checks.PASS,
        f"{strategy.correspondent_bic} ({bank.bank_name}, {bank.bank_country}) resolved "
        "from the bank directory. SIMULATED correspondent relationship — no nostro "
        "account data exists in the model (Q28).",
    )
    return {"bankName": bank.bank_name, "country": bank.bank_country}


def _resolve_route(ctx, strategy, creditor: dict) -> list:
    """Copy each hop's directory facts onto the route, by value, for the snapshot.

    A directory miss is logged as a WARN and leaves the hop with null name/country and
    `gpiMember: false` — the decision stands, exactly as in `_resolve_correspondent`. No new
    check is recorded: stage 4's check list is a fixed contract, and the correspondent miss
    that matters to an operator is already `correspondent_resolved`.
    """
    hops = []
    for hop in strategy.route:
        bank = ctx.reference_data.bank_by_bic(hop.bic) if ctx.reference_data else None
        if bank is None:
            logger.warning(
                "route hop %s %s is not in the bank directory — recorded unresolved",
                hop.role, hop.bic,
            )
        name, country = _hop_fallback(hop, creditor)
        entry = {
            "seq": hop.seq,
            "role": hop.role,
            "bic": hop.bic,
            "bankName": bank.bank_name if bank else name,
            "country": bank.bank_country if bank else country,
            "gpiMember": bool(bank and bank.gpi_member),
        }
        if hop.keyed_by:
            entry["keyedBy"] = hop.keyed_by
        hops.append(entry)
    return hops


def _hop_fallback(hop, creditor: dict) -> tuple:
    """Name/country the payment itself already knows, for the two ends of the route."""
    if hop.role == routing.DEBTOR_AGENT:
        return bank_identity.OUR_BANK_NAME, bank_identity.OUR_BANK_COUNTRY
    if hop.role == routing.CREDITOR_AGENT:
        return creditor.get("bankName"), creditor.get("bankCountry")
    return None, None


def _insert_snapshot(ctx, snapshot: dict) -> None:
    """Insert-only. There is no update path to this collection, by design (documents.py)."""
    collection = _collection(ctx, "routing_snapshots", documents.ROUTING_SNAPSHOTS)
    if collection is None:  # pragma: no cover - only a hand-built context lacks it
        return
    collection.insert_one(snapshot)


def _collection(ctx, attr: str, name: str):
    """The named handle, falling back to `db[name]`.

    A context built before stage 4 existed carries neither handle; reaching through `db`
    keeps such a context working rather than raising an AttributeError deep in a stage.
    """
    collections = ctx.collections
    if collections is None:
        return None
    handle = getattr(collections, attr, None)
    if handle is not None:
        return handle
    db = getattr(collections, "db", None)
    return None if db is None else db[name]


def _is_future_dated(ctx, now: datetime) -> bool:
    # An ACH entry is never warehoused: its window is the warehouse. A future-dated entry is
    # simply queued for its own date's next-day window.
    if ctx.payment_rail == "ACH":
        return False
    requested = ctx.requested_execution_date
    return bool(requested and requested > now.date())


def _select_ach_window(ctx, payment: dict, strategy, now_et: datetime, record):
    """Stage 4 for ACH: standard or Same Day, from the effective date, the amount and the clock.

    An entry dated today or earlier is eligible for Same Day ACH. Over the same-day limit it is
    NOT refused and NOT split: it settles next-day (`overLimit`). Returns the strategy carrying
    the chosen window and the `ach` block stored on the routing snapshot and the payment.
    """
    ach = payment.get("achDetails") or {}
    effective = date.fromisoformat(ach.get("effectiveEntryDate") or now_et.date().isoformat())
    amount_cents = int(round(ctx.instructed_amount * 100))
    pick = ach_windows.select_window(effective, amount_cents, now_et)
    config = ach_windows.DEFAULT_CONFIG
    window = config.window(pick["window"])
    position = ach_windows.window_position(window, now_et, config)
    block = ach_block(pick)
    strategy = dataclasses.replace(
        strategy,
        strategy=routing.ACH_SAME_DAY_WINDOW if pick["sameDay"] else routing.ACH_NEXT_DAY_WINDOW,
        value_date=block["settlementDate"], within_cutoff=position["status"] == ach_windows.OPEN,
        rationale=(f"{window.label}: settles {block['settlementTime']} ET on "
                   f"{block['settlementDate']}; Leafy cut-off {block['leafyCutoff']} ET, "
                   f"FedACH deadline {block['fedachDeadline']} ET."),
    )
    detail = strategy.rationale
    if pick["reasons"]:
        record("ach_window_selected", checks.WARN,
               f"{detail} Eligible for Same Day ACH but "
               f"{', '.join(r.lower().replace('_', ' ') for r in pick['reasons'])}: next-day.")
    else:
        record("ach_window_selected", checks.PASS, detail)

    eligible = effective <= now_et.date()
    limit_cents = config.same_day_limit_cents(now_et.date())
    if pick["overLimit"]:
        record("ach_same_day_limit", checks.WARN,
               f"{amount_cents / 100:,.2f} exceeds the same-day limit of {limit_cents / 100:,.2f}. "
               "Not rejected and not split: the operator settles it next-day.")
    elif eligible:
        record("ach_same_day_limit", checks.PASS,
               f"{amount_cents / 100:,.2f} is within the same-day limit of {limit_cents / 100:,.2f}.")
    else:
        record("ach_same_day_limit", checks.SKIP,
               f"Dated {effective.isoformat()}, a future date: next-day settlement, the same-day "
               "limit does not apply.")

    if position["status"] == ach_windows.OPEN:
        record("within_cutoff", checks.PASS,
               f"{position['minutesToLeafyCutoff']} minute(s) before the {window.label} "
               f"Leafy cut-off ({block['leafyCutoff']} ET).")
    else:
        record("within_cutoff", checks.WARN,
               f"Past the {window.label} Leafy cut-off ({block['leafyCutoff']} ET); the entry "
               f"settles {block['settlementDate']}.")
    return strategy, block


def restamp_ach_window(ctx, block: dict) -> None:
    """Stage 5 moved an entry to a later window: record it on the payment. The routing snapshot
    stays as stage 4 decided it (immutable); this is the payment's current window."""
    ctx.collections.payments.update_one({"_id": ctx.payment_oid}, {"$set": {
        "achDetails.window": block["window"],
        "achDetails.settlementDate": block["settlementDate"],
        "achDetails.overLimit": block["overLimit"],
    }})


def ach_block(pick: dict) -> dict:
    """`select_window`'s answer in a stored, JSON-safe shape."""
    return {
        "window": pick["window"], "sameDay": pick["sameDay"], "overLimit": pick["overLimit"],
        "settlementDate": pick["settlementDate"].isoformat(),
        "settlementTime": pick["settlementTime"].strftime("%H:%M"),
        "leafyCutoff": pick["leafyCutoff"].strftime("%H:%M"),
        "fedachDeadline": pick["fedachDeadline"].strftime("%H:%M"),
        "reasons": list(pick["reasons"]),
    }


def _cutoff_block(ctx, payment: dict, now: datetime):
    """The `payments.cutoff{}` facts for a tagged wire with a window, or None."""
    window = cutoff_policy.window_for(
        rail=ctx.payment_rail,
        wire_type=(payment.get("wireDetails") or {}).get("wireType"),
        currency=payment.get("currency") or ctx.instructed_currency,
    )
    if window is None:
        return None
    today = business_clock.to_et(now).date()
    return {
        "wireType": window.wire_type,
        "internalCutoffAt": cutoff_policy.cutoff_at(window, business_date=today, which="internal"),
        "externalCutoffAt": cutoff_policy.cutoff_at(window, business_date=today, which="external"),
        "phaseAtCheck": cutoff_policy.phase(window, at=now),
    }


def _et_hhmm(at: datetime) -> str:
    return business_clock.to_et(at).strftime("%H:%M")


def _flush(ctx: PaymentContext, recorded: list) -> None:
    checks.append_checks(ctx.collections.payments, ctx.payment_oid, recorded)
    recorded.clear()
