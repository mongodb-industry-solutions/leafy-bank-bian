"""Leafy as RDFI: what to do with one incoming ACH entry (stages 3 and 4). Pure: no DB, no clock.

`decide` is the ordered decision table of phase 6 (decision 6). Rows run in order and the first row
that matches wins:

 1 the entry's RDFI id is not Leafy's                          HOLD            WRONG_RDFI
 2 the trace starts with Leafy's own id (on-us loop-back)      HOLD            ON_US_ENTRY
 3 prenote or non-posting code, or an SEC code that is not
   PPD or CCD                                                  HOLD            UNSUPPORTED_ENTRY
 4 no customer account carries the account number              HOLD (UTA)      NO_ACCOUNT      R03
 5 the account is CLOSED                                       RETURN_PROPOSED ACCOUNT_CLOSED  R02
 6 the account is DORMANT or FROZEN, or a restriction blocks
   this side of the entry                                      HOLD            ACCOUNT_RESTRICTED R16
 7 the originator hits the sanctions screen                    HOLD            FRAUD_REVIEW    R16
 8 the transaction code disagrees with the account type        APPLY_WITH_NOC  (C05)
 9 a debit exceeds the available balance                       HOLD            INSUFFICIENT_FUNDS R01
10 otherwise                                                   QUEUE

Row 8 is a flag, not a stop: the entry is still applied, so a hold that a later row finds (row 9
above all) wins over the NOC. Read as a stop, a savings debit sent with a checking code would skip
the funds check. A hold at any row beats the NOC; among holds the table order decides (an account
both restricted and short of funds reports the restriction).

Nothing is returned automatically (decision 15). A hold carries the code the operator is expected
to send and the deadline for it (`ach_windows.return_deadline`); the deadline is the settlement
date's, so a late debit shows how long the operator has left.

The result is `{outcome, cause, proposedReturnCode, returnDeadline, reason, evidence, nocPending,
checks}`; `checks` are `{name, result, detail}` rows for the rows the entry reached, in order.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Optional

from contexts.fraud_evaluation.domain import sanctions
from contexts.party_authentication.domain import entitlement_policy
from contexts.payment_order_initiation.domain import checks
from contexts.payment_orchestration.domain import ach_windows
from contexts.payment_rail.domain import ach_config, ach_validation, nacha_records as rec
from contexts.payment_rail.domain.ach_inbound_mapping import entry_direction

QUEUE, HOLD, RETURN_PROPOSED, APPLY_WITH_NOC = "QUEUE", "HOLD", "RETURN_PROPOSED", "APPLY_WITH_NOC"
POSTS = frozenset({QUEUE, APPLY_WITH_NOC})

WRONG_RDFI, ON_US_ENTRY, UNSUPPORTED_ENTRY = "WRONG_RDFI", "ON_US_ENTRY", "UNSUPPORTED_ENTRY"
NO_ACCOUNT, ACCOUNT_CLOSED, ACCOUNT_RESTRICTED = "NO_ACCOUNT", "ACCOUNT_CLOSED", "ACCOUNT_RESTRICTED"
FRAUD_REVIEW, INSUFFICIENT_FUNDS = "FRAUD_REVIEW", "INSUFFICIENT_FUNDS"

NOC_CHANGE_CODE = "C05"
_BLOCKING_STATUSES = frozenset({"DORMANT", "FROZEN"})
_SEC_FOR_CUSTOMER_TYPE = {"INDIVIDUAL": rec.SEC_PPD, "CORPORATE": rec.SEC_CCD}


def screen_originator(company_name: Optional[str], individual_name: Optional[str]) -> list:
    """The inbound wire's sanctions screen (`sanctions.screen`, party label "Originator") over the
    company and, when the entry names one, the individual."""
    names = [name for name in (company_name, individual_name) if name]
    return [sanctions.screen(party_name=name, party_label="Originator") for name in names]


def entry_issue(entry: dict, sec_code: str, *, odfi_id: str = ach_config.DEFAULT_CONFIG.odfi_id
                ) -> Optional[tuple[str, str]]:
    """Rows 1 to 3: `(cause, reason)` when the entry is not Leafy's to apply, else None. They need
    nothing but the entry, so the caller checks them before resolving an account (an account number
    from another bank's file must never resolve to one of ours)."""
    if entry["receivingDfiId"] != odfi_id:
        return (WRONG_RDFI, f"The entry names receiving bank {entry['receivingDfiId']}, not Leafy "
                            f"({odfi_id}).")
    if str(entry["traceNumber"]).startswith(odfi_id):
        return (ON_US_ENTRY, f"Trace number {entry['traceNumber']} starts with Leafy's own id: an "
                             "on-us entry is not routed through the operator.")
    code = str(entry["transactionCode"])
    if code not in rec.ORIGINATION_CODES or sec_code not in rec.SUPPORTED_SEC:
        return (UNSUPPORTED_ENTRY, f"Transaction code {code} with SEC code {sec_code} is not a "
                                   "PPD or CCD credit or debit Leafy applies (prenotes and other "
                                   "codes are not supported).")
    return None


def decide(*, entry: dict, sec_code: str, receiver: Optional[dict], screening: list,
           settlement_date: date, same_day: bool, pending_credits: list, now: datetime,
           odfi_id: str = ach_config.DEFAULT_CONFIG.odfi_id) -> dict:
    """Run the table for one parsed `entry` (`receivingDfiId`, `traceNumber`, `transactionCode`,
    `amountCents`). `receiver` is `ach_inbound_accounts.resolve_receiver`'s answer (None when no
    account matched, or when rows 1 to 3 already hold the entry). `screening` is
    `screen_originator`'s result. `pending_credits` are the unsettled incoming credits to the same
    account, each `{paymentId, amountCents, window, settlementDate}`, for the funds evidence."""
    issue = entry_issue(entry, sec_code, odfi_id=odfi_id)
    if issue:
        return _result(HOLD, issue[0], issue[1])

    account = (receiver or {}).get("account")
    if account is None:
        return _result(
            HOLD, NO_ACCOUNT,
            f"No customer account carries account number {entry['dfiAccountNumber']}.",
            code="R03", settlement_date=settlement_date, same_day=same_day,
            evidence={"accountNumber": entry["dfiAccountNumber"]},
            checks=[_check("ach_account_resolved", checks.FAIL,
                           f"No customer account carries account number {entry['dfiAccountNumber']}; "
                           "the entry is Unable to Apply.")])

    if account.get("status") == "CLOSED":
        reason = f"Account {account['accountId']} is closed."
        return _result(RETURN_PROPOSED, ACCOUNT_CLOSED, reason, code="R02",
                       settlement_date=settlement_date, same_day=same_day,
                       evidence={"accountStatus": "CLOSED"},
                       checks=[_check("ach_account_resolved", checks.FAIL, reason)])

    direction = entry_direction(entry["transactionCode"])
    amount = int(entry["amountCents"])
    customer = receiver.get("customer") or {}
    ran = [_check("ach_account_resolved", checks.PASS,
                  f"Account number {entry['dfiAccountNumber']} resolved to {account['accountId']} "
                  f"({receiver['accountType']}, {account.get('status')}).")]

    def stop(cause, reason, evidence, failing):
        return _result(HOLD, cause, reason, code="R16", settlement_date=settlement_date,
                       same_day=same_day, evidence=evidence, checks=[*ran, failing])

    side = "CREDIT" if direction == ach_validation.CREDIT else "DEBIT"
    blocking = entitlement_policy.blocking_restrictions(
        account.get("restrictions"), now=now, side=side)
    if account.get("status") in _BLOCKING_STATUSES or blocking:
        reason = (f"Account {account['accountId']} is {account.get('status')}"
                  + (f" with {len(blocking)} blocking restriction(s) on {side}s." if blocking else "."))
        return stop(ACCOUNT_RESTRICTED, reason,
                    {"accountStatus": account.get("status"), "side": side,
                     "restrictions": [_restriction(r) for r in blocking]},
                    _check("ach_account_restrictions", checks.FAIL, reason))
    ran.append(_check("ach_account_restrictions", checks.PASS,
                      f"No restriction blocks a {side.lower()} on {account['accountId']}."))

    hit = next((s for s in screening if s.refuses), None)
    if hit is not None:
        return stop(FRAUD_REVIEW, hit.detail,
                    {"screening": {"status": hit.status, "matched": hit.matched}},
                    _check("ach_originator_screened", checks.FAIL, hit.detail))
    ran.append(_check("ach_originator_screened", checks.PASS,
                      "Originator passed the simulated sanctions screen."))

    noc = _noc_pending(entry, receiver["accountType"], direction)
    ran.append(
        _check("ach_txn_code_matches_account", checks.WARN,
               f"Transaction code {entry['transactionCode']} does not match a "
               f"{receiver['accountType']} account; the entry is applied and a NOC C05 asks the "
               f"originator to use {noc['correctedTransactionCode']}.")
        if noc else _check("ach_txn_code_matches_account", checks.PASS,
                           f"Transaction code {entry['transactionCode']} matches a "
                           f"{receiver['accountType']} account."))
    ran.append(_sec_check(sec_code, customer))

    if direction == ach_validation.DEBIT:
        available = _cents((account.get("balance") or {}).get("available"))
        if available < amount:
            return _insufficient_funds(entry, account, available, amount, pending_credits,
                                       settlement_date, same_day, ran)
        ran.append(_check("ach_funds_available", checks.PASS,
                          f"Available {_usd(available)} covers the {_usd(amount)} debit."))
    else:
        ran.append(_check("ach_funds_available", checks.SKIP, "A credit needs no funds check."))

    return {**_result(APPLY_WITH_NOC if noc else QUEUE, None, None, checks=ran),
            "nocPending": noc}


def _insufficient_funds(entry, account, available, amount, pending_credits, settlement_date,
                        same_day, ran) -> dict:
    deadline = ach_windows.return_deadline(settlement_date, "R01", same_day)
    shortfall = amount - available
    pending = [
        {"paymentId": c["paymentId"], "amountCents": c["amountCents"], "window": c.get("window"),
         "settlementDate": c["settlementDate"],
         "arrivesBeforeDeadline": date.fromisoformat(c["settlementDate"]) <= deadline}
        for c in sorted(pending_credits, key=lambda c: c["settlementDate"])]
    reason = (f"Debit of {_usd(amount)} exceeds the available balance of {_usd(available)} "
              f"(short {_usd(shortfall)}); proposed return R01 by {deadline.isoformat()}.")
    return _result(
        HOLD, INSUFFICIENT_FUNDS, reason, code="R01", settlement_date=settlement_date,
        same_day=same_day,
        evidence={"availableCents": available, "amountCents": amount, "shortfallCents": shortfall,
                  "pendingCredits": pending, "returnDeadline": deadline.isoformat()},
        checks=[*ran, _check("ach_funds_available", checks.FAIL, reason)])


def _result(outcome: str, cause: Optional[str], reason: Optional[str], *, code: Optional[str] = None,
            settlement_date: Optional[date] = None, same_day: bool = False,
            evidence: Optional[dict] = None, checks: Optional[list] = None) -> dict:
    deadline = (ach_windows.return_deadline(settlement_date, code, same_day).isoformat()
                if code and settlement_date else None)
    return {"outcome": outcome, "cause": cause, "proposedReturnCode": code,
            "returnDeadline": deadline, "reason": reason, "evidence": evidence or {},
            "nocPending": None, "checks": checks or []}


def _noc_pending(entry: dict, account_type: str, direction: str) -> Optional[dict]:
    """Row 8: a checking code on a savings account, or the reverse, with the code the account's
    type calls for. None when they agree."""
    code = str(entry["transactionCode"])
    is_checking = code in rec.CHECKING_CODES
    if is_checking == (account_type == ach_validation.CHECKING):
        return None
    return {"changeCode": NOC_CHANGE_CODE, "originalTransactionCode": code,
            "correctedTransactionCode": ach_validation.transaction_code(account_type, direction)}


def _sec_check(sec_code: str, customer: dict) -> dict:
    expected = _SEC_FOR_CUSTOMER_TYPE.get(customer.get("type"))
    if expected is None or expected == sec_code:
        return _check("ach_sec_matches_customer_type", checks.PASS,
                      f"SEC code {sec_code} fits the receiver ({customer.get('type') or 'unknown type'}).")
    return _check("ach_sec_matches_customer_type", checks.WARN,
                  f"SEC code {sec_code} is unusual for a {customer.get('type')} receiver "
                  f"({expected} expected). Applied with a flag, not held.")


def _restriction(restriction: dict) -> dict:
    return {key: restriction.get(key) for key in ("type", "reason", "expiresAt")}


def _check(name: str, result: str, detail: str) -> dict:
    return {"name": name, "result": result, "detail": detail}


def _cents(major) -> int:
    return int(round(float(major or 0) * 100))


def _usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"
