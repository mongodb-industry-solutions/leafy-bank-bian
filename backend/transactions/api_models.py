"""Pydantic request models for the BIAN PaymentOrderInitiation service domain.

Field names use camelCase alias names (matching Mongo storage). The registry
handles BIAN documentation mapping; no wire translation is done at request time.

Inner record types use a `Body` suffix to avoid Pydantic forward-ref shadow bugs
when the parent model declares an Optional field with the same name as the class.

Every `Literal` below is sourced from the canonical spec's `$jsonSchema` enum
arrays (`../../../doinas-research/propose_payments.json`, collection `payments`).
Never hand-roll one — enum drift between this file and the spec has bitten this
project before (umbrella defects.md, 2026-04-28).
"""

from datetime import date, datetime, timezone
from typing import Annotated, Any, List, Literal, Optional, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    RootModel,
    Tag,
    field_validator,
    model_validator,
)

from contexts.payment_order_initiation.domain import reject_reasons

# --- Enums, verbatim from the spec's $jsonSchema -----------------------------

PaymentTypeLiteral = Literal[
    "CREDIT_TRANSFER", "DIRECT_DEBIT", "CARD_PAYMENT", "RTP", "STANDING_ORDER"
]
PaymentRailLiteral = Literal["INTERNAL", "WIRE", "ACH", "CARD", "RTP"]
PriorityLiteral = Literal["NORMAL", "HIGH", "URGENT"]
ChargeBearerLiteral = Literal["DEBT", "CRED", "SHAR", "SLEV"]
ChannelLiteral = Literal["API", "WEB", "MOBILE", "BRANCH", "BATCH"]
AccountTypeLiteral = Literal["Savings", "Current", "Checking", "FixedDeposit"]
# The currencies the Generate Incoming Wire modal offers. Not a spec enum: it is the demo's
# simulated-FX table (`screen_and_accept._FX_RATES`) plus the seeded customer accounts.
InboundCurrencyLiteral = Literal["USD", "CAD", "EUR", "GBP"]
ClearingSystemCodeLiteral = Literal["USABA", "USPID", "GBDSC", "CHBCC", "DEBLZ", "CACPA"]
WireTypeLiteral = Literal["DOMESTIC", "INTERNATIONAL"]
SecCodeLiteral = Literal["PPD", "CCD"]
AchReceiverAccountTypeLiteral = Literal["CHECKING", "SAVINGS"]
AchReceiverTypeLiteral = Literal["CONSUMER", "BUSINESS"]
AchDirectionLiteral = Literal["CREDIT", "DEBIT"]
InternalTransferTypeLiteral = Literal["OWN_ACCOUNT", "THIRD_PARTY"]

# Stage 7 (BIAN PaymentSettlement, SD 40033 — no published API). The four simulated
# settlement outcomes (FR-7.3 / Doina Sep 17). Mirrors the `settlementPositions.outcome`
# enum declared in the consolidated spec. Sourced from the spec, not memory.
SettlementOutcomeLiteral = Literal["MATCHED", "UNMATCHED", "DELAYED", "EXCEPTION"]
SettlementMethodLiteral = Literal["SERIAL", "COVER"]

# Reconciliation plan A1. How the correspondent's camt.053 line for this wire differs from our
# books. A simulation control, authored here (not a spec enum); mirrors
# `financial_gateway.domain.camt053.STATEMENT_OUTCOMES`.
StatementOutcomeLiteral = Literal[
    "CLEAN", "FEE_DEDUCTED", "CHARGE_CLAIMED", "REFERENCE_ALTERED", "LATE", "AMOUNT_TRANSPOSED",
]

# Stage 2 (BIAN PartyAuthentication, SD 38917). NOT from the `payments` spec — no
# authentication field exists there. This is the channel's assertion about an
# authentication IT performed; the payments hub only verifies and records it
# (doc 15 B1). Widening it is a contract change, so keep the list closed.
AuthenticationMethodLiteral = Literal[
    "PASSWORD", "OTP", "BIOMETRIC", "MTLS", "API_KEY", "NONE"
]

# Which rail each initiation envelope belongs to. Used by the cross-field rule
# that rejects an envelope supplied for the wrong rail.
_ENVELOPE_RAIL = {
    "wireDetails": "WIRE",
    "achDetails": "ACH",
    "internalDetails": "INTERNAL",
}


# --- Party records -----------------------------------------------------------

class PaymentDebtorBody(BaseModel):
    accountId: str
    model_config = ConfigDict(extra="forbid")


class PaymentCreditorBody(BaseModel):
    """Mirrors the spec's `creditor` record. `accountId` is nullable — an external
    payee has no Leafy Bank account. The spec requires `accountNo` + `name` on
    every creditor; here they stay optional so an internal caller can keep sending
    `accountId` alone and have the snapshot resolved from the account. The
    cross-field rule below requires them once `accountId` is absent."""

    accountId: Optional[str] = None
    accountNo: Optional[str] = None
    name: Optional[str] = None
    iban: Optional[str] = None
    bic: Optional[str] = None
    bankName: Optional[str] = None
    bankCountry: Optional[str] = Field(default=None, min_length=2, max_length=2)
    address: Optional[str] = None
    accountType: Optional[AccountTypeLiteral] = None
    clearingSystemMemberId: Optional[str] = None
    clearingSystemCode: Optional[ClearingSystemCodeLiteral] = None
    model_config = ConfigDict(extra="forbid")


class PaymentRemittanceBody(BaseModel):
    unstructured: Optional[str] = None
    reference: Optional[str] = None
    invoiceNo: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


