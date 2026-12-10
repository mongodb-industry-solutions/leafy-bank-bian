"""Stage 7 — clearing & settlement. Doc 21 §4.

Four kinds of test, per the playbook's Phase H:

* **behaviour** — one per R-row that changes runtime behaviour, driven through the saga
* **the four outcomes** — B4's matched/delayed/unmatched/exception, each driven through the
  real route, not monkeypatched (defect 2026-09-01 `unreachable-control`)
* **the settlement model** — B5's correspondent/central-bank selection
* **regression** — the internal transfer still settles in stage 5's ACID block; settle is a no-op

Spec conformance for `settlementPositions` lives in the conformance suite once Q51 ratifies
the shape. The `settlementStatus` enum values are asserted here against the spec's array.
"""

import pytest

from tests.test_payments_service import (  # reuse the fixtures, don't fork them
    joined,
    DEBTOR,
    CUST_D,
    _initiate,
    _initiate_external,
    CREDITOR,
    db,          # noqa: F401 - pytest fixture
    service,     # noqa: F401 - pytest fixture
)


def _payment(db):
    pays = getattr(db["payments"], "docs", None) or db["payments"].inserted
    return joined(db, pays[0])


def _settlement_positions(db):
    return getattr(db.get("settlementPositions"), "docs", None) or []


# --- R1/R15: internal transfer settles in stage 5, settle is a no-op -----------

def test_an_internal_transfer_is_already_settled_when_settle_runs(service, db):
    """B3 — for a book transfer, settlement IS the money move. `settle.run` is a no-op."""
    payment = _initiate(service)  # INTERNAL rail
    assert payment["status"] == "SETTLED"
    # settlementStatus is never written for an internal transfer — the key may be absent.
    assert _payment(db)["lifecycle"].get("settlementStatus") is None, (
        "settle.run must not stamp settlementStatus on an internal transfer — "
        "it was never external, so the axis is unused"
    )
    assert _settlement_positions(db) == [], "no settlementPositions for an internal transfer"


# --- B4: her four outcomes, each driven through the real saga ------------------

def test_matched_outcome_settles_the_payment(service, db):
    """B4 matched → settlementStatus SETTLED, currentState SETTLED, settlementPositions written."""
    from contexts.payment_settlement import settle
    from tests.test_payments_service import FakeConnection
    _initiate_external(service, settlement_outcome="MATCHED")
    settle.complete_due(FakeConnection(db), "leafy_bank_bian", delay_seconds=0)  # deferred completion (36215b1)

    payment = _payment(db)
    assert payment["lifecycle"]["currentState"] == "SETTLED"
    assert payment["lifecycle"]["settlementStatus"] == "SETTLED"
    assert payment["clearing"]["settledAt"] is not None
    assert payment["clearing"]["batchRef"] is not None

    positions = _settlement_positions(db)
    assert len(positions) == 1
    assert positions[0]["outcome"] == "MATCHED"
    assert positions[0]["settlementStatus"] == "SETTLED"
    assert positions[0]["simulated"] is True


def test_delayed_outcome_holds_at_in_progress(service, db):
    """B4 delayed → settlementStatus PENDING, currentState stays IN_PROGRESS, saga halts."""
    _initiate_external(service, settlement_outcome="DELAYED")

    payment = _payment(db)
    assert payment["lifecycle"]["currentState"] == "IN_PROGRESS"
    assert payment["lifecycle"]["settlementStatus"] == "PENDING"
    assert payment["clearing"]["settledAt"] is None
    assert payment["clearing"]["settlementDate"] is not None, "delayed has a future value date"

    positions = _settlement_positions(db)
    assert len(positions) == 1, "FR-7.4: a position is written for every outcome, including delayed"
    assert positions[0]["outcome"] == "DELAYED"
    assert positions[0]["actualAmount"] is None, "delayed: actual settlement not yet known"
    assert positions[0]["expectedAmount"] is not None


