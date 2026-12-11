"""Reject reason catalog: which ISO 20022 status-reason codes may reject a wire, and who raises them.

Wire Processing Extensions PDF, "Rejects & Returns". Pure: no I/O, no clock. The structured
reject record (R2) and the simulation levers (R5) resolve their code through `resolve()`, so an
unknown code, or one that cannot happen to this payment, is refused at the contract instead of
being stored.

The PDF names four codes (AC03, RC01, RR03, RR04). AC01, AC04 and FF01 are already emitted by
the code (inbound acceptance, rail NACK) and stay valid so nothing regresses (plan decision D1).

A DOMESTIC outgoing wire cannot be rejected by the receiving bank: a domestic refusal arrives
after settlement and is a return (PDF "Rules"), handled by the returns step. So AC03 and RR03
raised by a receiving bank apply to INTERNATIONAL outgoing wires only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

OUTGOING = "OUTGOING"
INCOMING = "INCOMING"

DOMESTIC = "DOMESTIC"
INTERNATIONAL = "INTERNATIONAL"

RECEIVING_BANK = "RECEIVING_BANK"
NETWORK_OR_INTERMEDIARY = "NETWORK_OR_INTERMEDIARY"
OWN_COMPLIANCE = "OWN_COMPLIANCE"
BANK_VALIDATION = "BANK_VALIDATION"

_ANY_WIRE = frozenset({DOMESTIC, INTERNATIONAL})
_CROSS_BORDER = frozenset({INTERNATIONAL})


class RejectReasonError(ValueError):
    """The reason code is unknown, or cannot reject this direction and wire type."""


@dataclass(frozen=True)
class RejectReason:
    code: str
    text: str
    initiator: str


@dataclass(frozen=True)
class _Entry:
    code: str
    text: str
    # direction -> (initiator, wire types the code can reject). A direction not listed is refused.
    rules: dict


_CATALOG: dict[str, _Entry] = {
    entry.code: entry
    for entry in (
        _Entry("AC03", "Invalid beneficiary account number", {
            OUTGOING: (RECEIVING_BANK, _CROSS_BORDER),
            INCOMING: (BANK_VALIDATION, _ANY_WIRE),
        }),
        _Entry("RC01", "Incorrect bank identifier", {
            OUTGOING: (NETWORK_OR_INTERMEDIARY, _ANY_WIRE),
        }),
        _Entry("RR03", "Missing creditor name or address", {
            OUTGOING: (RECEIVING_BANK, _CROSS_BORDER),
            INCOMING: (BANK_VALIDATION, _ANY_WIRE),
        }),
        _Entry("RR04", "Compliance hold", {
            OUTGOING: (OWN_COMPLIANCE, _ANY_WIRE),
            INCOMING: (OWN_COMPLIANCE, _ANY_WIRE),
        }),
        _Entry("AC01", "Beneficiary account number is incorrect or unknown", {
            INCOMING: (BANK_VALIDATION, _ANY_WIRE),
        }),
        _Entry("AC04", "Beneficiary account is closed", {
            INCOMING: (BANK_VALIDATION, _ANY_WIRE),
        }),
        _Entry("FF01", "Invalid file format or message refused by the rail", {
            OUTGOING: (NETWORK_OR_INTERMEDIARY, _ANY_WIRE),
        }),
    )
}


class PaymentRejected(ValueError):
    """A business refusal that carries its structured reason to the saga.

    A plain `ValueError` still terminates a payment; this subclass lets the raiser say which
    catalog code and initiator the stored reject record should carry.
    """

    def __init__(self, message: str, *, reason_code: Optional[str] = None,
                 initiator: Optional[str] = None):
        super().__init__(message)
        self.reason_code = reason_code
        self.initiator = initiator
        # Set by the lifecycle runner once the REJECTED payment is stored, so a caller that
        # wants to show the rejected payment (the HTTP route) can fetch it.
        self.payment_id: Optional[str] = None


def text_for(code: Optional[str]) -> Optional[str]:
    """Catalog text for `code`, or None for no code or an unknown one. Never raises."""
    entry = _CATALOG.get(code) if isinstance(code, str) else None
    return entry.text if entry else None


def codes() -> tuple[str, ...]:
    return tuple(_CATALOG)


def codes_for(direction: str, wire_type: str) -> tuple[str, ...]:
    """Codes that may reject a payment of this direction and wire type, for UI selectors."""
    return tuple(
        code for code, entry in _CATALOG.items()
        if direction in entry.rules and wire_type in entry.rules[direction][1]
    )


def resolve(code: Optional[str], direction: str, wire_type: str) -> RejectReason:
    """The catalog record for `code`, or `RejectReasonError` if it cannot reject this payment."""
    entry = _CATALOG.get(code) if isinstance(code, str) else None
    if entry is None:
        raise RejectReasonError(
            f"Unknown reject reason code {code!r}; valid codes: {', '.join(_CATALOG)}."
        )
    rule = entry.rules.get(direction)
    if rule is None or wire_type not in rule[1]:
        raise RejectReasonError(
            f"Reason code {entry.code} cannot reject a {wire_type} {direction} wire"
            + (
                "; a domestic refusal by the receiving bank is a return after settlement."
                if direction == OUTGOING and wire_type == DOMESTIC
                else "."
            )
        )
    return RejectReason(code=entry.code, text=entry.text, initiator=rule[0])


# --- the simulation lever (`simulatedRejection`, plan D3) ---------------------------------
# `RAIL`: the rail refuses the pacs.008 at stage 5, before any money moves. `SETTLEMENT`: at
# stage 7, after posting and before the settlement position is written, the receiving bank, an
# intermediary or our own compliance rejects. The codes each point can raise:
RAIL = "RAIL"
SETTLEMENT = "SETTLEMENT"
LEVER_POINTS = {
    RAIL: frozenset({"FF01", "RC01"}),
    SETTLEMENT: frozenset({"AC03", "RC01", "RR03", "RR04"}),
}

# The gpi hop that reports a rejection, by code: `None` is the creditor agent, 1 is our own hop,
# 2 the first agent after us (the sender correspondent, or the creditor agent without one).
GPI_REJECT_AT = {"AC03": None, "RR03": None, "RC01": 2, "RR04": 1, "FF01": 2}


def validate_lever(point: Optional[str], code: Optional[str], wire_type: Optional[str]) -> RejectReason:
    """The catalog record for a `simulatedRejection` on an outgoing wire, or `RejectReasonError`.

    The code must be one this point can raise AND one that may reject this wire type
    (a domestic wire cannot be refused by the receiving bank).
    """
    if point not in LEVER_POINTS:
        raise RejectReasonError(
            f"Unknown rejection point {point!r}; valid points: {', '.join(LEVER_POINTS)}."
        )
    if code not in LEVER_POINTS[point]:
        raise RejectReasonError(
            f"Reason code {code!r} cannot be raised at {point}; valid codes: "
            f"{', '.join(sorted(LEVER_POINTS[point]))}."
        )
    return resolve(code, OUTGOING, wire_type)