class AuthenticationAssertionBody(BaseModel):
    """The channel's assertion that it authenticated the caller (doc 15 B1).

    The payments hub performs no authentication of its own — this is what an upstream
    channel says it already did, and stage 2 records the verified outcome as a
    `PartyAuthenticationAssessment`-shaped block on the payment.

    Optional in its entirety. When absent, stage 2 records `method: NONE` and the
    `customer_authenticated` check as **SKIP**, never PASS: the demo must not claim an
    authentication that did not happen.

    Named with the `Body` suffix and deliberately unlike its field name `authentication`
    — an inner class sharing a field's name collapses to `None`-only under
    `Optional[...]` (umbrella defects.md 2026-04-28, `pydantic-shadow`).
    """

    method: AuthenticationMethodLiteral
    authenticatedAt: Optional[datetime] = None
    sessionRef: Optional[str] = None
    factorCount: int = Field(default=0, ge=0)
    model_config = ConfigDict(extra="forbid")


# --- Rail-specific initiation envelopes --------------------------------------

class WirePartyBody(BaseModel):
    """pain.001 UltmtDbtr / UltmtCdtr / InitgPty — same two-field shape."""

    name: Optional[str] = None
    identification: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


class WireServiceLevelBody(BaseModel):
    code: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


class WireLocalInstrumentBody(BaseModel):
    code: Optional[str] = None
    proprietary: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


class WirePaymentTypeInformationBody(BaseModel):
    serviceLevel: Optional[WireServiceLevelBody] = None
    localInstrument: Optional[WireLocalInstrumentBody] = None
    model_config = ConfigDict(extra="forbid")


class WireDetailsBody(BaseModel):
    """pain.001 initiation fields a caller may supply. `network`,
    `messageDefinitionIdentifier`, `paymentMethod` and `paymentInformationId` are
    NOT accepted — the first is a routing decision made in stage 4, the rest are
    derived. See `domain/initiation_envelope.py`."""

    wireType: Optional[WireTypeLiteral] = None
    paymentTypeInformation: Optional[WirePaymentTypeInformationBody] = None
    ultimateDebtor: Optional[WirePartyBody] = None
    ultimateCreditor: Optional[WirePartyBody] = None
    initiatingParty: Optional[WirePartyBody] = None
    model_config = ConfigDict(extra="forbid")


class AchReceiverBody(BaseModel):
    routingNumber: Optional[str] = Field(default=None, pattern=r"^\d{9}$")
    accountNumber: Optional[str] = Field(default=None, max_length=17)
    accountType: Optional[AchReceiverAccountTypeLiteral] = None
    receiverType: Optional[AchReceiverTypeLiteral] = None
    name: Optional[str] = Field(default=None, max_length=22)
    individualId: Optional[str] = Field(default=None, max_length=15)
    model_config = ConfigDict(extra="forbid")


class AchDetailsBody(BaseModel):
    """The ACH instruction. `transactionCode` and `traceNumber` are not accepted: the first is
    derived from the receiver account type and direction, the second is assigned at stage 4.
    `effectiveEntryDate` defaults to the common-layer `requestedExecutionDate`."""

    secCode: Optional[SecCodeLiteral] = None
    direction: Optional[AchDirectionLiteral] = None
    companyId: Optional[str] = Field(default=None, max_length=10)
    companyName: Optional[str] = Field(default=None, max_length=16)
    entryDescription: Optional[str] = Field(default=None, max_length=10)
    sameDay: Optional[bool] = None
    effectiveEntryDate: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    receiver: Optional[AchReceiverBody] = None
    addenda: Optional[str] = Field(default=None, max_length=80)
    authorizationRef: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


class InternalDetailsBody(BaseModel):
    """`postingReference` is not accepted — it is an FK into `ledgerEvents`,
    written asynchronously by the ledger service."""

    transferType: Optional[InternalTransferTypeLiteral] = None
    model_config = ConfigDict(extra="forbid")


class SimulatedReturnBody(BaseModel):
    """Wire returns plan D7: the beneficiary bank returns this wire after it settles.

    The reason code is checked against the return catalog (`return_reasons`) at capture; MS03
    needs `additionalText`.
    """

    reasonCode: str
    additionalText: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


class WireReturnRequest(BaseModel):
    """`POST /workflow/payments/{paymentId}/return` — return a settled outgoing wire now."""

    reasonCode: str
    additionalText: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


AchWindowId = Literal["SAME_DAY_1", "SAME_DAY_2", "SAME_DAY_3", "NEXT_DAY"]


class AchWindowRunRequest(BaseModel):
    """`POST /PaymentRail/Ach/Window/Run` — build, transmit and originate one window now.

    `asOf` is the demo's fast-forward: the business time the run is stamped with (file creation
    date and time, timestamps). `fileReject` makes the simulated operator reject the whole file.
    """

    window: AchWindowId
    settlementDate: date
    asOf: Optional[datetime] = None
    fileReject: Optional[str] = Field(default=None, min_length=1)
    model_config = ConfigDict(extra="forbid")


class AchRejectNoticesRequest(BaseModel):
    """`POST /PaymentRail/Ach/RejectNotices/Run` — deliver the operator's entry reject notices."""

    achFileId: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid")