def test_unmatched_outcome_settles_like_matched_and_leaves_the_gap_to_the_statement(service, db):
    """Sep 17 L1264-1270 + reconciliation plan Decision 1: UNMATCHED still settles, captured
    like MATCHED (PENDING, then complete_due). The $24,975 arrives on the correspondent's
    camt.053 (FEE_DEDUCTED), so stage 7 records no actual amount and no discrepancy."""
    _initiate_external(service, settlement_outcome="UNMATCHED")

    payment = _payment(db)
    assert payment["lifecycle"]["currentState"] == "IN_PROGRESS"
    assert payment["lifecycle"]["settlementStatus"] == "PENDING"
    assert payment["clearing"]["settlementAccountCode"] in {"1111", "1121"}
    assert payment["clearing"]["discrepancyAmount"] is None

    positions = _settlement_positions(db)
    assert len(positions) == 1
    assert positions[0]["outcome"] == "UNMATCHED"
    assert positions[0]["settlementStatus"] == "SETTLED"
    assert positions[0]["expectedAmount"] == payment["amount"]
    assert positions[0]["actualAmount"] is None


def test_the_settled_flip_stamps_when_the_statement_line_is_due(service, db):
    """A2/A3 — `expectedWindow` is written at completion, when the correspondent can book."""
    from contexts.payment_settlement import settle
    from tests.test_payments_service import FakeConnection
    _initiate_external(service)
    assert settle.complete_due(FakeConnection(db), "leafy_bank_bian", delay_seconds=0) == 1

    window = _settlement_positions(db)[0]["expectedWindow"]
    assert (window["by"] - window["from"]).total_seconds() == settle._STATEMENT_EXPECTED_WITHIN_SECONDS


def test_exception_outcome_settles_a_domestic_wire_and_arms_the_return(service, db):
    """Wire returns D7: EXCEPTION on a domestic wire is captured like MATCHED (a position is
    written, settlement PENDING) with the AC04 return lever, and is returned after settlement."""
    _initiate_external(service, settlement_outcome="EXCEPTION")

    payment = _payment(db)
    assert payment["lifecycle"]["currentState"] == "IN_PROGRESS"
    assert payment["lifecycle"]["settlementStatus"] == "PENDING"
    assert payment["simulatedReturn"] == {"reasonCode": "AC04"}

    positions = _settlement_positions(db)
    assert len(positions) == 1
    assert positions[0]["outcome"] == "MATCHED"


# --- B4: every settlementStatus value is from the spec enum -------------------

_SPEC_SETTLEMENT_STATUS_ENUM = {"PENDING", "SETTLED", "FAILED", "RETURNED", None}


@pytest.mark.parametrize("outcome,expected_status", [
    # MATCHED and UNMATCHED are captured at PENDING; complete_due flips them to SETTLED.
    ("MATCHED", "PENDING"),
    ("DELAYED", "PENDING"),
    ("UNMATCHED", "PENDING"),
    ("EXCEPTION", "PENDING"),
])
def test_every_settlement_status_is_in_the_spec_enum(service, db, outcome, expected_status):
    """The 2026-04-28 enum-drift rule: every value sourced from the spec's enum array."""
    _initiate_external(service, settlement_outcome=outcome)
    status = _payment(db)["lifecycle"]["settlementStatus"]
    assert status in _SPEC_SETTLEMENT_STATUS_ENUM
    assert status == expected_status


# --- FR-7.3: the outcome is an enum, not a free string (Doina Sep 17) -----------

def test_an_unknown_settlement_outcome_is_rejected_at_the_contract():
    """Doina: "defined as string in the db - shouldn't it be as enums". The request boundary
    admits only MATCHED/UNMATCHED/DELAYED/EXCEPTION — a free string 422's here, instead of
    reaching `_OUTCOME_TO_STATUS` and raising KeyError → HTTP 500 as it did before.
    """
    from pydantic import ValidationError

    from api_models import PaymentSettlementInitiateRequest

    for bad in ("bogus", "matched", "Settled", ""):
        with pytest.raises(ValidationError):
            PaymentSettlementInitiateRequest(paymentId="PAY-1", outcome=bad)

    # The four legal values construct cleanly.
    for ok in ("MATCHED", "UNMATCHED", "DELAYED", "EXCEPTION", None):
        PaymentSettlementInitiateRequest(paymentId="PAY-1", outcome=ok)


