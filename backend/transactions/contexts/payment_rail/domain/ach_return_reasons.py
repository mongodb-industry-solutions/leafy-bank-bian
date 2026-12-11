"""ACH return reason codes (R-codes) and notification-of-change codes (C-codes).

ACH (NACHA) Lifecycle Requirements, Dec 3, stage 9. Pure: no I/O, no clock. Leafy Bank is the ODFI
here: it receives returns and NOCs from the operator, and checks each code against the entry it
claims to return before anything is recorded.

Scope is PPD (consumer) and CCD (business) only. The PDF names R01 (insufficient funds, debits only),
R02, R03, R10, R29 and, for the 60-day consumer window, R05, R07 and R11. The consumer-only codes
are PPD only and R29 is CCD only, so a return that contradicts its entry's SEC code is refused.
Deadlines are not here: `ach_windows.return_deadline` owns them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

CREDIT, DEBIT = "CREDIT", "DEBIT"
PPD, CCD = "PPD", "CCD"
RDFI = "RDFI"

_BOTH_DIRECTIONS = frozenset({CREDIT, DEBIT})
_BOTH_SEC = frozenset({PPD, CCD})


class ReturnReasonError(ValueError):
    """The code is unknown, or cannot return an entry of this direction and SEC code."""


class ChangeCodeError(ValueError):
    """The NOC change code is unknown, or its corrected data is malformed."""


@dataclass(frozen=True)
class ReturnReason:
    code: str
    text: str
    initiator: str = RDFI


# code -> (text, directions it may return, SEC codes it may return)
_RETURNS: dict[str, tuple[str, frozenset, frozenset]] = {
    "R01": ("Insufficient funds", frozenset({DEBIT}), _BOTH_SEC),
    "R02": ("Account closed", _BOTH_DIRECTIONS, _BOTH_SEC),
    "R03": ("No account / unable to locate account", _BOTH_DIRECTIONS, _BOTH_SEC),
    "R05": ("Unauthorized debit to consumer account", frozenset({DEBIT}), frozenset({PPD})),
    "R07": ("Authorization revoked by customer", frozenset({DEBIT}), frozenset({PPD})),
    "R10": ("Customer advises not authorized", frozenset({DEBIT}), frozenset({PPD})),
    "R11": ("Customer advises entry not in accordance with the authorization",
            frozenset({DEBIT}), frozenset({PPD})),
    "R16": ("Account frozen / entry returned per OFAC instruction", _BOTH_DIRECTIONS, _BOTH_SEC),
    "R29": ("Corporate customer advises not authorized", frozenset({DEBIT}), frozenset({CCD})),
}


def return_codes() -> tuple[str, ...]:
    return tuple(_RETURNS)


def return_text(code: Optional[str]) -> Optional[str]:
    entry = _RETURNS.get(code) if isinstance(code, str) else None
    return entry[0] if entry else None


RETURN_TEXT_WIDTH = 44          # addenda 99 `addendaInformation`


def rdfi_return_text(code: str) -> str:
    """The reason text Leafy writes in a return it sends as the RDFI, cut to the addenda field."""
    text = return_text(code)
    if text is None:
        raise ReturnReasonError(
            f"Unknown return reason code {code!r}; valid codes: {', '.join(_RETURNS)}.")
    return text[:RETURN_TEXT_WIDTH].rstrip()


def resolve_return(code: Optional[str], direction: str, sec_code: str) -> ReturnReason:
    """The catalog record for `code`, or `ReturnReasonError` if it cannot return this entry."""
    entry = _RETURNS.get(code) if isinstance(code, str) else None
    if entry is None:
        raise ReturnReasonError(
            f"Unknown return reason code {code!r}; valid codes: {', '.join(_RETURNS)}.")
    text, directions, sec_codes = entry
    if direction not in directions:
        raise ReturnReasonError(
            f"Return code {code} ({text}) cannot return an ACH {direction.lower()}.")
    if sec_code not in sec_codes:
        raise ReturnReasonError(
            f"Return code {code} ({text}) cannot return a {sec_code} entry.")
    return ReturnReason(code=code, text=text)


# --- Notification of change ---------------------------------------------------------------

CORRECTED_DATA_WIDTH = 29
_ROUTING_WIDTH, _ACCOUNT_WIDTH, _TXN_CODE_WIDTH = 9, 17, 2

# change code -> (text, the receiver fields it corrects, in corrected-data order)
_CHANGES: dict[str, tuple[str, tuple[str, ...]]] = {
    "C01": ("Incorrect account number", ("accountNumber",)),
    "C02": ("Incorrect routing number", ("routingNumber",)),
    "C03": ("Incorrect routing number and account number", ("routingNumber", "accountNumber")),
    "C05": ("Incorrect transaction code", ("transactionCode",)),
}
_WIDTH = {"routingNumber": _ROUTING_WIDTH, "accountNumber": _ACCOUNT_WIDTH,
          "transactionCode": _TXN_CODE_WIDTH}


def change_codes() -> tuple[str, ...]:
    return tuple(_CHANGES)


def change_text(code: Optional[str]) -> Optional[str]:
    entry = _CHANGES.get(code) if isinstance(code, str) else None
    return entry[0] if entry else None


def corrected_fields(code: str) -> tuple[str, ...]:
    """The receiver fields a change code corrects, in the order they sit in the corrected data."""
    try:
        return _CHANGES[code][1]
    except KeyError:
        raise ChangeCodeError(
            f"Unknown change code {code!r}; valid codes: {', '.join(_CHANGES)}.") from None


def format_corrected_data(code: str, values: dict) -> str:
    """The 29-character corrected-data field of a type 98 addenda record."""
    parts = []
    for name in corrected_fields(code):
        value = str(values.get(name) or "")
        if not value or len(value) > _WIDTH[name]:
            raise ChangeCodeError(
                f"{code} needs {name} of at most {_WIDTH[name]} characters, got {value!r}.")
        parts.append(value.ljust(_WIDTH[name]))
    return "".join(parts).ljust(CORRECTED_DATA_WIDTH)


def parse_corrected_data(code: str, data: str) -> dict:
    """The corrected values a change code carries, or `ChangeCodeError` when a field is blank."""
    out, start = {}, 0
    for name in corrected_fields(code):
        width = _WIDTH[name]
        value = str(data or "")[start:start + width].strip()
        if not value:
            raise ChangeCodeError(f"{code} corrected data has no {name}.")
        out[name] = value
        start += width
    return out


# Leafy sends one notification of change as the RDFI: the transaction code it found.
RDFI_CHANGE_CODE = "C05"


def rdfi_noc_corrected_data(change_code: str, values: dict) -> str:
    """The corrected-data field of a NOC Leafy sends as the RDFI. Only C05 (the corrected
    transaction code) is sent: the demo data can detect a wrong code, not a former account."""
    if change_code != RDFI_CHANGE_CODE:
        raise ChangeCodeError(
            f"Leafy sends only {RDFI_CHANGE_CODE} as the RDFI, not {change_code!r}.")
    return format_corrected_data(change_code, values)