class AchReturnItemBody(BaseModel):
    """One entry the simulated operator returns. Name the entry by `paymentId`, or by a
    `traceNumber` (one Leafy never issued makes an orphan return, which then needs `amountCents`)."""

    paymentId: Optional[str] = None
    traceNumber: Optional[str] = Field(default=None, pattern=r"^\d{15}$")
    code: str = Field(pattern=r"^R\d{2}$")
    amountCents: Optional[int] = Field(default=None, gt=0)
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _names_one_entry(self):
        if bool(self.paymentId) == bool(self.traceNumber):
            raise ValueError("Give exactly one of paymentId and traceNumber.")
        return self


class AchReturnsRunRequest(BaseModel):
    """`POST /PaymentRail/Ach/Returns/Run` — the operator delivers a return file. `asOf` stands in
    for the clock: it is the file's creation date, which the return deadline is checked against."""

    items: List[AchReturnItemBody] = Field(min_length=1, max_length=50)
    asOf: Optional[datetime] = None
    model_config = ConfigDict(extra="forbid")


class AchRdfiReturnRequest(BaseModel):
    """`POST /PaymentRail/Ach/Inbound/Entries/{paymentId}/Return` — the operator approves returning an
    entry Leafy received as RDFI. `asOf` stands in for the clock the return deadline is checked at."""

    code: str = Field(pattern=r"^R\d{2}$")
    reason: Optional[str] = Field(default=None, max_length=500)
    asOf: Optional[datetime] = None
    model_config = ConfigDict(extra="forbid")


class AchNocItemBody(BaseModel):
    paymentId: Optional[str] = None
    traceNumber: Optional[str] = Field(default=None, pattern=r"^\d{15}$")
    code: str = Field(pattern=r"^C\d{2}$")
    corrected: dict = Field(default_factory=dict)
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _names_one_entry(self):
        if bool(self.paymentId) == bool(self.traceNumber):
            raise ValueError("Give exactly one of paymentId and traceNumber.")
        return self


class AchNocRunRequest(BaseModel):
    """`POST /PaymentRail/Ach/Noc/Run` — the operator delivers a notification-of-change file."""

    items: List[AchNocItemBody] = Field(min_length=1, max_length=50)
    asOf: Optional[datetime] = None
    model_config = ConfigDict(extra="forbid")


InboundScenarioLiteral = Literal["PAYROLL", "CCD-DR", "A-C3-DR", "A-C3-CR", "A-R3"]


class AchInboundEntryBody(BaseModel):
    """One entry the simulated operator sends Leafy. `malformed` damages the record while the file
    control still counts it (the A-R3 gap)."""

    originatorOdfiId: str = Field(pattern=r"^\d{8}$")
    companyName: str = Field(min_length=1, max_length=16)
    companyId: str = Field(min_length=1, max_length=10)
    secCode: Literal["PPD", "CCD"]
    transactionCode: str = Field(pattern=r"^\d{2}$")
    accountNumber: str = Field(min_length=1, max_length=17)
    amountCents: int = Field(gt=0)
    individualName: str = Field(default="", max_length=22)
    individualId: str = Field(default="", max_length=15)
    description: str = Field(default="PAYMENT", max_length=10)
    malformed: bool = False
    model_config = ConfigDict(extra="forbid")


class AchInboundSimulateRequest(BaseModel):
    """`POST /PaymentRail/Ach/Inbound/Simulate` — the operator builds a payment file from a named
    scenario or from `entries` and delivers it to Leafy. `asOf` is the file's creation time and the
    clock the file is received at. `originatorOdfiId` replaces every entry's originating bank id, so
    a repeat run gets fresh trace numbers (the trace is global and unique). A retransmission rebuilds
    the file from a named scenario, so a file made from `entries` cannot be retransmitted."""

    scenario: Optional[InboundScenarioLiteral] = None
    entries: Optional[List[AchInboundEntryBody]] = Field(default=None, min_length=1, max_length=500)
    window: AchWindowId
    settlementDate: date
    asOf: Optional[datetime] = None
    originatorOdfiId: Optional[str] = Field(default=None, pattern=r"^\d{8}$")
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _one_source(self):
        if bool(self.scenario) == bool(self.entries):
            raise ValueError("Give exactly one of scenario and entries.")
        return self


class AchInboundReceiveRequest(BaseModel):
    """`POST /PaymentRail/Ach/Inbound/Receive` — the operator uploads a raw NACHA file with its
    envelope (the file text has no window and a blank settlement date)."""

    text: str = Field(min_length=1)
    window: AchWindowId
    settlementDate: date
    asOf: Optional[datetime] = None
    model_config = ConfigDict(extra="forbid")


class AchInboundSettlementRunRequest(BaseModel):
    """`POST /PaymentRail/Ach/Inbound/Settlement/Run` — the operator's settlement advice for an
    inbound window and direction."""

    window: AchWindowId
    settlementDate: date
    direction: Literal["CREDIT", "DEBIT"] = "CREDIT"
    outcome: Literal["MATCHED", "DELAYED", "UNMATCHED", "EXCEPTION"] = "MATCHED"
    shortByCents: int = Field(default=0, ge=0)
    asOf: Optional[datetime] = None
    model_config = ConfigDict(extra="forbid")


class AchInboundRetransmitRequest(BaseModel):
    """`POST /PaymentRail/Ach/Inbound/Retransmit` — the operator re-sends the complete file for an
    inbound file left incomplete (an open `ACH_FILE_INCOMPLETE`)."""

    achFileId: str = Field(min_length=1)
    asOf: Optional[datetime] = None
    model_config = ConfigDict(extra="forbid")


