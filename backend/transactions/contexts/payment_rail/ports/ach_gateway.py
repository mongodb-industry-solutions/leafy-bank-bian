"""The ACH operator port: a file out, an acknowledgement, reject notices, settlement advices, and
return and NOC files in, and payment files in with their settlement advices.

Same shape as `rail.RailGateway` for wires, but the unit is a file, not a message. It knows
nothing about `payments`, `PaymentContext` or Mongo, so the operator can move behind HTTP or a
real FedACH connection without the origination job changing. The implementation is
`adapters/simulated_fedach.SimulatedFedAch`.

`NullAchGateway` refuses every file and says why, like `rail.NullRailGateway`: a context built
without a gateway must not look acknowledged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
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


@dataclass(frozen=True)
class AchReturnItem:
    """One entry the receiving bank sends back, described by what the return file must carry.
    The details of the original entry are the caller's to supply: the operator is stateless."""

    original_trace_number: str
    return_code: str
    amount_cents: int
    original_transaction_code: str
    sec_code: str
    receiving_routing_number: str
    account_number: str
    individual_name: str = ""
    individual_id: str = ""
    company_name: str = ""
    company_id: str = ""


@dataclass(frozen=True)
class AchNocItem:
    """One notification of change: the original entry's details plus the corrected data."""

    original_trace_number: str
    change_code: str
    corrected: dict
    original_transaction_code: str
    sec_code: str
    receiving_routing_number: str
    account_number: str
    individual_name: str = ""
    individual_id: str = ""
    company_name: str = ""
    company_id: str = ""


@dataclass(frozen=True)
class AchInboundEntry:
    """One entry an originator's bank sends to Leafy, described by what the file must carry.
    `malformed` writes the record with a damaged field while the file control still counts it."""

    originator_odfi_id: str
    company_name: str
    company_id: str
    sec_code: str
    transaction_code: str
    account_number: str
    amount_cents: int
    individual_name: str = ""
    individual_id: str = ""
    description: str = "PAYMENT"
    malformed: bool = False


@dataclass(frozen=True)
class AchInboundFile:
    """An inbound NACHA file and the operator's delivery envelope (`window`, `settlementDate`):
    the file text has no window, and its batch settlement date is blank."""

    text: str
    delivery: dict


class AchGatewayUnavailable(ValueError):
    """No operator is configured, so no return or NOC file can arrive."""


class AchGateway(Protocol):
    def transmit(self, text: str, *, ach_file_id: str,
                 reject_reason: Optional[str] = None) -> AchFileAck: ...

    def reject_notices(self, text: str) -> list[AchRejectNotice]: ...

    def settlement_advice(self, *, window: str, direction: str, settlement_date: str,
                          expected_cents: int, rejected_cents: int, outcome: str,
                          short_by_cents: int = 0) -> Optional[AchSettlementAdvice]: ...

    def return_file(self, items: list[AchReturnItem], *, now_et: datetime) -> str: ...

    def noc_file(self, items: list[AchNocItem], *, now_et: datetime) -> str: ...

    def rdfi_return_file(self, items: list[AchReturnItem], *, now_et: datetime,
                         first_sequence: int = 1) -> dict: ...

    def rdfi_noc_file(self, items: list[AchNocItem], *, now_et: datetime,
                      first_sequence: int = 1) -> dict: ...

    def inbound_file(self, entries: list[AchInboundEntry], *, window: str, settlement_date: str,
                     now_et: datetime, file_id_modifier: str = "A",
                     scenario: Optional[str] = None) -> AchInboundFile: ...

    def inbound_advice(self, *, window: str, direction: str, settlement_date: str,
                       expected_cents: int, outcome: str,
                       short_by_cents: int = 0) -> Optional[AchSettlementAdvice]: ...

    def retransmit(self, entries: list[AchInboundEntry], *, window: str, settlement_date: str,
                   now_et: datetime, file_id_modifier: str = "B",
                   scenario: Optional[str] = None) -> AchInboundFile: ...


class NullAchGateway:
    def transmit(self, text: str, *, ach_file_id: str,
                 reject_reason: Optional[str] = None) -> AchFileAck:
        return AchFileAck(accepted=False, reason="No ACH operator gateway is configured.")

    def reject_notices(self, text: str) -> list[AchRejectNotice]:
        return []

    def settlement_advice(self, **_: object) -> None:
        return None

    def return_file(self, items: list[AchReturnItem], *, now_et: datetime) -> str:
        raise AchGatewayUnavailable("No ACH operator gateway is configured.")

    def noc_file(self, items: list[AchNocItem], *, now_et: datetime) -> str:
        raise AchGatewayUnavailable("No ACH operator gateway is configured.")

    def rdfi_return_file(self, items: list[AchReturnItem], **_: object) -> dict:
        raise AchGatewayUnavailable("No ACH operator gateway is configured.")

    def rdfi_noc_file(self, items: list[AchNocItem], **_: object) -> dict:
        raise AchGatewayUnavailable("No ACH operator gateway is configured.")

    def inbound_file(self, entries: list[AchInboundEntry], **_: object) -> AchInboundFile:
        raise AchGatewayUnavailable("No ACH operator gateway is configured.")

    def inbound_advice(self, **_: object) -> None:
        return None

    def retransmit(self, entries: list[AchInboundEntry], **_: object) -> AchInboundFile:
        raise AchGatewayUnavailable("No ACH operator gateway is configured.")
