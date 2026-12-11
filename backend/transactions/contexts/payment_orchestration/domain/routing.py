"""Stage 4a — the execution-strategy decision. Pure.

BIAN PaymentOrchestration (SD 48782 — no published semantic API, so D8 governs the URL and
this shape is ours; doc 18 B1, Doina Q28).

Doina L487: *"Because the customer already selected the rail in Stage 1, orchestration's job
here is to determine **how** to execute within that rail, not which rail to use."* So `rail`
is an **input** here and never an output — `test_orchestration_never_changes_the_rail` holds
that line, and R1 is the whole reason this module returns a `network` rather than a `rail`.

Her L489 lists seven inputs: *"urgency · amount · destination · currency · customer
preference · cost · cut-off time"*. Four exist on the payment (`priority`, `amount`,
destination via `creditor.bic`/country, `currency`); **cost** and **cut-off** are decided
here, from the tables below; **customer preference** has no home anywhere in the model and is
deferred with a reason (doc 18 B5, Q32). Inventing a preference field would be the
2026-04-24 `bian-mapping` mistake.

No I/O, no clock, no `ctx`: `decide()` takes values and returns a dataclass. The one lookup
that needs a database — does the chosen correspondent actually exist in the directory — is
the caller's job, through the `ReferenceData` port. Deciding *that* a correspondent is
needed is a routing decision; resolving *which* row backs it is reference data.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from contexts.payment_order_initiation.domain import bank_identity
from shared import settlement_method as settlement_method_codes

# --- the enums we may emit ----------------------------------------------------
# Sourced from the spec, never hand-rolled (defect 2026-04-28). `wireDetails.network`:
#   ["FEDWIRE", "CHIPS", "SWIFT", "LYNX", "SEPA"]
# `test_every_network_this_module_can_emit_is_in_the_spec_enum` asserts it against the file
# rather than trusting this comment.
FEDWIRE = "FEDWIRE"
CHIPS = "CHIPS"
SWIFT = "SWIFT"

# Strategy labels. Not a spec enum — nothing in the canonical model names an execution
# strategy (doc 18 B1) — so these live here and are recorded on `routingSnapshots`.
BOOK_TRANSFER = "BOOK_TRANSFER"
FEDWIRE_RTGS = "FEDWIRE_RTGS"
CHIPS_NETTED = "CHIPS_NETTED"
SWIFT_CORRESPONDENT = "SWIFT_CORRESPONDENT"
ACH_STANDARD_WINDOW = "ACH_STANDARD_WINDOW"
# Stage 4 picks one of these from `ach_windows.select_window` (orchestrate); `decide` stays
# pure and cannot, because the window depends on the clock and the amount.
ACH_SAME_DAY_WINDOW = "ACH_SAME_DAY_WINDOW"
ACH_NEXT_DAY_WINDOW = "ACH_NEXT_DAY_WINDOW"
RTP_INSTANT = "RTP_INSTANT"

# Relative cost, not a price. Phase 1 has no pricing service and inventing one would be a
# fabricated number in front of an audience; a rank is defensible and still lets
# orchestration say *why* it chose (her L489 lists cost as an input).
COST_LOW = "LOW"
COST_MEDIUM = "MEDIUM"
COST_HIGH = "HIGH"

URGENT_PRIORITIES = frozenset({"URGENT", "HIGH"})

# Demo cut-off times, in US Eastern, expressed as an hour for legibility. Real hubs hold a
# per-network calendar; this is a constant table and says so. `None` = no cut-off (a book
# transfer posts on our own ledger; SWIFT store-and-forward accepts around the clock).
_CUTOFF_HOUR_ET = {
    FEDWIRE: 18,   # Fedwire Funds Service closes 18:00 ET for customer transfers
    CHIPS: 17,     # CHIPS stops accepting new payment orders late afternoon
    SWIFT: None,
}

# Our nostro-holding agent in each destination country. These BICs MUST exist in the seeded
# `correspondentBanks` BIC_DIRECTORY, and
# `test_every_correspondent_resolves_against_the_bank_seed` asserts exactly that — the same
# parity-test pattern the frontend autofill pool uses, so the table cannot drift from the
# directory it names.
#
# ⚠️ SIMULATED. No correspondent-relationship or nostro-account data exists anywhere in the
# canonical model (doc 18 B5: zero matches for `nostro` / `settlementAccount` across the
# whole `payments` tree), so this is a demo table, labelled as one in every rationale it
# produces. Q28 asks Doina to ratify it alongside the `routingSnapshots` shape.
_CORRESPONDENT_BY_COUNTRY = {
    "GB": "BARCGB22",
    "DE": "DEUTDEFF",
    "CH": "UBSWCHZH",
    "CA": "ROYCCAT2",
}

# Our USD clearing correspondent: the first hop of every SWIFT wire we send in USD (GPI plan
# decision 4). Keyed by currency because it is the currency's correspondent, not the
# destination's. A currency missing here gets no sender-correspondent hop — today's
# behaviour for non-USD (decision 5). ⚠️ SIMULATED, like the table above, and covered by the
# same seed parity test through `route_bics()`.
_SENDER_CORRESPONDENT_BY_CURRENCY = {"USD": "CHASUS33"}

# `routingSnapshots.route[].role`. COVER_INTERMEDIARY is a bank on the pacs.009 COV leg's chain.
# A COVER wire's route holds those hops instead of SENDER_CORRESPONDENT / INTERMEDIARY, because
# the correspondents carry the funds, not the pacs.008 (which goes direct to the beneficiary bank).
DEBTOR_AGENT = "DEBTOR_AGENT"
SENDER_CORRESPONDENT = "SENDER_CORRESPONDENT"
INTERMEDIARY = "INTERMEDIARY"
COVER_INTERMEDIARY = "COVER_INTERMEDIARY"
CREDITOR_AGENT = "CREDITOR_AGENT"

# A domestic wire has no correspondent chain, so a domestic COVER funds through our own
# currency correspondent (`_SENDER_CORRESPONDENT_BY_CURRENCY`). ⚠️ SIMULATED, a demo convention
# and not a Fedwire/CHIPS rule; the key names it in the hop and the rationale.
DOMESTIC_COVER_KEY = "DOMESTIC_COVER"


class CoverUnavailable(ValueError):
    """A COVER wire has no funding chain to carry the pacs.009. The caller refuses the payment:
    silently sending it SERIAL would not be what the customer asked for."""


@dataclass(frozen=True)
class RouteHop:
    """One institution on the payment's path. Names and GPI membership are reference data,
    resolved by the caller — `decide()` stays pure."""

    seq: int
    role: str
    bic: str
    keyed_by: Optional[str] = None


@dataclass(frozen=True)
class ExecutionStrategy:
    """How this payment will be executed, within the rail the customer already chose.

    `network` is `None` for every rail except WIRE: `wireDetails.network` is a wire-only
    field, and stamping a clearing network onto a book transfer would be inventing
    interbank addressing for a payment that has none — the same reasoning that gated
    `INTERBANK_RAILS` in stage 3's enrichment.
    """

    strategy: str
    network: Optional[str]
    cost_rank: str
    requires_correspondent: bool
    correspondent_bic: Optional[str]
    cutoff_hour_et: Optional[int]
    within_cutoff: bool
    value_date: Optional[str]
    rationale: str
    # Defaults keep the snapshot-reconstruction call sites (payments_service) valid: a
    # reconstructed strategy carries no route.
    route: tuple = ()
    sender_correspondent_bic: Optional[str] = None
    settlement_method: str = settlement_method_codes.SERIAL


def decide(
    *,
    rail: str,
    wire_type: Optional[str],
    priority: str,
    amount: float,
    currency: str,
    creditor_country: Optional[str],
    creditor_bic: Optional[str],
    requested_execution_date: Optional[date],
    now: date,
    now_hour_et: int,
    settlement_method: str = settlement_method_codes.SERIAL,
) -> ExecutionStrategy:
    """Pick the execution strategy. Total: every rail returns something, except a COVER wire
    with no funding chain, which raises `CoverUnavailable`.

    `now_hour_et` is passed in rather than read from a clock so the cut-off branch is
    testable without freezing time.
    """
    urgent = priority in URGENT_PRIORITIES

    if rail == "WIRE":
        strategy, network, cost, rationale = _wire(
            wire_type=wire_type, urgent=urgent, amount=amount, currency=currency
        )
    elif rail == "ACH":
        # The placeholder row. Stage 4 (`orchestrate._select_ach_window`) replaces the label,
        # value date and rationale with the window `ach_windows.select_window` chose.
        strategy, network, cost = ACH_STANDARD_WINDOW, None, COST_LOW
        rationale = "ACH entries settle net in a FedACH window chosen at stage 4."
    elif rail == "RTP":
        strategy, network, cost = RTP_INSTANT, None, COST_MEDIUM
        rationale = "Instant rail; the network lives on `rtp.network`, not `wireDetails`."
    else:
        # INTERNAL, and anything else the rail enum grows. A book transfer between two
        # accounts we hold reaches no clearing network at all.
        strategy, network, cost = BOOK_TRANSFER, None, COST_LOW
        rationale = (
            "Both accounts are held at Leafy Bank, so the payment posts on our own ledger "
            "and reaches no clearing system."
        )
    # FR-4.2: the rail-selection fallback (an untyped back-office/API intake with no
    # explicit rail) is intentionally OUT OF SCOPE for Phase 1. The Aug 27 doc
    # (L534) calls it "the exception path, not the primary Phase 1 flow" and marks it
    # "TBD — Agentic opportunity." `rail` is required on the request
    # (`api_models.py:174`, `extra="forbid"`), so a payment without a rail 422s
    # before the saga starts — the fallback is unreachable by construction. The
    # `else` branch above covers INTERNAL and any future rail, not the untyped case.

    correspondent_bic = None
    sender_correspondent_bic = None
    route: tuple = ()
    requires_correspondent = network == SWIFT
    if requires_correspondent:
        sender_correspondent_bic = _SENDER_CORRESPONDENT_BY_CURRENCY.get(
            (currency or "").upper()
        )
        # Paying CHASUS33's own customer: the beneficiary bank IS our USD correspondent, so
        # there is no separate first hop (and InstdAgt falls back to the creditor's bank).
        if sender_correspondent_bic and creditor_bic and (
                sender_correspondent_bic.upper() == creditor_bic.upper()):
            sender_correspondent_bic = None
        if sender_correspondent_bic:
            rationale += (
                f" Leaves Leafy Bank through our {currency.upper()} correspondent "
                f"{sender_correspondent_bic}."
            )
        correspondent_bic = _CORRESPONDENT_BY_COUNTRY.get((creditor_country or "").upper())
        if correspondent_bic:
            same = bool(creditor_bic) and correspondent_bic.upper() == creditor_bic.upper()
            rationale += (
                f" The beneficiary bank is our direct correspondent in "
                f"{creditor_country}, so no intermediary hop is required."
                if same
                else f" Routed through our {creditor_country} correspondent "
                     f"{correspondent_bic} as intermediary."
            )
        else:
            # Not a refusal. A thin correspondent table must not fail every international
            # wire — the caller records a WARN (doc 17 B7's rule, carried forward).
            where = creditor_country or "the destination country"
            rationale += (
                f" No correspondent is configured for {where}; SWIFT selected without a "
                "named correspondent."
            )
        route = _route(
            sender_correspondent_bic=sender_correspondent_bic,
            correspondent_bic=correspondent_bic,
            currency=currency,
            creditor_country=creditor_country,
            creditor_bic=creditor_bic,
        )

    cover = rail == "WIRE" and settlement_method == settlement_method_codes.COVER
    if cover:
        chain = _cover_chain(
            network=network, currency=currency, creditor_country=creditor_country,
            creditor_bic=creditor_bic, sender_correspondent_bic=sender_correspondent_bic,
            correspondent_bic=correspondent_bic,
        )
        if not chain:
            raise CoverUnavailable(
                "Cover settlement needs a correspondent to carry the pacs.009, and this "
                "payment has none: the beneficiary bank "
                f"{creditor_bic or '(unknown)'} is itself our correspondent for this payment. "
                "Send it SERIAL."
            )
        rationale += (
            " Settlement method COVER: the pacs.008 goes direct to the beneficiary bank and a "
            "pacs.009 COV carries the funds through "
            + ", ".join(bic for bic, _ in chain) + " (SIMULATED cover chain)."
        )
        route = _cover_route(chain, creditor_bic=creditor_bic)

    cutoff_hour = _CUTOFF_HOUR_ET.get(network) if network else None
    within_cutoff = cutoff_hour is None or now_hour_et < cutoff_hour

    return ExecutionStrategy(
        strategy=strategy,
        network=network,
        cost_rank=cost,
        requires_correspondent=requires_correspondent,
        correspondent_bic=correspondent_bic,
        cutoff_hour_et=cutoff_hour,
        within_cutoff=within_cutoff,
        value_date=_value_date(
            requested_execution_date, now=now, within_cutoff=within_cutoff
        ),
        rationale=rationale,
        route=route,
        sender_correspondent_bic=sender_correspondent_bic,
        settlement_method=settlement_method_codes.COVER if cover
        else settlement_method_codes.SERIAL,
    )


def _cover_chain(*, network, currency, creditor_country, creditor_bic,
                 sender_correspondent_bic, correspondent_bic) -> list:
    """The banks that carry a COVER wire's funds, in order, as `(bic, keyed_by)`.

    Cross-border: the same sender and country correspondents a SERIAL wire would pass through.
    Domestic: our currency correspondent, unless it is the beneficiary bank itself. Empty when
    no bank sits between us and the beneficiary bank.
    """
    creditor = (creditor_bic or "").upper()
    if network == SWIFT:
        chain = []
        if sender_correspondent_bic:
            chain.append((sender_correspondent_bic, f"CURRENCY:{(currency or '').upper()}"))
        if correspondent_bic and correspondent_bic.upper() not in {
            creditor, (sender_correspondent_bic or "").upper()
        }:
            chain.append((correspondent_bic, f"COUNTRY:{(creditor_country or '').upper()}"))
        return chain
    funding = _SENDER_CORRESPONDENT_BY_CURRENCY.get((currency or "").upper())
    if funding and funding.upper() != creditor:
        return [(funding, DOMESTIC_COVER_KEY)]
    return []


def _cover_route(chain: list, *, creditor_bic) -> tuple:
    """The COVER route: us, the funding chain, the beneficiary bank."""
    hops = [(DEBTOR_AGENT, bank_identity.OUR_BIC, None)]
    hops += [(COVER_INTERMEDIARY, bic, keyed_by) for bic, keyed_by in chain]
    if creditor_bic:
        hops.append((CREDITOR_AGENT, creditor_bic, None))
    return tuple(
        RouteHop(seq=i, role=role, bic=bic, keyed_by=keyed_by)
        for i, (role, bic, keyed_by) in enumerate(hops, start=1)
    )


def _route(*, sender_correspondent_bic, correspondent_bic, currency, creditor_country,
           creditor_bic) -> tuple:
    """The SWIFT path, in order. An INTERMEDIARY hop exists only when our country
    correspondent is neither the beneficiary's bank nor the sender correspondent — a hop to
    the institution already holding the payment does not happen."""
    hops = [(DEBTOR_AGENT, bank_identity.OUR_BIC, None)]
    if sender_correspondent_bic:
        hops.append((SENDER_CORRESPONDENT, sender_correspondent_bic,
                     f"CURRENCY:{(currency or '').upper()}"))
    if correspondent_bic and correspondent_bic.upper() not in {
        (creditor_bic or "").upper(), (sender_correspondent_bic or "").upper()
    }:
        hops.append((INTERMEDIARY, correspondent_bic,
                     f"COUNTRY:{(creditor_country or '').upper()}"))
    if creditor_bic:
        hops.append((CREDITOR_AGENT, creditor_bic, None))
    return tuple(
        RouteHop(seq=i, role=role, bic=bic, keyed_by=keyed_by)
        for i, (role, bic, keyed_by) in enumerate(hops, start=1)
    )


def _wire(*, wire_type, urgent, amount, currency):
    """The WIRE rows. Her L492 is the first one, and it is a table row, not a branch."""
    if (wire_type or "").upper() == "INTERNATIONAL":
        return (
            SWIFT_CORRESPONDENT, SWIFT, COST_HIGH,
            f"{amount:,.2f} {currency} cross-border and "
            f"{'urgent' if urgent else 'non-urgent'} — routed via SWIFT correspondent "
            "rather than a slower bilateral arrangement.",
        )
    if urgent:
        return (
            FEDWIRE_RTGS, FEDWIRE, COST_HIGH,
            "Domestic and urgent — Fedwire real-time gross settlement, which settles "
            "immediately at a higher cost than netted clearing.",
        )
    return (
        CHIPS_NETTED, CHIPS, COST_MEDIUM,
        "Domestic and non-urgent — CHIPS netted clearing, cheaper than Fedwire RTGS for a "
        "payment with no same-hour requirement.",
    )


def _value_date(requested: Optional[date], *, now: date, within_cutoff: bool) -> Optional[str]:
    """ISO date the funds are expected to be available to the beneficiary.

    Past the network's cut-off, value moves to the next day. ⚠️ Calendar-naive: no weekend
    or holiday calendar exists in this repo, and inventing one would be a fabricated
    business date. A real hub uses the network's published calendar.
    """
    base = requested or now
    if base <= now and not within_cutoff:
        base = now + timedelta(days=1)
    return base.isoformat()


def correspondent_countries() -> frozenset:
    """The countries the SIMULATED correspondent table covers. For tests and the UI."""
    return frozenset(_CORRESPONDENT_BY_COUNTRY)


def correspondent_bics() -> frozenset:
    """Every BIC the table can emit — asserted against the bank seed by a parity test."""
    return frozenset(_CORRESPONDENT_BY_COUNTRY.values())


def route_bics() -> frozenset:
    """Every correspondent BIC a route can name — both tables, for the seed parity test.
    The domestic cover chain draws on the currency table, so it is covered by the same set."""
    return correspondent_bics() | frozenset(_SENDER_CORRESPONDENT_BY_CURRENCY.values())


def networks_emitted() -> frozenset:
    """Every `wireDetails.network` value this module can produce."""
    return frozenset({FEDWIRE, CHIPS, SWIFT})