class AchSettlementRunRequest(BaseModel):
    """`POST /PaymentRail/Ach/Settlement/Run` — the operator's settlement advice for a window.

    `outcome` is the lever: MATCHED, UNMATCHED (short by `shortByCents`), DELAYED (no advice yet)
    or EXCEPTION (settles nothing).
    """

    window: AchWindowId
    settlementDate: date
    direction: Literal["CREDIT", "DEBIT"] = "CREDIT"
    outcome: Literal["MATCHED", "DELAYED", "UNMATCHED", "EXCEPTION"] = "MATCHED"
    shortByCents: int = Field(default=0, ge=0)
    model_config = ConfigDict(extra="forbid")


class SimulatedRejectionBody(BaseModel):
    """Wire rejects plan D3: where an outgoing wire is refused, and with which ISO code.

    The point/code pairing is checked here; whether the code may reject THIS wire (a domestic
    wire cannot be refused by the receiving bank) needs the derived wire type and is checked at
    capture, before anything is stored.
    """

    point: Literal["RAIL", "SETTLEMENT"]
    reasonCode: str = Field(min_length=1)

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _code_fits_point(self):
        if self.reasonCode not in reject_reasons.LEVER_POINTS[self.point]:
            raise ValueError(
                f"reasonCode {self.reasonCode!r} cannot be raised at {self.point}; valid codes: "
                f"{', '.join(sorted(reject_reasons.LEVER_POINTS[self.point]))}."
            )
        return self


# --- The request -------------------------------------------------------------

class PaymentOrderInitiateRequest(BaseModel):
    customerId: str = Field(min_length=1)
    type: PaymentTypeLiteral
    rail: PaymentRailLiteral
    debtor: PaymentDebtorBody
    creditor: PaymentCreditorBody
    instructedAmount: float = Field(gt=0)
    instructedCurrency: str = Field(min_length=3, max_length=3)
    remittance: Optional[PaymentRemittanceBody] = None

    # Common layer (spec `required`, so defaulted rather than optional).
    priority: PriorityLiteral = "NORMAL"
    chargeBearer: ChargeBearerLiteral = "SLEV"
    categoryPurpose: Optional[str] = None
    requestedExecutionDate: Optional[date] = None
    channel: ChannelLiteral = "API"
    idempotencyKey: Optional[str] = None
    # DR-1.1: customer's own internal tracking reference (PO number, contract ID),
    # distinct from endToEndId. Optional; the canonical `payments` spec does not
    # declare it — see `test_payment_document_spec._KNOWN_EXTRAS`.
    clientReference: Optional[str] = None

    # Stage 2. Optional, so every existing caller keeps validating unchanged — with
    # `extra="forbid"` adding an optional field is safe, removing one is not.
    authentication: Optional[AuthenticationAssertionBody] = None

    # Rail-specific envelopes. At most one, and it must match `rail`.
    wireDetails: Optional[WireDetailsBody] = None
    achDetails: Optional[AchDetailsBody] = None
    internalDetails: Optional[InternalDetailsBody] = None

    # Stage 7 demo simulation lever (FR-7.3). Only meaningful for an EXTERNAL wire, whose
    # settlement is deferred to stage 7 (an internal transfer settles atomically in stage 5
    # and ignores this). Defaults to MATCHED, preserving the happy path. The back-office
    # wizard exposes it so all four outcomes are drivable from the screen; an API caller can
    # set it to exercise UNMATCHED/DELAYED/EXCEPTION and their distinct downstream effects.
    # NOT a BIAN initiation field — a simulation control, persisted on the payment doc as
    # `simulatedSettlementOutcome` so it survives a step-up / manual-review hold and resume.
    simulatedSettlementOutcome: Optional[SettlementOutcomeLiteral] = None
    # Reconciliation plan A1 — the correspondent-statement lever. Same contract as the
    # settlement lever above: external wire only, persisted as `simulatedStatementOutcome`
    # so it survives a hold and resume. None = CLEAN.
    simulatedStatementOutcome: Optional[StatementOutcomeLiteral] = None
    # Wire rejects plan D3. Makes an outgoing wire be refused at a chosen point with a chosen
    # ISO reason code. Persisted as `simulatedRejection` for the same hold-and-resume reason.
    simulatedRejection: Optional[SimulatedRejectionBody] = None
    # Wire returns plan D7. The wire settles, then the beneficiary bank returns it in full.
    # WIRE only; persisted as `simulatedReturn` for the same hold-and-resume reason.
    simulatedReturn: Optional[SimulatedReturnBody] = None
    # How the wire's funds reach the beneficiary bank: SERIAL (one pacs.008 along the route, the
    # default) or COVER (a pacs.008 direct plus a pacs.009 COV through the correspondents).
    # WIRE only. Whether a COVER wire has a funding chain is a stage 4 routing question.
    settlementMethod: Optional[SettlementMethodLiteral] = None

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _check_cross_field_rules(self):
        if self.simulatedRejection is not None and self.rail != "WIRE":
            raise ValueError("simulatedRejection applies to the WIRE rail only.")
        if self.simulatedReturn is not None and self.rail != "WIRE":
            raise ValueError("simulatedReturn applies to the WIRE rail only.")
        if self.simulatedReturn is not None and self.simulatedRejection is not None:
            raise ValueError("A wire cannot be both rejected and returned; set one lever.")
        if self.settlementMethod is not None and self.rail != "WIRE":
            raise ValueError("settlementMethod applies to the WIRE rail only.")
        supplied = [n for n in _ENVELOPE_RAIL if getattr(self, n) is not None]
        if len(supplied) > 1:
            raise ValueError(
                f"At most one initiation envelope may be supplied; got {sorted(supplied)}."
            )
        if supplied and _ENVELOPE_RAIL[supplied[0]] != self.rail:
            raise ValueError(
                f"{supplied[0]} may only be supplied when rail is "
                f"{_ENVELOPE_RAIL[supplied[0]]}; rail is {self.rail}."
            )

        # An "on-us wire" — WIRE/ACH to a creditor whose account THIS bank holds — is
        # disallowed at the contract (defect 2026-09-08 `discriminator-conflation`). Such a
        # payment takes the wire's rail path but the internal's settlement path: it settles
        # atomically inside stage 5's ACID block and `settle.py` no-ops, so
        # `settlementStatus`/`settlementPositions` are never written and reconciliation legs
        # 2 and 3 sit at PENDING forever with no failure signal. A move to a held account is
        # a book transfer — use rail=INTERNAL. Doina (Sep 17): "wires should settle only when
        # they reached and completed the clearing & settlement stage"; this rule makes that
        # true for every wire the contract accepts.
        if self.rail in ("WIRE", "ACH") and self.creditor.accountId is not None:
            raise ValueError(
                f"{self.rail} to a creditor held at this bank is not supported — "
                "use rail=INTERNAL for a move to a held account."
            )

        # The spec's validator requires debtor.bic AND creditor.bic to be non-null when
        # rail == WIRE (`validator.$and[1]`). For a creditor we hold, the snapshot resolves
        # the BIC server-side, so demanding it from the caller would reject a perfectly
        # valid internal-account wire. Only an EXTERNAL creditor must carry its own.
        if self.rail == "WIRE" and self.creditor.accountId is None and not self.creditor.bic:
            raise ValueError("creditor.bic is required for an external creditor on the WIRE rail.")

        if self.rail == "ACH":
            self._derive_ach_creditor()

        if self.creditor.accountId is None:
            missing = [f for f in ("accountNo", "name") if not getattr(self.creditor, f)]
            if missing:
                raise ValueError(
                    "An external creditor (no accountId) requires "
                    f"creditor.{' and creditor.'.join(missing)}."
                )

        if self.requestedExecutionDate is None:
            self.requestedExecutionDate = datetime.now(timezone.utc).date()

        if self.instructedCurrency != self.instructedCurrency.upper():
            raise ValueError("instructedCurrency must be an uppercase ISO-4217 code.")

        return self

    def _derive_ach_creditor(self) -> None:
        """An ACH payment's `creditor` slot is the receiver (the other party): routing number,
        account and name come from `achDetails.receiver`. Fill what the caller left out and refuse a
        contradiction. For a DEBIT the money flows the other way, but the request keeps the
        originator's own account in `debtor` and the receiver here; `achDetails.direction` flips the
        money flow (phase 5, decision 10)."""
        ach = self.achDetails
        receiver = ach.receiver if ach else None
        if receiver is None or not (receiver.routingNumber and receiver.accountNumber):
            raise ValueError(
                "An ACH payment requires achDetails.receiver with routingNumber and accountNumber.")
        if (ach.direction or "CREDIT") == "DEBIT" and not ach.authorizationRef:
            raise ValueError(
                "An outgoing ACH debit needs achDetails.authorizationRef: the originator must hold "
                "the receiver's authorization before the entry is created.")
        creditor = self.creditor
        if creditor.accountNo and creditor.accountNo != receiver.accountNumber:
            raise ValueError("creditor.accountNo must equal achDetails.receiver.accountNumber.")
        if creditor.name and receiver.name and creditor.name != receiver.name:
            raise ValueError("creditor.name must equal achDetails.receiver.name.")
        creditor.accountNo = creditor.accountNo or receiver.accountNumber
        creditor.name = creditor.name or receiver.name
        creditor.clearingSystemMemberId = creditor.clearingSystemMemberId or receiver.routingNumber
        creditor.bankCountry = creditor.bankCountry or "US"
        creditor.clearingSystemCode = creditor.clearingSystemCode or "USABA"


