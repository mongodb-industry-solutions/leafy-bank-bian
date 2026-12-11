"""The debit authorization check (Dec 3, Q2). Pure: no DB, no clock reads.

An outgoing ACH debit pulls money from a receiver's account, so the originator needs that
account holder's permission first (a NACHA operating rule). The demo does not capture consent; it
checks an authorization RECORD, and blocks origination when the record is missing, revoked or out
of scope. This is an internal control only; it does not verify anything with the payer's bank.

The record must exist, be ACTIVE, belong to the originating customer, and cover the account and the
payment: the receiver's routing and account number, the SEC code, the amount against its ceiling, and
the entry date against its validity window. The evidence differs by SEC code: a consumer (PPD) debit
needs a written or similarly authenticated authorization; a business (CCD) debit needs an agreement
between the businesses.

`check` returns None when the debit is authorized, or an `Issue` whose code names the refusal.
"""

from __future__ import annotations

from datetime import date
from typing import NamedTuple, Optional

ACTIVE = "ACTIVE"
PPD, CCD = "PPD", "CCD"
EVIDENCE_FOR_SEC = {
    PPD: frozenset({"WRITTEN", "AUTHENTICATED"}),
    CCD: frozenset({"AGREEMENT"}),
}


class Issue(NamedTuple):
    code: str
    message: str


def receiver_matches(held: dict, receiver: dict) -> bool:
    """The record's routing and account number (and account type, when both name one) are this
    receiver's."""
    for field in ("routingNumber", "accountNumber"):
        if str(held.get(field) or "") != str(receiver.get(field) or ""):
            return False
    held_type, given_type = held.get("accountType"), receiver.get("accountType")
    return not (held_type and given_type and held_type != given_type)


def check(record: Optional[dict], *, ref: Optional[str], customer_id: str, receiver: dict,
          sec_code: str, amount_cents: int, today: date,
          original_receiver: Optional[dict] = None) -> Optional[Issue]:
    """`original_receiver` is the receiver as the customer supplied it, when a NOC correction
    replaced it (`achDetails.receiverCorrection.original`). The authorization binds to the account
    the payer authorized, so it covers the entry when either the corrected or the original matches."""
    if not ref:
        return Issue("AUTHORIZATION_MISSING",
                     "An ACH debit needs an authorization reference (achDetails.authorizationRef).")
    if record is None:
        return Issue("AUTHORIZATION_NOT_FOUND", f"No authorization record {ref}.")
    if record.get("customerId") != customer_id:
        return Issue("AUTHORIZATION_NOT_OURS",
                     f"Authorization {ref} was not granted to {customer_id}.")
    if record.get("status") != ACTIVE:
        return Issue("AUTHORIZATION_REVOKED",
                     f"Authorization {ref} is {record.get('status')}, not ACTIVE.")
    held = record.get("receiver") or {}
    if not any(receiver_matches(held, r) for r in (receiver, original_receiver) if r):
        for field, label in (("routingNumber", "routing number"), ("accountNumber", "account number")):
            if str(held.get(field) or "") != str(receiver.get(field) or ""):
                return Issue("AUTHORIZATION_OUT_OF_SCOPE",
                             f"Authorization {ref} does not cover this receiver's {label}.")
        return Issue("AUTHORIZATION_OUT_OF_SCOPE",
                     f"Authorization {ref} covers a {held.get('accountType')} account, not "
                     f"{receiver.get('accountType')}.")
    if record.get("secCode") != sec_code:
        return Issue("AUTHORIZATION_OUT_OF_SCOPE",
                     f"Authorization {ref} covers {record.get('secCode')} entries, not {sec_code}.")
    evidence = (record.get("evidence") or {}).get("type")
    if evidence not in EVIDENCE_FOR_SEC.get(sec_code, frozenset()):
        return Issue("AUTHORIZATION_OUT_OF_SCOPE",
                     f"Authorization {ref} carries {evidence or 'no'} evidence; a {sec_code} debit "
                     f"needs {' or '.join(sorted(EVIDENCE_FOR_SEC.get(sec_code, ())))}.")
    scope = record.get("scope") or {}
    ceiling = scope.get("maxAmountCents")
    if ceiling is not None and amount_cents > ceiling:
        return Issue("AUTHORIZATION_OUT_OF_SCOPE",
                     f"{amount_cents} cents exceeds the {ceiling} cents authorization ceiling.")
    start, end = scope.get("validFrom"), scope.get("validTo")
    if (start and today < date.fromisoformat(start)) or (end and today > date.fromisoformat(end)):
        return Issue("AUTHORIZATION_OUT_OF_SCOPE",
                     f"Authorization {ref} is valid {start or '…'} to {end or '…'}, not {today}.")
    return None
