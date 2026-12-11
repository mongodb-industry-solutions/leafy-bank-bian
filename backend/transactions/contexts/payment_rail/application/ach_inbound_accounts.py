"""Which customer account an inbound ACH entry is addressed to.

The entry names an account number (the RDFI id check is the routing check: `accounts` has no routing
number). Only CURRENT and SAVINGS accounts qualify. `accounts` also holds the bank's own accounts
(the NOSTRO clearing and wire accounts, GL accounts); an entry must never resolve to one of those,
so the type filter is part of the query (defects 2026-06-29: every query on `accounts` filters by
type).
"""

from __future__ import annotations

from typing import Optional

from contexts.payment_rail.domain import ach_validation

_ACCOUNT_TYPE_FOR = {"CURRENT": ach_validation.CHECKING, "SAVINGS": ach_validation.SAVINGS}


def resolve_receiver(db, entry: dict) -> Optional[dict]:
    """`{account, customer, accountType}` for the parsed `entry`, or None when no customer account
    carries its account number. `accountType` is CHECKING or SAVINGS; `customer` may be None for
    an account with no customer on record. Status is not filtered: a closed account still
    resolves, and the decision (stage 3) returns it."""
    account = db["accounts"].find_one({
        "accountNumber": entry["dfiAccountNumber"], "type": {"$in": list(_ACCOUNT_TYPE_FOR)}})
    if account is None:
        return None
    customer_id = (account.get("customerSnapshot") or {}).get("customerId")
    customer = db["customers"].find_one({"customerId": customer_id}) if customer_id else None
    return {"account": account, "customer": customer,
            "accountType": _ACCOUNT_TYPE_FOR[account["type"]]}