class PaymentOrderBulkInitiateRequest(BaseModel):
    """A batch of payment orders. Each item is initiated sequentially so the ACID
    balance writes commit in order (no write conflicts on a shared debtor account).
    A per-item failure is reported in the response, not raised — one bad item does
    not abort the batch."""
    items: List[PaymentOrderInitiateRequest] = Field(min_length=1, max_length=50)
    model_config = ConfigDict(extra="forbid")


def _initiate_body_kind(value: Any) -> str:
    # `items` is the only key that selects the batch shape; everything else, including a
    # malformed body, is validated as a single payment so its 422 is the one clients know.
    return "bulk" if isinstance(value, dict) and "items" in value else "single"


class PaymentOrderInitiateBody(RootModel[Annotated[
    Union[
        Annotated[PaymentOrderInitiateRequest, Tag("single")],
        Annotated[PaymentOrderBulkInitiateRequest, Tag("bulk")],
    ],
    Discriminator(_initiate_body_kind),
]]):
    """`POST /PaymentOrderInitiation/Initiate` body: one payment (unchanged), or `{items: [...]}`.

    A RootModel so FastAPI treats it as a request body; a bare discriminated union is read as
    a query parameter.
    """


class PaymentOrderResumeRequest(BaseModel):
    """`POST /PaymentOrderProcedure/Resume` — re-enter a payment HELD at the step-up gate.

    The channel collects a second factor (the assertion rides on the `Authorization` bearer
    token, exactly as Initiate), then resumes the SAME payment instead of creating a second
    document — one id end to end (Kiran, 2026-09-09).
    """
    paymentId: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid")


