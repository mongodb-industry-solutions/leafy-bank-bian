"""Stage 3 checks for an outgoing ACH entry. Pure: no DB, no clock reads.

Each rule is one named check with the offending field, so the trail shows which rule refused
(FR-3.9). Rules are the phase 2 validators (`ach_validation`) plus the simulated routing
directory and the originator exposure limit. A failing rule refuses the payment at stage 3
(the caller's error); the same-day limit is NOT here, because an over-limit entry is not refused,
it goes next-day (stage 4).

`entry_checks` returns `[(name, field, [Issue, ...])]` in a fixed order. An empty issue list
means the rule passed.
"""

from __future__ import annotations

from datetime import date

from contexts.payment_rail.domain import ach_config, ach_directory, ach_validation

MAX_AMOUNT_CENTS = 9_999_999_999          # the NACHA amount field is 10 digits


def entry_checks(ach: dict, *, amount_cents: int, today: date, exposure_used_cents: int,
                 config: ach_config.AchConfig = ach_config.DEFAULT_CONFIG) -> list:
    receiver = ach.get("receiver") or {}
    return [
        ("ach_originator_valid", "achDetails.companyId", _originator(ach)),
        ("ach_receiver_valid", "achDetails.receiver", _receiver(receiver)),
        ("ach_transaction_code_valid", "achDetails.transactionCode", _codes(ach, receiver)),
        ("ach_effective_date_valid", "achDetails.effectiveEntryDate", _effective_date(ach, today)),
        ("ach_amount_valid", "instructedAmount", _amount(amount_cents)),
        ("ach_exposure_limit", "instructedAmount",
         _exposure(amount_cents, exposure_used_cents, config)),
    ]


def _originator(ach: dict) -> list:
    return [ach_validation.Issue("ORIGINATOR_FIELD_MISSING", f"{label} is required")
            for label, key in (("company ID", "companyId"), ("company name", "companyName"),
                               ("entry description", "entryDescription"))
            if not ach.get(key)]


def _receiver(receiver: dict) -> list:
    issues = []
    if not receiver.get("accountNumber"):
        issues.append(ach_validation.Issue("RECEIVER_ACCOUNT_MISSING", "receiver account number is required"))
    if receiver.get("accountType") not in (ach_validation.CHECKING, ach_validation.SAVINGS):
        issues.append(ach_validation.Issue("RECEIVER_ACCOUNT_TYPE_MISSING",
                                           "receiver account type (CHECKING or SAVINGS) is required"))
    routing = str(receiver.get("routingNumber") or "")
    found = ach_validation.routing_number_issues(routing)
    issues.extend(found)
    if not found and not ach_directory.in_leafy_directory(routing):
        issues.append(ach_validation.Issue(
            "ROUTING_NOT_IN_DIRECTORY", f"routing number {routing} is not in the routing directory"))
    return issues


def _codes(ach: dict, receiver: dict) -> list:
    issues = []
    code, account_type = ach.get("transactionCode"), receiver.get("accountType")
    if not code:
        issues.append(ach_validation.Issue(
            "TXN_CODE_MISSING", "no transaction code could be derived from the receiver account type"))
    else:
        issues.extend(ach_validation.transaction_code_issues(
            code, account_type, ach.get("direction") or ach_validation.CREDIT))
    issues.extend(ach_validation.sec_code_issues(ach.get("secCode"), receiver.get("receiverType")))
    return issues


def _effective_date(ach: dict, today: date) -> list:
    raw = ach.get("effectiveEntryDate")
    if not raw:
        return [ach_validation.Issue("EFFECTIVE_DATE_MISSING", "effective entry date is required")]
    try:
        effective = date.fromisoformat(raw)
    except ValueError:
        return [ach_validation.Issue("EFFECTIVE_DATE_FORMAT", f"{raw!r} is not an ISO date")]
    return ach_validation.effective_date_issues(effective, today)


def _amount(amount_cents: int) -> list:
    if amount_cents <= 0 or amount_cents > MAX_AMOUNT_CENTS:
        return [ach_validation.Issue(
            "AMOUNT_RANGE", f"{amount_cents} cents is outside 1..{MAX_AMOUNT_CENTS} (NACHA's 10 digits)")]
    return []


def _exposure(amount_cents: int, used_cents: int, config: ach_config.AchConfig) -> list:
    if used_cents + amount_cents > config.exposure_limit_cents:
        return [ach_validation.Issue(
            "EXPOSURE_LIMIT",
            f"{used_cents + amount_cents} cents of ACH entries today would exceed the originator "
            f"exposure limit of {config.exposure_limit_cents} cents")]
    return []
