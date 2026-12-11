"""Return reason catalog: which ISO 20022 reason codes may return a settled wire, and who raises them.

Wire Processing Extensions PDF, "Rejects & Returns". Pure: no I/O, no clock. The structured
return record and the `simulatedReturn` lever resolve their code through `resolve()`, so an unknown
code, or one that cannot return this payment, is refused at the contract instead of being stored.

The PDF names AC04, AC03 and MS03 (MS03 "with additional text"). AC01 and RR04 are already
emitted by the unable-to-apply return (`pacs004.py`), so they stay valid for INCOMING only, the same
"stay valid so nothing regresses" rule `reject_reasons` applies.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

OUTGOING = "OUTGOING"
INCOMING = "INCOMING"

BENEFICIARY_BANK = "BENEFICIARY_BANK"
OWN_BANK = "OWN_BANK"

TEXT_REQUIRED_CODE = "MS03"


class ReturnReasonError(ValueError):
    """The reason code is unknown, cannot return this direction, or lacks its required text."""


@dataclass(frozen=True)
class ReturnReason:
    code: str
    text: str
    initiator: str
    additional_text: Optional[str] = None


# code -> (text, directions it may return)
_CATALOG: dict[str, tuple[str, frozenset]] = {
    "AC04": ("Closed beneficiary account", frozenset({OUTGOING, INCOMING})),
    "AC03": ("Invalid beneficiary account number", frozenset({OUTGOING, INCOMING})),
    "MS03": ("Unable to apply (no reason specified)", frozenset({OUTGOING, INCOMING})),
    "AC01": ("Beneficiary account number is incorrect or unknown", frozenset({INCOMING})),
    "RR04": ("Regulatory reason", frozenset({INCOMING})),
}

_INITIATOR = {OUTGOING: BENEFICIARY_BANK, INCOMING: OWN_BANK}


def codes_for(direction: str) -> tuple[str, ...]:
    """Codes that may return a payment of this direction, for UI selectors."""
    return tuple(code for code, (_, dirs) in _CATALOG.items() if direction in dirs)


def text_for(code: Optional[str]) -> Optional[str]:
    entry = _CATALOG.get(code) if isinstance(code, str) else None
    return entry[0] if entry else None


def resolve(code: Optional[str], direction: str, additional_text: Optional[str] = None) -> ReturnReason:
    """The catalog record for `code`, or `ReturnReasonError` if it cannot return this payment."""
    entry = _CATALOG.get(code) if isinstance(code, str) else None
    if entry is None:
        raise ReturnReasonError(
            f"Unknown return reason code {code!r}; valid codes: {', '.join(_CATALOG)}."
        )
    text, directions = entry
    if direction not in directions:
        raise ReturnReasonError(f"Reason code {code} cannot return a {direction} wire.")
    extra = (additional_text or "").strip() or None
    if code == TEXT_REQUIRED_CODE and extra is None:
        raise ReturnReasonError(f"Reason code {code} requires additional text.")
    return ReturnReason(code=code, text=text, initiator=_INITIATOR[direction], additional_text=extra)