class TransactionAuthorizationResolveRequest(BaseModel):
    """`POST /TransactionAuthorization/Resolve` — an operator's manual-review decision on a
    payment HELD at MANUAL_FRAUD_REVIEW (FR-4.13).

    `decision` is "APPROVED" (commit the authorisation the fraud model withheld; the payment
    continues to settlement) or "REJECTED" (terminate to REJECTED — no money has moved).
    """
    paymentId: str = Field(min_length=1)
    decision: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid")


# --- cutoff plan A2: decisions on the four demo-clock holds -------------------
# Each route refuses an untagged payment (400) and a missing one (404). Identities are
# customer/staff ids supplied by the caller; A3 adds the directory that names them.

class PaymentOrderApproveRequest(BaseModel):
    """`POST /PaymentOrderProcedure/Approve` — a second signatory on a PENDING_APPROVAL hold."""
    paymentId: str = Field(min_length=1)
    approverId: str = Field(min_length=1)
    decision: Literal["APPROVED", "REJECTED"]
    model_config = ConfigDict(extra="forbid")


class PaymentOrderFundsRecheckRequest(BaseModel):
    """`POST /PaymentOrderProcedure/FundsRecheck` — re-test a PENDING_FUNDS hold."""
    paymentId: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid")


class ScreeningResolveRequest(BaseModel):
    """`POST /TransactionAuthorization/Screening/Resolve` — an analyst on PENDING_SCREENING."""
    paymentId: str = Field(min_length=1)
    analystId: str = Field(min_length=1)
    outcome: Literal["CLEAR", "HIT"]
    model_config = ConfigDict(extra="forbid")


class CutoffDecisionRequest(BaseModel):
    """`POST /PaymentOrderProcedure/CutoffDecision` — a decision on CUTOFF_EXCEPTION."""
    paymentId: str = Field(min_length=1)
    decision: Literal["EXPEDITE", "NEXT_VALUE_DATE"]
    decidedBy: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid")


class HoldNextValueDateRequest(BaseModel):
    """`POST /PaymentOrderProcedure/HoldNextValueDate` — record a next-value-date decision on
    a pending hold. No state change; the payment warehouses when released."""
    paymentId: str = Field(min_length=1)
    decidedBy: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid")


# Stage 9 — `POST /workflow/exceptions/{exceptionId}/resolve` (doc 24 B4/B6). No BIAN
# service domain (row 9: modeled within the originating domain), so the resolve endpoint rides
# the /workflow ops namespace, sanctioned by the `POST /pipeline/batch/trigger` precedent.
#
# The action enum is the subset of the authored `exceptions` stub's `resolution.action` enum this
# route runs — REPAIR is absent (the incoming UTA flow has its own route, FR-9.IN2) and RETURN is
# legal only for an incoming ACH hold; any other category answers 422.
# `newSettlementOutcome` is only meaningful for RETRY_SETTLEMENT (the operator-chosen
# simulated outcome to re-drive settlement with); it reuses the stage-7 settlement enum.
ResolveActionLiteral = Literal[
    "RETRY_SETTLEMENT", "RETURN_FUNDS", "ACCEPT_DISCREPANCY", "DISMISS",
    # Plan A4. RECHECK / LINK_STATEMENT_ENTRY are accepted here only so the service can
    # answer with the ledger route that runs them (D1a), rather than a bare enum error.
    "POST_ADJUSTMENT", "ESCALATE_TO_CORRESPONDENT", "RECHECK", "LINK_STATEMENT_ENTRY",
    # ACH: an operator approves reversing the customer posting of a rejected entry (A-R1).
    "REVERSE_POSTING",
    # Incoming ACH (phase 6): return a held entry, re-run its decision and post it, or ask for a
    # retransmission of an incomplete file.
    "RETURN", "RETRY_POSTING", "REQUEST_RETRANSMISSION",
]


class ExceptionResolveRequest(BaseModel):
    """`POST /workflow/exceptions/{exceptionId}/resolve` — an operator's resolution of one
    queued exception (doc 24 B4). Resolution is evidence alongside the payment's terminal
    state, never a state change: FAILED stays FAILED even after RETURN_FUNDS restores the
    debtor (B4)."""

    action: ResolveActionLiteral
    note: Optional[str] = None
    # RETRY_SETTLEMENT only — the operator-chosen simulated outcome to re-drive settlement.
    # Ignored for the other actions.
    newSettlementOutcome: Optional[SettlementOutcomeLiteral] = None
    # RETURN only — the R-code to send; default is the code the hold proposed.
    returnCode: Optional[str] = None
    model_config = ConfigDict(extra="forbid")


class InboundMessageRequest(BaseModel):
    """BIAN `POST /FinancialGateway/{id}/Inbound/Initiate` — an arriving external pacs.008.

    A real v14 operation: `FinancialGateway` is SD 30542 with a published semantic API, and
    `Inbound/Initiate` is one of its declared endpoints. So the inbound entry point is BIAN
    alignment rather than an invention (D-IN3).

    ## Why this is a separate contract from `PaymentOrderInitiateRequest`

    An inbound wire is, by definition, a WIRE crediting an account this bank holds — exactly
    the combination `_check_cross_field_rules` rejects for a customer-initiated payment
    (defect 2026-09-08 `discriminator-conflation`). That rule is CORRECT and stays: an
    on-us wire submitted by a customer really is incoherent. What it cannot do is describe
    a message arriving from another bank, which is a different act entirely — no customer,
    no account selection, no rail choice (her L385: the rail is fixed by the channel).

    So the two entry points stay independent. Nothing here relaxes the outbound contract.

    The body is the raw ISO message. It is NOT validated by Pydantic beyond being an object:
    structural validation belongs to `inbound_pacs008.parse`, which runs **after** the raw
    message is persisted (FR-1.IN1) so a malformed message is still stored for inspection.
    Rejecting it at the contract boundary would throw it away — the one outcome her L369
    explicitly requires us to avoid.
    """

    message: dict = Field(
        ...,
        description="The received ISO 20022 pacs.008 document, as sent.",
    )
    model_config = ConfigDict(extra="forbid")


