"""Entry-level ACH validation rules. Pure: stdlib plus the banking-day calendar, no I/O.

Every check returns a list of `Issue`s (empty means valid) rather than raising, so stage 3 can
record each failed rule as its own check and the agents can read the codes.

Scope (Dec 3 requirements): USD, PPD for consumer receivers and CCD for business receivers.
Anything else is out of scope and refused here. There is no routing-number directory in the
demo; the checksum is validated here and the simulated directory comes with the rail adapter.
"""

from __future__ import annotations

from datetime import date
from typing import NamedTuple

from shared import banking_calendar

from . import nacha_records as rec

CHECKING, SAVINGS = "CHECKING", "SAVINGS"
CREDIT, DEBIT = "CREDIT", "DEBIT"
CONSUMER, BUSINESS = "CONSUMER", "BUSINESS"

_TRANSACTION_CODES = {
    (CHECKING, CREDIT): "22", (CHECKING, DEBIT): "27",
    (SAVINGS, CREDIT): "32", (SAVINGS, DEBIT): "37",
}
_SEC_FOR_RECEIVER = {CONSUMER: rec.SEC_PPD, BUSINESS: rec.SEC_CCD}
_ROUTING_WEIGHTS = (3, 7, 1, 3, 7, 1, 3, 7, 1)


class Issue(NamedTuple):
    code: str
    message: str


def routing_number_issues(routing_number: str) -> list[Issue]:
    """Nine digits that pass the 3-7-1 checksum."""
    text = str(routing_number)
    if len(text) != 9 or not text.isdigit():
        return [Issue("ROUTING_FORMAT", f"routing number must be 9 digits, got {text!r}")]
    if sum(w * int(d) for w, d in zip(_ROUTING_WEIGHTS, text)) % 10:
        return [Issue("ROUTING_CHECKSUM", f"routing number {text} fails the checksum")]
    return []


def routing_check_digit(odfi_id: str) -> str:
    """The ninth digit of the routing number whose first eight digits are `odfi_id`."""
    text = str(odfi_id)
    if len(text) != 8 or not text.isdigit():
        raise ValueError(f"routing id must be 8 digits, got {odfi_id!r}")
    return str(-sum(w * int(d) for w, d in zip(_ROUTING_WEIGHTS, text)) % 10)


def transaction_code(account_type: str, direction: str) -> str:
    """The code a customer-supplied account type and direction call for: 22/27 checking
    credit/debit, 32/37 savings credit/debit."""
    try:
        return _TRANSACTION_CODES[(account_type, direction)]
    except KeyError:
        raise ValueError(f"no transaction code for {account_type!r} {direction!r}") from None


def transaction_code_issues(code: str, account_type: str, direction: str) -> list[Issue]:
    """The code must be one Leafy originates, and must agree with both the account type and the
    credit or debit direction supplied at entry."""
    code = str(code)
    if code not in rec.ORIGINATION_CODES:
        return [Issue("TXN_CODE_UNSUPPORTED",
                      f"transaction code {code!r} is not one of 22, 27, 32, 37")]
    issues = []
    if (code in rec.CHECKING_CODES) != (account_type == CHECKING) or account_type not in (
            CHECKING, SAVINGS):
        issues.append(Issue("TXN_CODE_ACCOUNT_TYPE",
                            f"code {code} does not match a {account_type} account"))
    if direction not in (CREDIT, DEBIT) or rec.is_credit(code) != (direction == CREDIT):
        issues.append(Issue("TXN_CODE_DIRECTION", f"code {code} does not match a {direction}"))
    return issues


def sec_code_for(receiver_type: str) -> str:
    """PPD for a consumer receiver, CCD for a business one."""
    try:
        return _SEC_FOR_RECEIVER[receiver_type]
    except KeyError:
        raise ValueError(f"unknown receiver type {receiver_type!r}") from None


def sec_code_issues(sec_code: str, receiver_type: str) -> list[Issue]:
    """SEC must be PPD or CCD, and must match the receiver account type. PPD and CCD say nothing
    about credit or debit, so direction plays no part."""
    if sec_code not in rec.SUPPORTED_SEC:
        return [Issue("SEC_UNSUPPORTED",
                      f"SEC code {sec_code!r} is out of scope; only PPD and CCD are supported")]
    if receiver_type not in _SEC_FOR_RECEIVER:
        return [Issue("RECEIVER_TYPE_UNKNOWN", f"unknown receiver type {receiver_type!r}")]
    if _SEC_FOR_RECEIVER[receiver_type] != sec_code:
        return [Issue("SEC_RECEIVER_MISMATCH",
                      f"{sec_code} does not match a {receiver_type} receiver account")]
    return []


def build_trace_number(odfi_id: str, sequence: int) -> str:
    """The 8-digit ODFI id plus a 7-digit sequence. The counter that supplies `sequence` needs
    persistence and is not part of this module."""
    if len(str(odfi_id)) != 8 or not str(odfi_id).isdigit():
        raise ValueError(f"ODFI id must be 8 digits, got {odfi_id!r}")
    if not 0 <= sequence <= 9_999_999:
        raise ValueError(f"trace sequence must fit 7 digits, got {sequence}")
    return f"{odfi_id}{sequence:07d}"


def parse_trace_number(trace_number: str) -> tuple[str, int]:
    text = str(trace_number)
    if len(text) != 15 or not text.isdigit():
        raise ValueError(f"trace number must be 15 digits, got {text!r}")
    return text[:8], int(text[8:])


def effective_date_issues(effective_date: date, today: date) -> list[Issue]:
    """Today or a future date must be a banking day. A date before today is allowed: the entry
    is eligible for Same Day ACH and is processed today (Doina, Dec 3)."""
    if effective_date >= today and not banking_calendar.is_banking_day(effective_date):
        return [Issue("EFFECTIVE_DATE_NOT_BANKING_DAY",
                      f"{effective_date.isoformat()} is not a banking day")]
    return []
