"""One entry of a received NACHA file -> the canonical `payments` document. Pure: no I/O, no clock.

ACH phase 6, decision 2: one payment per entry, `direction INBOUND`, `rail ACH`.
`achDetails.direction` is CREDIT or DEBIT from the transaction code, and the receiver's customer
sits in the slot that follows the money, not the direction field: `creditor` for an incoming
credit, `debtor` for an incoming debit. The originator is external and fills the other slot. The receiver may be unresolved
(no such account): its slot then holds what the file claimed, with a null `accountId`, as the
inbound wire does.

The document is built at DRAFT (see `payment_document.build_inbound_ach`); the caller advances it to
RECEIVED. `payment_oid` and `now` are the caller's, so the result is a function of its arguments.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from bson import ObjectId

from contexts.payment_order_initiation.domain import payment_document
from contexts.payment_order_initiation.domain.bank_identity import (
    OUR_BANK_COUNTRY, OUR_BANK_NAME, OUR_BIC)
from contexts.payment_orchestration.domain import ach_windows
from contexts.payment_rail.domain import ach_validation
from contexts.payment_rail.domain import nacha_records as rec
from contexts.payment_rail.domain.nacha_format import parse_yymmdd
from process.payment_context import PaymentContext
from shared.refs import derive_ref

CREDIT, DEBIT = ach_validation.CREDIT, ach_validation.DEBIT


def idempotency_key(trace_number: str) -> str:
    return f"ACH-IN-{trace_number}"


def entry_direction(transaction_code: str) -> str:
    if rec.is_credit(transaction_code):
        return CREDIT
    if rec.is_debit(transaction_code):
        return DEBIT
    raise ValueError(f"unknown transaction code {transaction_code!r}")


def build_inbound_payment(entry: dict, batch: dict, file: dict, delivery: dict, *,
                          payment_oid: ObjectId, now: datetime,
                          receiver: Optional[dict] = None) -> dict:
    """The payment for a parsed `entry` of a parsed `batch` in the stored `file` (an `achFiles`
    document), delivered as `delivery` (`window`, `settlementDate`). `receiver` is
    `ach_inbound_accounts.resolve_receiver`'s answer, or None when no account matched."""
    header = batch["header"]
    direction = entry_direction(entry["transactionCode"])
    amount = entry["amountCents"] / 100
    effective_date = parse_yymmdd(header["effectiveEntryDate"])
    trace = entry["traceNumber"]

    ctx = PaymentContext(
        customer_ref="", debtor_account_ref="",
        instructed_amount=amount, instructed_currency="USD",
        payment_type="CREDIT_TRANSFER" if direction == CREDIT else "DIRECT_DEBIT",
        payment_rail="ACH", direction="INBOUND",
        remittance_unstructured=header.get("companyEntryDescription") or None,
        requested_execution_date=effective_date, channel="BATCH",
        idempotency_key=idempotency_key(trace))
    ctx.now = now
    ctx.payment_oid = payment_oid
    ctx.payment_id = derive_ref("PAY", payment_oid)
    ctx.end_to_end_id = derive_ref("E2E", payment_oid, last_n=12)

    receiver_slot = _receiver_snapshot(entry, receiver)
    originator_slot = _originator_snapshot(header)
    debtor, creditor = ((originator_slot, receiver_slot) if direction == CREDIT
                        else (receiver_slot, originator_slot))
    return payment_document.build_inbound_ach(
        ctx, debtor=debtor, creditor=creditor,
        ach_details=_ach_details(entry, header, file, delivery, direction, receiver,
                                 effective_date),
        customer_id=((receiver or {}).get("customer") or {}).get("customerId"))


def same_day(window_id: str) -> bool:
    for window in ach_windows.DEFAULT_CONFIG.windows:
        if window.id == window_id:
            return window.same_day
    raise ValueError(f"unknown ACH window {window_id!r}")


def _ach_details(entry, header, file, delivery, direction, receiver, effective_date) -> dict:
    return {
        "secCode": header["standardEntryClass"],
        "direction": direction,
        "transactionCode": entry["transactionCode"],
        "companyId": header["companyIdentification"],
        "companyName": header["companyName"],
        "entryDescription": header.get("companyEntryDescription"),
        "sameDay": same_day(delivery["window"]),
        "effectiveEntryDate": effective_date.isoformat(),
        "receiver": {
            "routingNumber": f"{entry['receivingDfiId']}{entry['checkDigit']}",
            "accountNumber": entry["dfiAccountNumber"],
            "accountType": (receiver or {}).get("accountType"),
        },
        "addenda": None,
        "traceNumber": entry["traceNumber"],
        "authorizationRef": None,
        "originator": {
            "companyName": header["companyName"],
            "companyId": header["companyIdentification"],
            "odfiId": header["odfiIdentification"],
            "individualName": entry.get("individualName"),
        },
        "window": delivery["window"],
        "settlementDate": delivery["settlementDate"],
        "achFileId": file["achFileId"],
    }


def _receiver_snapshot(entry: dict, receiver: Optional[dict]) -> dict:
    if receiver is not None:
        return payment_document.party_snapshot(receiver["customer"] or {}, receiver["account"])
    return {
        "accountId": None,  # claimed by the file, not confirmed
        "accountNo": entry["dfiAccountNumber"], "iban": None,
        "name": entry.get("individualName") or None,
        "bic": OUR_BIC, "bankName": OUR_BANK_NAME, "bankCountry": OUR_BANK_COUNTRY,
        "address": None, "accountType": None,
        "clearingSystemMemberId": None, "clearingSystemCode": None,
    }


def _originator_snapshot(header: dict) -> dict:
    """The originator is not our customer: no account, no BIC. Its bank is the ODFI of the batch,
    whose 9-digit routing number is the id plus its check digit."""
    odfi_id = header["odfiIdentification"]
    return {
        "accountId": None, "accountNo": None, "iban": None, "name": header["companyName"],
        "bic": None, "bankName": None, "bankCountry": "US", "address": None, "accountType": None,
        "clearingSystemMemberId": f"{odfi_id}{ach_validation.routing_check_digit(odfi_id)}",
        "clearingSystemCode": "USABA",
    }