def test_the_initiate_request_accepts_the_simulation_outcome():
    """The wizard control threads through `simulatedSettlementOutcome` on the Initiate
    contract (default None → MATCHED happy path)."""
    from api_models import PaymentOrderInitiateRequest

    # A minimal valid external-wire request carrying the simulation lever.
    req = PaymentOrderInitiateRequest(
        customerId="CUST-1", type="CREDIT_TRANSFER", rail="WIRE",
        debtor={"accountId": "ACC-1"},
        creditor={"accountNo": "9999", "name": "Acme", "bic": "BARCGB22"},
        instructedAmount=100.0, instructedCurrency="USD",
        simulatedSettlementOutcome="UNMATCHED",
    )
    assert req.simulatedSettlementOutcome == "UNMATCHED"
    # Default is None — the saga treats that as MATCHED.
    plain = PaymentOrderInitiateRequest(
        customerId="CUST-1", type="CREDIT_TRANSFER", rail="WIRE",
        debtor={"accountId": "ACC-1"},
        creditor={"accountNo": "9999", "name": "Acme", "bic": "BARCGB22"},
        instructedAmount=100.0, instructedCurrency="USD",
    )
    assert plain.simulatedSettlementOutcome is None


# --- B5: settlement model selection -------------------------------------------

def test_a_correspondent_wire_settles_through_nostro(service, db):
    """B5 model 1 — a wire that required a correspondent settles via Cr 1111 Nostro.

    The routing module resolves a correspondent BIC from `_CORRESPONDENT_BY_COUNTRY` when
    `network == SWIFT`. The fixture uses `bankCountry: "GB"` which maps to `BARCGB22`.
    """
    _initiate(
        service,
        creditor_account_ref=None,
        creditor_party={"accountNo": "9876543210", "name": "Acme Corp",
                        "bic": "BARCGB22", "bankName": "Barclays", "bankCountry": "GB"},
        payment_rail="WIRE",
        wire_details={
            "wireType": "INTERNATIONAL",
            "messageDefinitionIdentifier": "pain.001.001.09",
            "network": "SWIFT",
        },
    )
    positions = _settlement_positions(db)
    assert len(positions) == 1
    assert positions[0]["model"] == "CORRESPONDENT"
    assert positions[0]["settlementAccountCode"] == "1111"
    # GL 1111 is named for both of its uses (correspondent nostro and central bank cash).
    selected = next(c for c in _payment(db)["checks"] if c["name"] == "settlement_model_selected")
    assert "1111 (Nostro/Central Bank Cash)" in selected["detail"]


def test_a_domestic_wire_settles_through_central_bank(service, db):
    """B5 model 2 — a domestic wire with no correspondent settles via Cr 1121 Reserves."""
    _initiate_external(
        service,
        wire_details={
            "wireType": "DOMESTIC",
            "messageDefinitionIdentifier": "pain.001.001.09",
            "network": "FEDWIRE",
        },
    )
    positions = _settlement_positions(db)
    assert len(positions) == 1
    assert positions[0]["model"] == "CENTRAL_BANK"
    assert positions[0]["settlementAccountCode"] == "1121"


# --- R12: settlementPositions shape ------------------------------------------

def test_settlement_positions_carries_the_payment_id_both_ways(service, db):
    """R12 — the settlementPosition is traceable to the payment and vice versa."""
    _initiate_external(service)
    payment = _payment(db)
    positions = _settlement_positions(db)
    assert positions[0]["paymentId"] == payment["paymentId"]


# --- FR-7.4 / FR-7.6: position shape (expected/actual + FX) --------------------

def test_a_cross_border_fx_wire_records_the_fx_exchange_on_the_position(service, db):
    """FR-7.6 — a cross-border FX wire records the correspondent/nostro FX exchange
    (fxRate, instructed amount/currency, settlement amount/currency) on the
    settlementPositions doc. FR-7.4: expectedAmount is the clearing amount (read from the
    transactions doc), distinct from grossAmount (the FX-diverged settlement amount)."""
    _initiate_external(service, instructed_currency="EUR", instructed_amount=1000.0)

    payment = _payment(db)
    assert payment["fxRate"] is not None, "FX applied — debtor USD, instructed EUR"

    positions = _settlement_positions(db)
    assert len(positions) == 1
    pos = positions[0]

    # FR-7.6: the FX exchange is recorded on the position.
    assert pos["fxRate"] == payment["fxRate"]
    assert pos["instructedAmount"] == 1000.0
    assert pos["instructedCurrency"] == "EUR"
    assert pos["settlementAmount"] == payment["amount"]
    assert pos["settlementCurrency"] == payment["currency"]

    # FR-7.4: expected (clearing amount from the transactions doc) vs gross (settlement
    # amount) are distinct on an FX wire.
    txn = db["transactions"].find_one({"paymentId": payment["paymentId"]})
    assert pos["expectedAmount"] == txn["amount"]
    assert pos["grossAmount"] == payment["amount"]
    assert pos["expectedAmount"] != pos["grossAmount"], (
        "FX wire: the clearing amount (txn) must differ from the settlement amount (payment)"
    )


