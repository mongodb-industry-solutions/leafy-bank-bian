"""Posting rules — pure, table-driven decomposition of a payment into balanced ledger legs.

Zero I/O: takes the in-memory ``ChartOfAccounts`` as input so the ``ingest_worker`` can
decompose each event without a per-event DB read (latency hazard). Returns a *list* of
``PostingLeg`` — 2 for a principal-only payment today, N once fees/tax/FX add legs. Adding a
leg type is a new rule here, never a refactor of the callers (resolved #3/#4, Phase-1 scope).

``MAPPING_VERSION`` is stamped on each emitted event as a provenance/version marker.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Optional

from .coa_cache import ChartOfAccounts

logger = logging.getLogger(__name__)

# Bump on any rule change. Stamped on each emitted event as a provenance/version marker.
# 1.1.0 — stage 6 added the fee rule (doc 20 B3).
# 1.2.0 — stage 7 added the settlement rule (doc 21 B2): Dr clearing / Cr nostro or reserves.
# 1.3.0 — stage 9 added the reversal rule (doc 24 B5): return-of-funds swaps the principal
#          legs (Dr clearing / Cr customer deposit) so 1131 nets back to zero. The mirror-drift
#          prevention rule requires the bump on every rule change; the conformance test
#          asserts the stamp.
# 1.4.0 — the charge-recovery rule: a DEBT wire's claimed correspondent charge is recovered
#          from the debtor (Dr customer deposit / Cr 5214), so 5214 nets to zero.
# 1.5.0 — ACH phase 5: the settled-entry reversal (returned credit: Dr 1121 / Cr customer
#          deposit) and the returned-debit reversal (Dr customer deposit / Cr 1121).
# 1.6.0 — ACH phase 6 (entries Leafy receives as RDFI): no new rule. The two pairs above are reused
#          (incoming credit = the outgoing-debit shape, incoming debit = the outgoing-credit shape,
#          chosen by `customer_credited`). The bump marks the code that can derive those events, so
#          a stale ledger process on the shared database shows as a lower `mappingVersion`.
MAPPING_VERSION = "1.6.0"

# eventType — subset of the spec's ledgerEvents.eventType enum exercised in Phase 1.
# Values are verbatim from the spec enum (`SETTLEMENT`, `FEE`, `PAYMENT_PRINCIPAL`) — the
# 2026-04-28 enum-drift rule. The settlement event is the SECOND accounting event of a wire
# (Dr clearing / Cr nostro), named `SETTLEMENT` to read as the external-settlement posting
# (FR-7.1 / Doina Sep 18).
EVENT_PAYMENT_PRINCIPAL = "PAYMENT_PRINCIPAL"
EVENT_PAYMENT_FEE = "FEE"
EVENT_PAYMENT_SETTLEMENT = "SETTLEMENT"
# Operator-approved correction for a DEBT wire's claimed correspondent charge — Sep 17
# L1286: "financial corrections … under human approval".
EVENT_SETTLEMENT_ADJUSTMENT = "SETTLEMENT_ADJUSTMENT"

# Accounting sides.
SIDE_DEBIT = "DEBIT"
SIDE_CREDIT = "CREDIT"

# Bank-side GL accounts keyed on eventType, for legs that do NOT correspond to a customer
# account (e.g. fee income). Principal legs post to the customer account's OWN control
# account (read from account.gl.accountCode), so no account-type table is needed here and
# account-type enum drift cannot bite. Extend this map when the fee/tax/FX rules land.
BANK_GL_ACCOUNT_BY_EVENT_TYPE: dict[str, str] = {
    # ⚠️ `4211`, NOT `4200`. The code this line carried until stage 6 was `4200 Fee Income`,
    # which is `isPostingAccount: false, level: 2` — a rollup group that cannot be posted to.
    # A leg naming it would have failed `require_active_posting_account` and crashed
    # `projection_worker` on a change-stream event (defect 2026-07-01, fired twice).
    # `4211 Transaction Fee Income` is the leaf: level 4, normalBalance CREDIT, ACTIVE,
    # "Payment and transaction processing fees".
    EVENT_PAYMENT_FEE: "4211",
    # `5214 Correspondent Charges` — a correspondent charge on a wire whose charges the
    # sending side bears (DEBT). Booked when the claim is paid, then recovered from the debtor.
    EVENT_SETTLEMENT_ADJUSTMENT: "5214",
}


@dataclass(frozen=True)
class PostingLeg:
    """One accounting fact: one side of one component, against one GL posting account."""

    event_type: str
    side: str               # SIDE_DEBIT | SIDE_CREDIT
    gl_account_code: str     # a posting leaf (isPostingAccount: true)
    amount_minor: int        # long minor units (banker's-rounded)
    currency: str
    account_id: str          # operational account this leg relates to (entity reference)


def to_minor_units(amount: float | str | Decimal, exponent: int = 2) -> int:
    """Convert a major-unit money amount to integer minor units, banker's rounding.

    The ledger stores money as long minor units; ``transactions.amount`` is a ``double``
    (money-in-float anti-pattern, resolved #9). This is the explicit, rounding-safe
    conversion at the decomposition boundary. ``Decimal(str(x))`` avoids binary-float error;
    ROUND_HALF_EVEN is banker's rounding. Phase 1 is USD-only (exponent 2) — multi-currency
    minor-unit exponents are future work.
    """
    scaled = Decimal(str(amount)).scaleb(exponent).to_integral_value(rounding=ROUND_HALF_EVEN)
    return int(scaled)


def _principal_gl_account(account: dict, coa: ChartOfAccounts) -> str:
    """The GL control account a customer account's principal leg posts to.

    The account carries its own control account in ``gl.accountCode`` (the account is
    authoritative for its own GL assignment); we trust it and only validate that it is a
    real postable leaf. Avoids duplicating an account-type -> control-code table and the
    enum drift such a table would invite.
    """
    code = (account.get("gl") or {}).get("accountCode")
    if not code:
        raise ValueError(f"account {account.get('accountId')!r} has no gl.accountCode")
    coa.require_active_posting_account(code)  # raises if missing / not posting / not ACTIVE
    return code


def decompose_principal_payment(
    *,
    amount: float | str | Decimal,
    currency: str,
    debtor_account: dict,
    creditor_account: dict,
    coa: ChartOfAccounts,
) -> list[PostingLeg]:
    """Decompose a principal-only payment into a balanced DEBIT/CREDIT leg pair.

    A customer deposit is a bank liability (normal balance CREDIT):
      - debtor (money out)  -> DEBIT  its deposit control account (liability falls)
      - creditor (money in) -> CREDIT its deposit control account (liability rises)

    For an internal transfer both legs hit Customer Deposits, netting to zero on the
    control account — the bank's total deposit liability is unchanged (deposit->deposit
    model). No FX: debtor and creditor amounts are equal, so the pair balances by
    construction.
    """
    amount_minor = to_minor_units(amount)
    if amount_minor <= 0:
        raise ValueError(f"payment amount must be positive, got {amount!r}")

    legs = [
        PostingLeg(
            event_type=EVENT_PAYMENT_PRINCIPAL,
            side=SIDE_DEBIT,
            gl_account_code=_principal_gl_account(debtor_account, coa),
            amount_minor=amount_minor,
            currency=currency,
            account_id=debtor_account["accountId"],
        ),
        PostingLeg(
            event_type=EVENT_PAYMENT_PRINCIPAL,
            side=SIDE_CREDIT,
            gl_account_code=_principal_gl_account(creditor_account, coa),
            amount_minor=amount_minor,
            currency=currency,
            account_id=creditor_account["accountId"],
        ),
    ]
    assert_balanced(legs)
    return legs


def decompose_reversal(
    *,
    amount: float | str | Decimal,
    currency: str,
    debtor_account: dict,
    creditor_account: dict,
    coa: ChartOfAccounts,
) -> list[PostingLeg]:
    """Decompose a return-of-funds (reversal) into a balanced leg pair with the principal's
    sides SWAPPED: Dr the creditor's GL (the clearing account, 1131) / Cr the debtor's GL
    (customer deposit control). This is ``decompose_principal_payment`` with debtor and
    creditor exchanged — the reversal posts the mirror image, so 1131 nets back to zero and
    the customer deposit liability is restored (doc 24 B5). ``assert_balanced`` still applies.

    The eventType stays ``PAYMENT_PRINCIPAL`` (a reversal is the same accounting event type,
    reversed — no new enum value is invented, per the 2026-04-24 rule). The ``reversalOf``
    field on the emitted ledgerEvent carries the reversal semantics; ``ingest_worker`` sets
    it from the compensating ``transactions`` doc.
    """
    return decompose_principal_payment(
        amount=amount,
        currency=currency,
        # Swap: the original creditor (clearing, 1131) is now DEBITED; the original debtor
        # (customer deposit) is now CREDITED — money returns to the customer.
        debtor_account=creditor_account,
        creditor_account=debtor_account,
        coa=coa,
    )


def decompose_settled_return(
    *,
    amount: float | str | Decimal,
    currency: str,
    debtor_account: dict,
    settlement_account_code: str,
    clearing_account_id: str,
    coa: ChartOfAccounts,
) -> list[PostingLeg]:
    """The reversal of a SETTLED entry that came back: Dr the settlement account (1121) / Cr the
    customer's deposit control, in one event.

    A settled credit left the clearing account at zero (principal Cr, settlement Dr), and the
    returned funds arrive from the operator, so the mirror of the pair is one event that skips
    the clearing account: 1121 returns to zero, 1132 stays at zero, the customer is restored. For
    an entry reversed BEFORE settlement (a reject) `decompose_reversal` still applies and debits
    the clearing account. ``debtor_account`` is the customer account the original principal debited.
    """
    return decompose_principal_payment(
        amount=amount,
        currency=currency,
        debtor_account={"accountId": clearing_account_id, "gl": {"accountCode": settlement_account_code}},
        creditor_account=debtor_account,
        coa=coa,
    )


def decompose_settled_debit_return(
    *,
    amount: float | str | Decimal,
    currency: str,
    customer_account: dict,
    settlement_account_code: str,
    clearing_account_id: str,
    coa: ChartOfAccounts,
) -> list[PostingLeg]:
    """The reversal of a SETTLED outgoing ACH debit that came back: Dr the customer's deposit
    control / Cr the settlement account (1121), in one event.

    A settled debit credited the customer (principal `Dr 1132 / Cr customer`) and received the funds
    (settlement `Dr 1121 / Cr 1132`); the returned funds leave again, so the mirror skips the
    clearing account: the customer is debited back, 1121 returns to zero, 1132 stays at zero.
    """
    return decompose_principal_payment(
        amount=amount,
        currency=currency,
        debtor_account=customer_account,
        creditor_account={"accountId": clearing_account_id,
                          "gl": {"accountCode": settlement_account_code}},
        coa=coa,
    )


def fee_gl_account(coa: ChartOfAccounts) -> Optional[str]:
    """The Fee Income posting leaf, or None when the chart of accounts cannot supply one.

    Returns None rather than raising, and that is the whole point of the function: a demo
    database whose `glAccounts` lacks `4211` (or has it as a non-leaf) must still post the
    principal. Raising here would take down `projection_worker` on a change-stream event,
    which is the 2026-07-01 crash-loop — the one defect in this repo that has fired twice.
    """
    code = BANK_GL_ACCOUNT_BY_EVENT_TYPE.get(EVENT_PAYMENT_FEE)
    if not code:
        return None
    try:
        coa.require_active_posting_account(code)
    except (ValueError, KeyError):
        return None
    return code


def decompose_fee(
    *,
    fee_amount: float | str | Decimal,
    currency: str,
    debtor_account: dict,
    coa: ChartOfAccounts,
) -> list[PostingLeg]:
    """Decompose a debtor-borne charge into its own balanced leg pair (doc 20 B3).

    A fee the bank levies and the customer bears:
      - debtor  -> DEBIT  its deposit control account (the customer's liability falls again)
      - bank    -> CREDIT Fee Income (revenue rises)

    Returns `[]` — not an exception — when there is no fee, or when the chart of accounts
    cannot supply a Fee Income leaf. Both are ordinary outcomes: an internal transfer has no
    fee (stage 3 levies on `rail == "WIRE"` only), and a CoA without `4211` should degrade
    the demo, not crash a worker.

    ⚠️ This is an ADDITIONAL pair, never an adjustment to the principal.
    `enrichment_plan.py:264` — *"`amount` must not change. It is the settlement amount and
    the ledger's primary input."*
    """
    amount_minor = to_minor_units(fee_amount)
    if amount_minor <= 0:
        return []

    fee_account = fee_gl_account(coa)
    if fee_account is None:
        logger.warning(
            "fee of %s %s not posted: no active Fee Income posting leaf in the chart of "
            "accounts (expected %s). The principal legs are unaffected.",
            fee_amount, currency, BANK_GL_ACCOUNT_BY_EVENT_TYPE.get(EVENT_PAYMENT_FEE),
        )
        return []

    legs = [
        PostingLeg(
            event_type=EVENT_PAYMENT_FEE,
            side=SIDE_DEBIT,
            gl_account_code=_principal_gl_account(debtor_account, coa),
            amount_minor=amount_minor,
            currency=currency,
            account_id=debtor_account["accountId"],
        ),
        PostingLeg(
            event_type=EVENT_PAYMENT_FEE,
            side=SIDE_CREDIT,
            gl_account_code=fee_account,
            amount_minor=amount_minor,
            currency=currency,
            account_id=debtor_account["accountId"],
        ),
    ]
    assert_balanced(legs)
    return legs


def decompose_settlement_adjustment(
    *,
    amount: float | str | Decimal,
    currency: str,
    clearing_account: dict,
    settlement_account_code: str,
    coa: ChartOfAccounts,
) -> list[PostingLeg]:
    """The approved short-pay correction: Dr 5214 Correspondent Charges / Cr nostro.

    The settlement event posted the full amount out of the nostro; the correspondent kept
    ``amount`` as its fee on a DEBT wire, so the bank is charged that much more. Returns
    ``[]`` when the chart of accounts has no active 5214 leaf — degrade, never crash the
    worker (defect 2026-07-01), same as ``decompose_fee``.
    """
    amount_minor = to_minor_units(amount)
    if amount_minor <= 0:
        return []
    expense_code = BANK_GL_ACCOUNT_BY_EVENT_TYPE[EVENT_SETTLEMENT_ADJUSTMENT]
    try:
        coa.require_active_posting_account(expense_code)
    except (ValueError, KeyError):
        logger.warning(
            "settlement adjustment of %s %s not posted: no active %s posting leaf in the "
            "chart of accounts — run the sample seed to add it.",
            amount, currency, expense_code,
        )
        return []
    coa.require_active_posting_account(settlement_account_code)

    legs = [
        PostingLeg(
            event_type=EVENT_SETTLEMENT_ADJUSTMENT,
            side=SIDE_DEBIT,
            gl_account_code=expense_code,
            amount_minor=amount_minor,
            currency=currency,
            account_id=clearing_account["accountId"],
        ),
        PostingLeg(
            event_type=EVENT_SETTLEMENT_ADJUSTMENT,
            side=SIDE_CREDIT,
            gl_account_code=settlement_account_code,
            amount_minor=amount_minor,
            currency=currency,
            account_id=clearing_account["accountId"],
        ),
    ]
    assert_balanced(legs)
    return legs


def decompose_charge_recovery(
    *,
    amount: float | str | Decimal,
    currency: str,
    debtor_account: dict,
    coa: ChartOfAccounts,
) -> list[PostingLeg]:
    """Recover a paid DEBT charge claim from the debtor: Dr customer deposit / Cr 5214.

    The customer chose DEBT, so the charge is theirs. Crediting 5214 offsets the
    settlement adjustment's debit, leaving the bank with no net charge expense. Returns
    ``[]`` when the chart of accounts has no active 5214 leaf, like the adjustment.
    """
    amount_minor = to_minor_units(amount)
    if amount_minor <= 0:
        return []
    expense_code = BANK_GL_ACCOUNT_BY_EVENT_TYPE[EVENT_SETTLEMENT_ADJUSTMENT]
    try:
        coa.require_active_posting_account(expense_code)
    except (ValueError, KeyError):
        logger.warning("charge recovery of %s %s not posted: no active %s posting leaf.",
                       amount, currency, expense_code)
        return []

    legs = [
        PostingLeg(
            event_type=EVENT_PAYMENT_FEE,
            side=SIDE_DEBIT,
            gl_account_code=_principal_gl_account(debtor_account, coa),
            amount_minor=amount_minor,
            currency=currency,
            account_id=debtor_account["accountId"],
        ),
        PostingLeg(
            event_type=EVENT_PAYMENT_FEE,
            side=SIDE_CREDIT,
            gl_account_code=expense_code,
            amount_minor=amount_minor,
            currency=currency,
            account_id=debtor_account["accountId"],
        ),
    ]
    assert_balanced(legs)
    return legs


def assert_balanced(legs: list[PostingLeg]) -> None:
    """Guard: ΣDEBIT minor units == ΣCREDIT minor units across the legs.

    Trivially true for a principal pair, but this is the invariant that protects the
    journal builder when fees/tax multiply the legs. The summation is deliberately general
    (sum whatever legs are present) so it keeps holding as legs grow.
    """
    debit = sum(leg.amount_minor for leg in legs if leg.side == SIDE_DEBIT)
    credit = sum(leg.amount_minor for leg in legs if leg.side == SIDE_CREDIT)
    if debit != credit:
        raise ValueError(f"unbalanced legs: sum(DEBIT)={debit} != sum(CREDIT)={credit}")


def decompose_settlement(
    *,
    amount: float | str | Decimal,
    currency: str,
    clearing_account: dict,
    settlement_account_code: str,
    coa: ChartOfAccounts,
) -> list[PostingLeg]:
    """Decompose the settlement leg pair (doc 21 B2): Dr clearing / Cr nostro or reserves.

    The second accounting event in a two-event wire. The first event (PAYMENT_PRINCIPAL)
    moved the customer's deposit to the clearing account — ``Dr customer deposit / Cr 1131``.
    This event moves the clearing position to the settlement account:

      - Dr 1131 Wire Clearing       (clearing position reduced — the hold is released)
      - Cr 1111 Nostro/Central Bank Cash (model 1: settled via a correspondent)
        or Cr 1121 Minimum Reserve Requirements (model 2: settled directly at the central bank)

    Both GL codes are validated as active posting leaves. The ``entityReference`` on both
    legs is the clearing account — it is the operational account this event is about, and
    it is the one ``accounts`` doc the projection worker can validate. The settlement
    account (1111/1121) is a GL account, not an ``accounts`` document; differentiating the
    legs by ``glAccountCode`` rather than ``entityReference`` keeps the projection worker on
    a code path it already handles.

    ⚠️ Vostro (model 3) is stubbed — Q48 blocks it — so this function is never called with a
    vostro settlement code. If it ever is, the ``require_active_posting_account`` check will
    raise on the missing code, which is the correct failure mode for a stubbed model.
    """
    amount_minor = to_minor_units(amount)
    if amount_minor <= 0:
        raise ValueError(f"settlement amount must be positive, got {amount!r}")

    clearing_code = (clearing_account.get("gl") or {}).get("accountCode")
    if not clearing_code:
        raise ValueError(
            f"clearing account {clearing_account.get('accountId')!r} has no gl.accountCode"
        )
    coa.require_active_posting_account(clearing_code)
    coa.require_active_posting_account(settlement_account_code)

    legs = [
        PostingLeg(
            event_type=EVENT_PAYMENT_SETTLEMENT,
            side=SIDE_DEBIT,
            gl_account_code=clearing_code,
            amount_minor=amount_minor,
            currency=currency,
            account_id=clearing_account["accountId"],
        ),
        PostingLeg(
            event_type=EVENT_PAYMENT_SETTLEMENT,
            side=SIDE_CREDIT,
            gl_account_code=settlement_account_code,
            amount_minor=amount_minor,
            currency=currency,
            account_id=clearing_account["accountId"],
        ),
    ]
    assert_balanced(legs)
    return legs


def decompose_inbound_settlement(
    *,
    amount: float | str | Decimal,
    currency: str,
    clearing_account: dict,
    settlement_account_code: str,
    coa: ChartOfAccounts,
) -> list[PostingLeg]:
    """Decompose the INBOUND settlement leg pair (FR-7.IN1): the mirror of the outbound pair.

    An inbound wire's money arrived the other way round — FROM the correspondent into our
    nostro — so both legs flip:

      - Dr 1111 Nostro/Central Bank Cash (or 1121)  — the nostro position funds the credit
      - Cr 1131 Wire Clearing               — releasing the hold stage 6 took on it

    Doina's FR-7.IN1 is explicit: *"the mirror of outgoing FR-7.1."* The clearing account
    still nets to zero — stage 6 debited it (``Dr 1131 / Cr customer``), this credits it back
    — which is the invariant that makes the mirror correct rather than just symmetric.

    Same validation and the same ``entityReference`` argument as the outbound pair: the
    clearing account is the operational account this event is about.
    """
    amount_minor = to_minor_units(amount)
    if amount_minor <= 0:
        raise ValueError(f"settlement amount must be positive, got {amount!r}")

    clearing_code = (clearing_account.get("gl") or {}).get("accountCode")
    if not clearing_code:
        raise ValueError(
            f"clearing account {clearing_account.get('accountId')!r} has no gl.accountCode"
        )
    coa.require_active_posting_account(clearing_code)
    coa.require_active_posting_account(settlement_account_code)

    legs = [
        PostingLeg(
            event_type=EVENT_PAYMENT_SETTLEMENT,
            side=SIDE_DEBIT,
            gl_account_code=settlement_account_code,
            amount_minor=amount_minor,
            currency=currency,
            account_id=clearing_account["accountId"],
        ),
        PostingLeg(
            event_type=EVENT_PAYMENT_SETTLEMENT,
            side=SIDE_CREDIT,
            gl_account_code=clearing_code,
            amount_minor=amount_minor,
            currency=currency,
            account_id=clearing_account["accountId"],
        ),
    ]
    assert_balanced(legs)
    return legs