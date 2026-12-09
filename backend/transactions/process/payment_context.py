"""The object threaded through every stage of the payment saga.

One `PaymentContext` per payment attempt. Stages read what earlier stages put here and
add their own results. Nothing else crosses stage boundaries — see `payment_lifecycle.py`
for the invariants.

Field groups, in the order they get populated:

- **request**        set by the caller, never mutated by a stage
- **infrastructure** collections + config, injected by `PaymentsService`
- **resolved**       parties and identifiers, populated by stage 1a (capture)
- **produced**       documents written by later stages
- **control**        `halt` / `result` let a stage end the saga early (idempotent replay)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable, Optional

from bson import ObjectId

from contexts.payment_order_initiation.ports.reference_data import (
    NullReferenceData,
    ReferenceData,
)
from contexts.payment_rail.ports.rail import NullRailGateway, RailGateway


@dataclass
class PaymentCollections:
    """The Mongo handles a stage may touch. Injected so stages stay testable with fakes."""

    db: Any
    customers: Any
    accounts: Any
    payments: Any
    transactions: Any
    notifications: Any
    # Stage 4a's collection (doc 18 B1). Optional so a context built before this stage
    # existed — or a test that does not reach stage 4 — still constructs. Stage 4b's
    # commitment was folded into `payments.order` per Doina's Aug 27 target model
    # (L427-429), so it no longer has a collection of its own.
    routing_snapshots: Any = None
    # Stage 5's two new collections (doc 19 B2, B3). Optional for the same reason as stage
    # 4's: a context built before this stage existed, or a test that never reaches a rail,
    # still constructs. `payment_messages` is the `canonicalJsonStorage` collection, which
    # fsi-payments-processing also writes to (conversion-run records with no `paymentMessageId`).
    payment_executions: Any = None
    payment_messages: Any = None


@dataclass
class PaymentContext:
    # --- request -------------------------------------------------------------
    customer_ref: str
    debtor_account_ref: str
    instructed_amount: float
    instructed_currency: str
    payment_type: str
    payment_rail: str
    # None for an external beneficiary — the spec makes creditor.accountId nullable and
    # Doina's flagship `wire_domestic` scenario has no Leafy Bank creditor account.
    # `creditor_party` then carries the snapshot straight off the request.
    creditor_account_ref: Optional[str] = None
    creditor_party: Optional[dict] = None
    remittance_unstructured: Optional[str] = None
    remittance_reference: Optional[str] = None
    remittance_invoice_no: Optional[str] = None
    priority: str = "NORMAL"
    charge_bearer: str = "SLEV"
    category_purpose: Optional[str] = None
    requested_execution_date: Optional[date] = None
    channel: str = "API"
    idempotency_key: Optional[str] = None
    # DR-1.1: customer's own internal tracking reference (PO number, contract ID),
    # distinct from endToEndId. Optional; the canonical `payments` spec does not
    # declare it — see `test_payment_document_spec._KNOWN_EXTRAS`.
    client_reference: Optional[str] = None
    # The channel's authentication assertion, as supplied. Optional — stage 2 records
    # `method: NONE` and a SKIP when it is absent, and never a PASS (doc 15 B1).
    authentication: Optional[dict] = None
    # Rail-specific initiation envelopes as supplied by the caller, at most one non-None
    # (enforced by `PaymentOrderInitiateRequest`). See `domain/initiation_envelope.py`.
    wire_details: Optional[dict] = None
    ach_details: Optional[dict] = None
    internal_details: Optional[dict] = None
    # DR-1.IN1 — OUTBOUND (a customer-initiated payment) or INBOUND (one parsed from a
    # received pacs.008). Defaults OUTBOUND so every existing caller, test fixture and
    # hand-built context keeps its current meaning without naming the field.
    #
    # ⚠️ Orthogonal to `canonicalJsonStorage.direction`, which describes a MESSAGE's travel: an
    # INBOUND payment emits an OUTBOUND pacs.002 (FR-5.IN2). Never derive one from the other.
    direction: str = "OUTBOUND"
    # Demo clock run (`shared.business_clock`). None = untagged: real time, today's behaviour.
    # Set only by in-process callers; persisted as `payments.demo.clockRunId`.
    clock_run_id: Optional[str] = None
    # Dual approval is a real hold at PENDING_APPROVAL unless an in-process scenario opts into
    # the labelled simulated approver so its payment can settle unattended. Never set from the
    # API request: a caller must not be able to waive the second signatory.
    simulate_dual_approval: bool = False
    # Demo-only rendezvous, called with the context just before stage 3 reserves funds. The
    # concurrency showcase uses it to release several payments into the reserve together; None
    # in every real path.
    before_reserve: Optional[Callable[["PaymentContext"], None]] = None

    # --- infrastructure ------------------------------------------------------
    collections: Optional[PaymentCollections] = None
    payment_limit_usd: float = 0.0
    # Stage 3's reference-data lookups (doc 17 §3 step 1). Defaults to a store that
    # resolves nothing, so a context built without one still runs the whole saga —
    # enrichment records WARN checks and the payment proceeds. That keeps the
    # reference-data store off the money path's list of hard dependencies.
    reference_data: ReferenceData = field(default_factory=NullReferenceData)
    # Stage 5's outbound rail (doc 19 §3 step 3). Defaults to a gateway that refuses every
    # submission and says so, mirroring `NullReferenceData`: a context built without one
    # still runs an internal transfer end to end, and a rail-bound payment records a FAILED
    # attempt rather than raising an AttributeError inside the stage.
    rail_gateway: RailGateway = field(default_factory=NullRailGateway)

    # --- resolved (stage 1a) -------------------------------------------------
    now: Optional[datetime] = None
    payment_oid: Optional[ObjectId] = None
    payment_id: Optional[str] = None
    end_to_end_id: Optional[str] = None
    txn_code: Optional[str] = None
    is_internal: bool = False
    debtor_account: Optional[dict] = None
    # None for an external beneficiary. Every consumer must treat it as optional.
    creditor_account: Optional[dict] = None
    debtor_customer: Optional[dict] = None
    creditor_customer: Optional[dict] = None
    debtor_customer_id: Optional[str] = None
    creditor_customer_id: Optional[str] = None
    is_external_creditor: bool = False

    # --- produced ------------------------------------------------------------
    payment_doc: Optional[dict] = None
    # The lifecycle state as this context last saw it. `lifecycle.advance_ctx` keeps it
    # in sync and uses it as the `from_state` guard, so a lost race fails loudly.
    current_state: Optional[str] = None
    fraud: Optional[dict] = None
    # Stage 4a's output, read by stage 4b. The saga's own mechanism for crossing a stage
    # boundary (see this module's docstring): `payments.order` is written at APPROVED, in
    # stage 4b, but the strategy it commits to was decided in stage 4a.
    execution_strategy: Optional[Any] = None
    routing_snapshot_id: Optional[str] = None
    # Stage 5's outputs, so a later stage (or a test) can read what was executed without a
    # second query.
    payment_execution_id: Optional[str] = None
    payment_message_id: Optional[str] = None
    # True when `requestedExecutionDate` is in the future: the payment is warehoused for
    # release and stage 4a halts it at ROUTED (doc 18 B9).
    warehoused: bool = False
    # Stage 7's settlement outcome override. The saga defaults to MATCHED (SETTLED); the
    # Initiate request's `simulatedSettlementOutcome` (the demo wizard control) or the BIAN
    # route `POST /PaymentSettlement/Initiate` can set this to drive a demo scenario that
    # needs UNMATCHED/DELAYED/EXCEPTION outcomes (doc 21 B4, FR-7.3). Values are constrained
    # to the `SettlementOutcomeLiteral` enum at the request boundary.
    settlement_outcome: Optional[str] = None
    # Reconciliation plan A1: the correspondent-statement lever (`StatementOutcomeLiteral`).
    # Read by `financial_gateway.application.statement` off the persisted payment, not here.
    statement_outcome: Optional[str] = None
    # Wire rejects D3: `{point: RAIL | SETTLEMENT, reasonCode}` from the request's
    # `simulatedRejection`, validated at capture, read by stage 5 (RAIL) and stage 7 (SETTLEMENT).
    simulated_rejection: Optional[dict] = None
    # Wire returns D7: `{reasonCode, additionalText?}` from the request's `simulatedReturn`. The wire
    # settles normally; `returns.run_due` then returns it. Validated at capture.
    simulated_return: Optional[dict] = None
    # `SERIAL` | `COVER` from the request (WIRE only); None reads as SERIAL. Read by stage 4.
    settlement_method: Optional[str] = None
    # Stage 4b operator-review override (FR-4.13 resume). Set by `resolve_review` when an
    # operator approves/declines a payment held at MANUAL_FRAUD_REVIEW. "APPROVED" makes
    # `evaluate.run` skip the fraud re-score and commit the authorisation the model withheld;
    # "REJECTED" makes it raise so the saga marks the payment REJECTED. None = normal path.
    review_override: Optional[str] = None
    # Cutoff plan A2 (tagged payments only), restored from the document on every resume.
    # `screening_override` is an analyst's CLEAR on a PENDING_SCREENING hold: stage 4b skips
    # the screen and still scores. `cutoff_decision` is `payments.cutoff.decision`;
    # `value_date_override` is the ISO value date an EXPEDITE committed to.
    screening_override: Optional[str] = None
    cutoff_decision: Optional[str] = None
    value_date_override: Optional[str] = None
    # --- inbound (incoming wire) ---------------------------------------------
    # The parsed pacs.008 the payment was built from, and the `canonicalJsonStorage` doc that
    # stored it. Set by `receive.run` (inbound stage 1) and read by stage 2's beneficiary
    # resolution and stage 8's leg-1 comparison. None on every outbound payment.
    inbound_message: Optional[dict] = None
    inbound_message_id: Optional[str] = None
    # The parsed message (`inbound_pacs008.parse`'s output) and the beneficiary the SENDER
    # claimed. `claimed_creditor` is deliberately named for what it is: at stage 1 it is an
    # assertion, not a resolved account (her L387). Stage 2 promotes it to
    # `creditor_account` / `creditor_customer` once the lookup and name match succeed.
    inbound_parsed: Optional[dict] = None
    claimed_creditor: Optional[dict] = None
    # Inbound stage 2's outcome (MATCHED / PARTIAL / NO_MATCH), read by stage 4's accept
    # decision. Rebuilt from `payments.beneficiaryResolution` on a resume, never trusted
    # from memory across a hold.
    beneficiary_match: Optional[str] = None
    # Wire rejects R6: an ISO reason code (AC03, RR03) set by inbound stage 2 when the message
    # itself fails bank validation, so there is nothing to resolve. Read by stage 4's decision,
    # which rejects with it. Never persisted: a rejected payment does not hold and resume.
    inbound_reject_code: Optional[str] = None
    checkpoints: list = field(default_factory=list)
    # Wire returns: set on the context of a RETURN payment (`payments.returnOf`: the original's
    # paymentId, uetr, ...). The inbound money stages read it to write a RETURN position, skip the
    # gpi CREDITED report and describe the movement as a return. None on every other payment.
    return_of: Optional[dict] = None

    # --- control -------------------------------------------------------------
    halt: bool = False
    result: Optional[dict] = None

    def stop(self, result: dict) -> None:
        """End the saga here and return `result`. Used for idempotent replay."""
        self.halt = True
        self.result = result