class ReconScenarioRequest(BaseModel):
    """`POST /workflow/demo/recon-scenario` — the walkthrough scenario key. Validated against
    `recon_scenarios.WALKTHROUGH_SCENARIOS` in the route (422), the single source of keys."""

    scenario: str


class CutoffScenarioRequest(BaseModel):
    """`POST /workflow/demo/cutoff-scenario` — start one cutoff scenario on a fresh clock run."""

    scenario: Literal["C1", "C2", "C3", "C4", "C5"]
    # The presenter's browser session; a re-run supersedes only holds from the same session.
    sessionId: Optional[str] = Field(default=None, max_length=64)
    model_config = ConfigDict(extra="forbid")


class CutoffReleaseRequest(BaseModel):
    """`POST /workflow/demo/cutoff-release` — fast-forward one run's held payments to close."""

    runId: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid")


class DemoClockRequest(BaseModel):
    """`POST /workflow/demo/clock` — move one demo clock run. Exactly one action:
    `anchor` (HH:MM ET, forward only), `advanceMinutes` (forward), or `reset` (back to the
    run's start minute)."""

    runId: str = Field(min_length=1)
    anchor: Optional[str] = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    advanceMinutes: Optional[int] = Field(default=None, ge=1, le=240)
    reset: Optional[bool] = None
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _exactly_one_action(self):
        actions = (self.anchor is not None, self.advanceMinutes is not None, bool(self.reset))
        if sum(actions) != 1:
            raise ValueError("Give exactly one of anchor, advanceMinutes or reset.")
        return self


class UtaResolveRequest(BaseModel):
    """`POST /workflow/exceptions/{exceptionId}/uta` — an operator's UTA resolution.

    FR-9.IN2's two structurally different actions, which is why this is not folded into
    `ExceptionResolveRequest`: REPAIR needs an account id (and nothing else does), and
    RETURN needs an ISO return-reason code. A single model would make both optional on every
    action and validate neither.
    """

    action: Literal["REPAIR", "RETURN"]
    # REPAIR only — the account the operator confirms as the true beneficiary.
    matchedAccountId: Optional[str] = None
    # RETURN only — an ISO 20022 ExternalReturnReason1Code.
    returnReasonCode: Optional[str] = None
    # RETURN only — free text the pacs.004 carries (required for MS03).
    returnAdditionalText: Optional[str] = None
    note: Optional[str] = None
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _check_action_fields(self):
        if self.action == "REPAIR" and not self.matchedAccountId:
            raise ValueError("REPAIR requires matchedAccountId — the account to credit.")
        if self.action == "RETURN" and not self.returnReasonCode:
            raise ValueError(
                "RETURN requires returnReasonCode — an ISO ExternalReturnReason1Code "
                "the pacs.004 can quote."
            )
        return self


class InboundSimulateRequest(BaseModel):
    """`POST /FinancialGateway/{id}/Inbound/Simulate` — the manual inbound trigger.

    The demo control for the incoming-wire story. `scenario` names the mutation the
    generated message carries (see `simulate.py` for what each one exercises); HAPPY is the
    default because it is the one a presenter clicks mid-story.

    The optional fields are the "Generate Incoming Wire" modal's inputs (Doina Oct 6). Every
    one omitted reproduces the original random trigger. A DOMESTIC wire has one currency by
    definition, so the beneficiary's currency wins and the originator's is forced equal to it
    (a missing one is filled from the other).
    """

    scenario: Literal[
        "HAPPY", "PARTIAL", "MISMATCH", "SANCTIONS", "FX", "DUPLICATE",
        "INVALID_ACCOUNT", "MISSING_CREDITOR",
    ] = "HAPPY"
    wireType: Optional[WireTypeLiteral] = None
    amount: Optional[float] = Field(default=None, gt=0)
    originatorCurrency: Optional[InboundCurrencyLiteral] = None
    beneficiaryCurrency: Optional[InboundCurrencyLiteral] = None
    # ISO 9362: 8 characters, or 11 with the branch code.
    originatingBankBic: Optional[str] = Field(
        default=None, pattern=r"^[A-Z]{6}[A-Z0-9]{2}([A-Z0-9]{3})?$"
    )
    model_config = ConfigDict(extra="forbid")

    @field_validator("originatingBankBic", mode="before")
    @classmethod
    def _normalise_bic(cls, value):
        # A typed BIC arrives in whatever case the presenter used; the pattern is upper-case.
        return value.strip().upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _domestic_has_one_currency(self):
        if self.wireType != "DOMESTIC":
            return self
        currency = self.beneficiaryCurrency or self.originatorCurrency
        self.beneficiaryCurrency = self.originatorCurrency = currency
        return self


