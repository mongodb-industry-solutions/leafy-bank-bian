"""The ACH operator port: a file out, an acknowledgement, reject notices and settlement advices in.

Same shape as `rail.RailGateway` for wires, but the unit is a file, not a message. It knows
nothing about `payments`, `PaymentContext` or Mongo, so the operator can move behind HTTP or a
real FedACH connection without the origination job changing. The implementation is
`adapters/simulated_fedach.SimulatedFedAch`.

`NullAchGateway` refuses every file and says why, like `rail.NullRailGateway`: a context built
without a gateway must not look acknowledged.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass(frozen=True)
class AchFileAck:
    """The operator's receipt for a file. Entry rejects arrive separately (reject notices)."""

    accepted: bool
    file_ref: Optional[str] = None
    reason: Optional[str] = None
    simulated: bool = True


@dataclass(frozen=True)
class AchRejectNotice:
    """The operator refuses one entry before settlement. Not a NACHA R-code (those are returns,
    sent by a receiving bank)."""

    trace_number: str
    reason_code: str
    reason_text: str
    simulated: bool = True


@dataclass(frozen=True)
class AchSettlementAdvice:
    """What the operator says it settled for one window and direction."""

    advice_ref: str
    window: str
    direction: str
    settlement_date: str
    actual_cents: int
    outcome: str
    simulated: bool = True


class AchGateway(Protocol):
    def transmit(self, text: str, *, ach_file_id: str,
                 reject_reason: Optional[str] = None) -> AchFileAck: ...

    def reject_notices(self, text: str) -> list[AchRejectNotice]: ...

    def settlement_advice(self, *, window: str, direction: str, settlement_date: str,
                          expected_cents: int, rejected_cents: int, outcome: str,
                          short_by_cents: int = 0) -> Optional[AchSettlementAdvice]: ...


class NullAchGateway:
    def transmit(self, text: str, *, ach_file_id: str,
                 reject_reason: Optional[str] = None) -> AchFileAck:
        return AchFileAck(accepted=False, reason="No ACH operator gateway is configured.")

    def reject_notices(self, text: str) -> list[AchRejectNotice]:
        return []

    def settlement_advice(self, **_: object) -> None:
        return None
