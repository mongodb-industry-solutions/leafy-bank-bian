"""Settlement legs: a COVER or RETURN row beside a payment's own must not change what the ledger
reads as "the position" or "the attempt" (wire foundation, step 2).

Nothing writes a COVER or RETURN row yet; these seed them, because the readers have to be right
before the first one is written. A row without `leg` is a legacy PRIMARY, which every other test
in this suite already relies on.
"""

from __future__ import annotations

from datetime import datetime, timezone

from services import statement_matching
from services.reconciliation_service import LEG_MATCH, RECONCILED, compute_reconciliation
from tests._fakedb import FakeConnection
from tests.test_stage_eight import (
    _PAY, _SP, _EVT_SET, _execution, _payment, _position, _principal_event, _settlement_event,
    _subledger,
)

_EARLY = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
_LATE = datetime(2026, 12, 1, 9, 5, tzinfo=timezone.utc)


def _wire_connection(*, positions: list[dict], executions: list[dict] | None = None):
    c = FakeConnection()
    c.seed("payments", [_payment(rail="WIRE", amount=25000.0, state="SETTLED")])
    c.seed("paymentExecutions", executions or [_execution()])
    c.seed("settlementPositions", positions)
    c.seed("ledgerEvents", [_principal_event(credit_code="1131"), _settlement_event()])
    c.seed("subLedgerEntries", [_subledger(_EVT_SET)])
    return c


def _cover_position(leg: str = "COVER") -> dict:
    return {**_position(gross=24000.0, status="PENDING", actual=None), "leg": leg,
            "settlementPositionId": "SP-cover", "createdAt": _LATE}


def test_a_later_cover_position_does_not_become_the_payments_position():
    primary = {**_position(), "leg": "PRIMARY", "createdAt": _EARLY}
    c = _wire_connection(positions=[primary, _cover_position()])

    check = compute_reconciliation(_PAY, c, "db")

    assert [lg.result for lg in check.legs] == [LEG_MATCH, LEG_MATCH, LEG_MATCH]
    assert check.overall == RECONCILED
    assert check.settlement_position_id == _SP


def test_a_later_return_position_does_not_become_the_payments_position():
    primary = {**_position(), "leg": "PRIMARY", "createdAt": _EARLY}
    c = _wire_connection(positions=[primary, _cover_position("RETURN")])

    check = compute_reconciliation(_PAY, c, "db")

    assert check.overall == RECONCILED
    assert check.settlement_position_id == _SP


def test_a_superseded_position_is_not_read():
    old = {**_position(gross=1.0, status="PENDING", actual=None), "leg": "SUPERSEDED-1",
           "settlementPositionId": "SP-old", "createdAt": _LATE}
    primary = {**_position(), "leg": "PRIMARY", "createdAt": _EARLY}
    c = _wire_connection(positions=[primary, old])

    check = compute_reconciliation(_PAY, c, "db")

    assert check.settlement_position_id == _SP
    assert check.overall == RECONCILED


def test_a_cover_execution_is_not_the_current_attempt():
    cover = {**_execution(amount=24000.0, ack_code=None), "paymentExecutionId": "PE-cover",
             "attempt": 2, "leg": "COVER", "messageType": "pacs.009"}
    primary = {**_execution(), "leg": "PRIMARY", "messageType": "pacs.008"}
    c = _wire_connection(positions=[{**_position(), "leg": "PRIMARY", "createdAt": _EARLY}],
                         executions=[primary, cover])

    check = compute_reconciliation(_PAY, c, "db")

    assert check.legs[0].result == LEG_MATCH
    assert check.overall == RECONCILED


def test_statement_matching_pairs_a_line_with_the_primary_position():
    c = FakeConnection()
    positions = c.seed("settlementPositions", [
        {**_position(actual=None), "leg": "PRIMARY", "createdAt": _EARLY,
         "expectedCurrency": "USD"},
        {**_cover_position(), "settlementAccountCode": "1111", "createdAt": _LATE},
    ])

    found = statement_matching._match_line(
        positions, "1111", "USD", {"reference": _PAY, "currency": "USD"})

    assert found["settlementPositionId"] == _SP