class StatementGenerateRequest(BaseModel):
    """`POST /FinancialGateway/{id}/Statement/Generate` — the manual statement trigger.

    Books every newly-settled outbound wire on the nostro onto the correspondent's next
    camt.053 (reconciliation plan A1). `includeOrphan` adds one line with no internal
    counterpart — the spec's orphaned-settlement case.
    """

    accountCode: Literal["1111", "1121"] = "1111"
    includeOrphan: bool = True
    model_config = ConfigDict(extra="forbid")


class StatementCorrectionRequest(BaseModel):
    """`POST /FinancialGateway/{id}/Statement/Correction` — demo trigger for the
    correspondent's correcting camt.053 after it answered a camt.110 investigation."""

    exceptionId: str
    model_config = ConfigDict(extra="forbid")


class FraudEvaluationRequest(BaseModel):
    """BIAN `POST /FraudEvaluation/Evaluate`.

    Only the payment reference: every scoring input is read from the stored, fully
    orchestrated payment. Accepting an amount or a party here would let a caller score a
    payment that does not exist — and Doina's R9 is explicit that evaluation runs *"against
    the fully orchestrated payment, not the raw initiation."*
    """
    paymentId: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid")


class PaymentConfirmationRequest(BaseModel):
    """BIAN `POST /PaymentConfirmation/Execute` (D8 — the SD has no published API)."""
    paymentId: str = Field(min_length=1)
    model_config = ConfigDict(extra="forbid")


class PaymentSettlementInitiateRequest(BaseModel):
    """BIAN `POST /PaymentSettlement/Initiate` (B6 — SD 40033, no published API).

    Triggers or re-triggers settlement for one payment. The `outcome` field drives
    the simulated settlement response (doc 21 B4): matched (default), delayed,
    unmatched, or exception. When omitted, the saga's own default (matched) applies.
    """
    paymentId: str = Field(min_length=1)
    outcome: Optional[SettlementOutcomeLiteral] = Field(default=None)
    model_config = ConfigDict(extra="forbid")


# --- v14-shaped entry points for the operations above ------------------------
# Each model below carries the same fields as the route it fronts, minus the id that now
# rides in the URL. Validators are reused, not rewritten, so a request is accepted or
# refused exactly as it was on the original route.

class InboundWireSimulation(InboundSimulateRequest):
    """`Inbound/Simulate` as a `simulation` variant of `Inbound/Initiate`."""
    kind: Literal["INBOUND_WIRE"]


class StatementSimulation(StatementGenerateRequest):
    """`Statement/Generate` as a `simulation` variant of `Inbound/Initiate`."""
    kind: Literal["STATEMENT"]


class StatementCorrectionSimulation(StatementCorrectionRequest):
    """`Statement/Correction` as a `simulation` variant of `Inbound/Initiate`."""
    kind: Literal["STATEMENT_CORRECTION"]


InboundSimulation = Annotated[
    Union[InboundWireSimulation, StatementSimulation, StatementCorrectionSimulation],
    Field(discriminator="kind"),
]


class InboundInitiateRequest(BaseModel):
    """`POST /FinancialGateway/{id}/Inbound/Initiate` — a received message OR a simulation.

    Exactly one of `message` / `simulation`. `message` alone is the original contract
    (a raw pacs.008). `simulation` is the one-click demo control: the correspondent's side
    of the conversation, generated by us and sent through the same gateway door.
    """
    messageType: Optional[Literal["pacs.008", "camt.053"]] = None
    message: Optional[dict] = Field(
        default=None, description="The received ISO 20022 document, as sent.",
    )
    simulation: Optional[InboundSimulation] = None
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _exactly_one_source(self):
        if (self.message is None) == (self.simulation is None):
            raise ValueError("Exactly one of message or simulation is required.")
        if self.simulation is not None and self.messageType is not None:
            raise ValueError("messageType applies to message only.")
        return self


class TransactionAuthorizationGrantRequest(BaseModel):
    """`POST /TransactionAuthorization/{id}/Grant` — a decision on a held payment.

    Serves two holds, chosen by the payment's state: MANUAL_FRAUD_REVIEW (`decision` only)
    and PENDING_APPROVAL (a second signatory: `decision` and `approverId`).
    """
    decision: Literal["APPROVED", "REJECTED"]
    approverId: Optional[str] = Field(default=None, min_length=1)
    model_config = ConfigDict(extra="forbid")


class TransactionAuthorizationExchangeRequest(BaseModel):
    """`POST /TransactionAuthorization/{id}/Exchange` — an analyst's sanctions-screening
    decision on a payment held at PENDING_SCREENING."""
    analystId: str = Field(min_length=1)
    outcome: Literal["CLEAR", "HIT"]
    model_config = ConfigDict(extra="forbid")


class PaymentRailControlRequest(BaseModel):
    """`POST /PaymentRail/{id}/Control` — a cutoff-window decision on a held payment.

    `controlAction` selects the operation, as on `CurrentAccount/Control`:
    - "CutoffDecision": `decision` + `decidedBy` (payment at CUTOFF_EXCEPTION)
    - "HoldNextValueDate": `decidedBy` + `reason` (no state change)
    """
    controlAction: Literal["CutoffDecision", "HoldNextValueDate"]
    decision: Optional[Literal["EXPEDITE", "NEXT_VALUE_DATE"]] = None
    decidedBy: str = Field(min_length=1)
    reason: Optional[str] = Field(default=None, min_length=1)
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def _action_fields(self):
        if self.controlAction == "CutoffDecision" and self.decision is None:
            raise ValueError("decision is required for CutoffDecision.")
        if self.controlAction == "HoldNextValueDate" and self.reason is None:
            raise ValueError("reason is required for HoldNextValueDate.")
        return self
