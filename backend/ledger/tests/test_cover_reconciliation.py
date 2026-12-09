"""Reconciliation of a COVER wire (wire cover plan C6, decision D3).

The cover adds no GL event: one `-SETTLEMENT` event per payment. Leg 2 still ties the PRIMARY
position to it, and for a COVER wire it also requires the pacs.009 funds to have settled first.
"""

from datetime import datetime, timezone

from services.reconciliation_service import (
    LEG_MATCH,
    LEG_MISMATCH,
    RECONCILED,
    DISCREPANT,
    compute_reconciliation,
)
from tests._fakedb import FakeConnection
from tests.test_stage_eight import (
    _EVT_SET,
    _JNL,
    _PAY,
    _execution,
    _payment,
    _position,
    _principal_event,
    _settlement_event,
    _subledger,
)

_T0 = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
_T1 = datetime(2026, 12, 9, 10, 0, 5, tzinfo=timezone.utc)


def _cover_position(**over):
    return {**_position(), "settlementPositionId": "SP-COVER", "leg": "COVER",
            "createdAt": _T0, "settledAt": _T0, **over}


def _wire(method, positions):
    c = FakeConnection()
    payment = _payment(rail="WIRE", amount=25000.0, state="SETTLED", journal_ref=_JNL)
    payment["settlementMethod"] = method
    c.seed("payments", [payment])
    c.seed("paymentExecutions", [_execution()])
    c.seed("settlementPositions", positions)
    c.seed("ledgerEvents", [_principal_event(credit_code="1131"), _settlement_event()])
    c.seed("subLedgerEntries", [_subledger(_EVT_SET)])
    return c


def _primary(**over):
    return {**_position(), "leg": "PRIMARY", "createdAt": _T1, **over}


def test_a_cover_wire_reconciles_when_the_cover_settled_first():
    check = compute_reconciliation(_PAY, _wire("COVER", [_cover_position(), _primary()]), "db")

    assert check.legs[1].result == LEG_MATCH
    assert "Cover (pacs.009) settled before the credit" in check.legs[1].detail
    assert check.overall == RECONCILED


def test_a_cover_wire_with_no_cover_position_is_a_discrepancy():
    check = compute_reconciliation(_PAY, _wire("COVER", [_primary()]), "db")

    assert check.legs[1].result == LEG_MISMATCH
    assert "no cover settlement position" in check.legs[1].detail
    assert check.overall == DISCREPANT


def test_a_cover_that_settled_after_the_credit_position_is_a_discrepancy():
    late = _cover_position(createdAt=_T1, settledAt=_T1)
    check = compute_reconciliation(
        _PAY, _wire("COVER", [late, _primary(createdAt=_T0)]), "db")

    assert check.legs[1].result == LEG_MISMATCH
    assert "must settle first" in check.legs[1].detail


def test_a_cover_with_the_wrong_amount_is_a_discrepancy():
    check = compute_reconciliation(
        _PAY, _wire("COVER", [_cover_position(grossAmount=24000.0), _primary()]), "db")

    assert check.legs[1].result == LEG_MISMATCH


def test_a_serial_wire_ignores_cover_entirely():
    check = compute_reconciliation(_PAY, _wire("SERIAL", [_primary()]), "db")
    assert check.legs[1].result == LEG_MATCH and check.overall == RECONCILED

    legacy = compute_reconciliation(_PAY, _wire(None, [_position()]), "db")
    assert legacy.overall == RECONCILED


def test_the_cover_position_never_stands_in_for_the_primary():
    only_cover = compute_reconciliation(_PAY, _wire("COVER", [_cover_position()]), "db")
    assert only_cover.legs[1].result != LEG_MATCH