def test_an_operator_settlement_credits_the_gpi_trail_synchronously(service, db):
    """GPI on the `defer=False` path: intermediate hops and the ACCC in one go."""
    _initiate(
        service, creditor_account_ref=None, payment_rail="WIRE",
        creditor_party={"accountNo": "9876543210", "name": "Acme Corp", "bic": "NWBKGB2L",
                        "bankName": "NatWest", "bankCountry": "GB"},
        wire_details={"wireType": "INTERNATIONAL",
                      "messageDefinitionIdentifier": "pain.001.001.09", "network": "SWIFT"},
        settlement_outcome="DELAYED",
    )
    payment = _payment(db)
    assert payment["tracking"]["trackingStatus"] == "SENT", "a delayed wire stops at stage 5"

    service.settle_payment(payment["paymentId"], outcome="MATCHED")

    events = sorted((d for d in db["paymentEvents"].docs if d["kind"] == "GPI"),
                    key=lambda d: d["seq"])
    assert [e["gpiStatus"] for e in events] == ["ACSP", "ACSP", "ACSP", "ACCC"]
    assert _payment(db)["tracking"]["trackingStatus"] == "CREDITED"


# --- settle_payment rebuilds its context from the stored document ------------------

def _held_wire(service, db, **over):
    _initiate_external(service, settlement_outcome="DELAYED", **over)
    return _payment(db)


def test_the_settlement_context_reads_the_stored_document_not_guessed_fields(service, db):
    """An FX wire: `amount` is the converted figure, `instructedAmount` what the customer typed.
    The context must carry the instructed one, the stored `type`, and the top-level customer."""
    payment = _held_wire(service, db, instructed_amount=100.0, instructed_currency="EUR",
                         payment_type="CREDIT_TRANSFER")
    assert payment["amount"] != payment["instructedAmount"], "needs an FX payment to prove it"

    ctx = service._settlement_context(payment, "MATCHED", "IN_PROGRESS")

    assert ctx.payment_type == payment["type"]
    assert ctx.payment_rail == "WIRE"
    assert ctx.customer_ref == payment["customerId"] == CUST_D
    assert ctx.instructed_amount == payment["instructedAmount"] == 100.0
    assert ctx.instructed_currency == "EUR"
    assert ctx.wire_details == payment["wireDetails"]


def test_an_ach_debit_is_not_rebuilt_as_a_credit_transfer(service, db):
    """The old rebuild read `paymentType` (stored as `type`), so every payment became a
    CREDIT_TRANSFER. Stage 7 is still wire-only, so this checks the context and does not settle."""
    payment = dict(_held_wire(service, db))
    payment["type"] = "DIRECT_DEBIT"
    payment["rail"] = "ACH"
    payment["achDetails"] = {"secCode": "CCD", "direction": "DEBIT"}

    ctx = service._settlement_context(payment, None, "IN_PROGRESS")

    assert ctx.payment_type == "DIRECT_DEBIT"
    assert ctx.payment_rail == "ACH"
    assert ctx.ach_details == {"secCode": "CCD", "direction": "DEBIT"}


def test_the_settlement_context_keeps_the_demo_clock_and_the_simulated_levers(service, db):
    payment = dict(_held_wire(service, db))
    payment["demo"] = {"clockRunId": "CLK-test"}
    payment["simulatedReturn"] = {"reasonCode": "AC04"}

    ctx = service._settlement_context(payment, "MATCHED", "IN_PROGRESS")

    assert ctx.clock_run_id == "CLK-test"
    assert ctx.simulated_return == {"reasonCode": "AC04"}


def test_the_operators_outcome_replaces_the_stored_lever(service, db):
    """The stored lever is DELAYED. Settling with no outcome means MATCHED, so a retry cannot
    settle as DELAYED again."""
    payment = _held_wire(service, db)
    assert payment["simulatedSettlementOutcome"] == "DELAYED"

    assert service._settlement_context(payment, None, "IN_PROGRESS").settlement_outcome is None
    assert service._settlement_context(payment, "UNMATCHED", "IN_PROGRESS").settlement_outcome \
        == "UNMATCHED"
