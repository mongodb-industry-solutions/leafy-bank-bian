"""Stored receiver details, corrected by a notification of change (NOC).

"Notifications of Change are routed to update the stored receiver details used by future entries;
the original entry is not changed" (Dec 3, stage 9). The demo had no stored receiver details, so a
small collection holds them: one profile per originator and receiver AS ORIGINALLY SUPPLIED, with
the corrected values. Stage 1 looks a new instruction up here and applies the correction before the
payment is built, stamping `achDetails.receiverCorrection` so the supplied details stay visible.

A later NOC for an entry that already used a corrected receiver updates the same profile (the
chain keeps its original key), so the profile always names the latest correct details.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from shared.refs import derive_ref

PROFILES = "achReceiverProfiles"
_ACCOUNT_TYPE_FOR_CODE_PREFIX = {"2": "CHECKING", "3": "SAVINGS"}


def key_for(customer_id: str, routing_number: str, account_number: str) -> str:
    return f"{customer_id}|{routing_number}|{account_number}"


def find_for_instruction(db, customer_id: str, receiver: dict) -> Optional[dict]:
    return db[PROFILES].find_one(
        {"key": key_for(customer_id, receiver.get("routingNumber"), receiver.get("accountNumber"))})


def corrected_receiver(profile: dict, receiver: dict) -> dict:
    """`receiver` with the profile's corrected values laid over it."""
    return {**receiver, **profile["corrected"]}


def record_change(db, *, payment: dict, receiver: dict, change_code: str, corrected: dict,
                  noc_id: str, original_trace_number: str, now: datetime) -> dict:
    """Create or update the profile for `receiver` (the entry's receiver details). `corrected` is
    the parsed corrected data (`accountNumber`, `routingNumber` and or `transactionCode`)."""
    customer_id = payment["customerId"]
    values = _as_receiver_values(corrected)
    existing = db[PROFILES].find_one({"customerId": customer_id, "$or": [
        {"key": key_for(customer_id, receiver.get("routingNumber"), receiver.get("accountNumber"))},
        {"corrected.routingNumber": receiver.get("routingNumber"),
         "corrected.accountNumber": receiver.get("accountNumber")},
    ]})
    if existing is not None:
        merged = {**existing["corrected"], **values}
        db[PROFILES].update_one(
            {"_id": existing["_id"]},
            {"$set": {"corrected": merged, "changeCode": change_code, "nocId": noc_id,
                      "originalTraceNumber": original_trace_number, "updatedAt": now},
             "$inc": {"version": 1}})
        return {**existing, "corrected": merged, "version": existing["version"] + 1}
    oid = ObjectId()
    base = {"routingNumber": receiver.get("routingNumber"),
            "accountNumber": receiver.get("accountNumber")}
    profile = {
        "_id": oid, "receiverProfileId": derive_ref("RCV", oid),
        "key": key_for(customer_id, base["routingNumber"], base["accountNumber"]),
        "customerId": customer_id, "original": {**base, "accountType": receiver.get("accountType")},
        "corrected": {**base, **values}, "changeCode": change_code, "nocId": noc_id,
        "originalTraceNumber": original_trace_number, "version": 1, "createdAt": now,
        "updatedAt": now,
    }
    try:
        db[PROFILES].insert_one(profile)
    except DuplicateKeyError:
        return record_change(db, payment=payment, receiver=receiver, change_code=change_code,
                             corrected=corrected, noc_id=noc_id,
                             original_trace_number=original_trace_number, now=now)
    return profile


def _as_receiver_values(corrected: dict) -> dict:
    """Receiver fields for the corrected data: a C05 transaction code becomes an account type."""
    values = {k: v for k, v in corrected.items() if k in ("routingNumber", "accountNumber")}
    code = corrected.get("transactionCode")
    if code:
        values["accountType"] = _ACCOUNT_TYPE_FOR_CODE_PREFIX.get(str(code)[:1], "CHECKING")
    return values

