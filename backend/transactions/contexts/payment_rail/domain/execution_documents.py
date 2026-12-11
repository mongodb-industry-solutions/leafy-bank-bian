"""`paymentExecutions` and `canonicalJsonStorage` — the two documents stage 5 produces. Pure.

## Both collections are ours to author

`bian.py grep paymentExecution` returns **0 matches** across the 22 collections in
`Consolidated_..._v34_Aug17.json`, yet `payments.refs.paymentExecutionIds` names
`paymentExecutions` as an FK target with an explicit description. Same situation as stage 4's
two (doc 18 B1): the relationship was authored and the collection never was. Doina ratifies
both shapes — Q35, Q38.

`canonicalJsonStorage` is the BIAN model's name for this collection (Doina's Sep 17 draft uses
it throughout; her Aug 24 Tab 1 table first wrote *"`canonicalJsonStorage/paymentMessages
(renamed)`"*, L780). ⚠️ It is **shared** with fsi-payments-processing, which writes flat
`MT103_to_JSON` conversion-run records (no `paymentMessageId`). Our reads filter on fields only
our documents carry, and our unique indexes are partial for the same reason.

## The split, and why the two are separate documents

Her L887-892 draws the line: *"`payments` = canonical business payment; [the message
collection] = canonicalized message/protocol representation"*, used for *"inbound or outbound
message conversion, mapping versions, raw-message references, and transformation audit"*.
`paymentExecutions` (her L854) is a different thing: *"one document for each execution attempt
or execution path"*.

The distinction earns its keep on the **inbound** side. Her L899-906 sequence is
`external message -> [canonicalJsonStorage] -> payments -> ... -> paymentExecutions`, so an
inbound message exists *before* any payment and has no execution attempt at all. Collapsing
the payload onto the execution document would leave it nowhere to live. `direction` is
therefore named now and only `OUTBOUND` is reachable in Phase 1 (doc 19 §6).

## Append-only, and exactly what that means

Doina: *"Repairs, recalls, returns, and retries should create additional execution artifacts
rather than overwrite the original."* That is about **attempts**: a retry inserts
`attempt: n+1` and never touches attempt 1. A rail acknowledgement is not a new attempt — it
is *this* attempt's outcome — so `acknowledge()` below produces the one `$set` that is
permitted, over three named fields. Nothing else ever updates either collection, and
`test_nothing_replaces_or_deletes_a_payment_execution` walks the AST for it rather than
trusting this paragraph.

## Both ids are minted before either document is built

`derive_ref` is deterministic from the ObjectId, so the caller mints both oids up front and
each document carries the other's ref **at insert**. Her L892 asks for `paymentExecutionId` on
the message; doing it this way means no forward-reference `$set` and no update path on
`canonicalJsonStorage` at all.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from bson import ObjectId

from contexts.financial_gateway.domain import pacs004
from contexts.payment_rail.domain import pacs008, pacs009
from shared.refs import derive_ref

PAYMENT_EXECUTIONS = "paymentExecutions"
PAYMENT_MESSAGES = "canonicalJsonStorage"

SOURCE_SYSTEM = "leafy-bank-payments-service"

OUTBOUND = "OUTBOUND"
INBOUND = "INBOUND"

# `paymentExecutions.messageType` / `direction`. A pacs.008 attempt is SENT by us; a pacs.002
# status report is RECEIVED (about our pacs.008) or SENT (about an inbound payment we reject).
# A record without `messageType` is a pre-R3 pacs.008 attempt, so readers that want attempts
# filter on `{"messageType": {"$ne": PACS002}}`, never on `== PACS008`.
PACS008 = "pacs.008"
PACS009 = "pacs.009"
PACS002 = "pacs.002"
PACS004 = "pacs.004"
SENT = "SENT"
RECEIVED = "RECEIVED"

# `paymentExecutions.leg`: which of a payment's messages this record is. PRIMARY is the
# payment's own pacs.008; the cover message (step 3) is a further leg. Records written before
# `leg` existed carry none and read as PRIMARY.
PRIMARY_LEG = "PRIMARY"
COVER_LEG = "COVER"

# `paymentExecutions.status` — the *internal* normalised status. Her L255-258 asks for both
# this and the rail's own status, which is why `railStatus{}` is a separate block.
SUBMITTED = "SUBMITTED"
ACKNOWLEDGED = "ACKNOWLEDGED"
FAILED = "FAILED"
REJECTED = "REJECTED"   # a pacs.002 RJCT record: the report itself, not an attempt's outcome

# ACH queue states (decision 3 in plan-ach-lifecycle): an entry execution is created QUEUED at
# stage 1 and advances in place as it is batched, transmitted and acknowledged.
# `approvalState` is an audit snapshot: PENDING at creation, APPROVED when the entry is batched
# (only an APPROVED payment is batched) (the PDF puts "authorization/approval state" on the per-payment record).
APPROVAL_PENDING = "PENDING"
APPROVAL_APPROVED = "APPROVED"
QUEUED = "QUEUED"
BATCHED = "BATCHED"
TRANSMITTED = "TRANSMITTED"

ACH_ENTRY = "nacha.entry"
# A return or notification of change the operator delivers for an entry we originated. Each is a
# further document: the entry execution it names is never overwritten (ACH-DR-3).
ACH_RETURN = "nacha.return"
ACH_NOC = "nacha.noc"
ACH_MESSAGE_TYPES = (ACH_ENTRY, ACH_RETURN, ACH_NOC)
RECEIVED_STATUS = "RECEIVED"
ACH_MESSAGE_STANDARD = "NACHA"
ACH_MESSAGE_FORMAT = "NACHA-94"

_ACH_TRANSITIONS = {
    QUEUED: {BATCHED, FAILED},
    BATCHED: {TRANSMITTED, FAILED},
    TRANSMITTED: {ACKNOWLEDGED, REJECTED, FAILED},
    ACKNOWLEDGED: {REJECTED},                 # the operator's entry reject notice follows the file ack
}

# The queue of an entry Leafy RECEIVES as RDFI (phase 6): RECEIVED when parsed, QUEUED when it
# passed validation and waits for the window's settlement, HELD while an exception is open, SETTLED
# once it posted. A held entry returns to QUEUED when an operator retries it. Returns and NOCs Leafy
# sends are further documents, as outbound.
HELD = "HELD"
SETTLED = "SETTLED"
_ACH_INBOUND_TRANSITIONS = {
    RECEIVED_STATUS: {QUEUED, HELD},
    QUEUED: {HELD, SETTLED},
    HELD: {QUEUED},
}


def status_report_execution(
    *,
    payment: dict,
    direction: str,
    message: dict,
    reason_code: str,
    reason_text: Optional[str],
    message_id: Optional[str],
    attempt: int,
    original_execution: Optional[dict] = None,
    original_message_ref: Optional[str] = None,
    now: datetime,
    oid: Optional[ObjectId] = None,
) -> dict:
    """A pacs.002 RJCT as a `paymentExecutions` record (wire rejects plan R3, decision D2).

    It is a message record, not an attempt: `attempt` is the pacs.008 attempt it answers (0
    for an inbound payment, which has none), so it never advances the attempt counter. The
    link back is `originalPaymentExecutionId` (null inbound) and `originalMessageRef`.
    `direction` is RECEIVED for a report about our own pacs.008 and SENT for the report we
    send about an inbound payment. Insert-only, like every execution document.
    """
    oid = oid or ObjectId()
    return {
        "_id": oid,
        "paymentExecutionId": derive_ref("PE", oid),
        "paymentId": payment.get("paymentId"),
        "attempt": attempt,
        "leg": PRIMARY_LEG,
        "uetr": payment.get("uetr"),
        "rail": payment.get("rail"),
        "amount": payment.get("amount"),
        "currency": payment.get("currency"),
        "messageType": PACS002,
        "direction": direction,
        "messageStandard": MESSAGE_STANDARDS[PACS002],
        "messageFormat": MESSAGE_FORMATS[PACS002],
        "message": message,
        "originalPaymentExecutionId": (original_execution or {}).get("paymentExecutionId"),
        "originalMessageRef": original_message_ref,
        "status": REJECTED,
        "railStatus": {"code": "RJCT", "reason": reason_text or reason_code, "messageRef": message_id},
        "reasonCode": reason_code,
        "submittedAt": now,
        "acknowledgedAt": now,
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


def return_execution(
    *,
    payment: dict,
    direction: str,
    message: dict,
    reason_code: str,
    reason_text: Optional[str],
    message_id: Optional[str],
    original_execution: Optional[dict] = None,
    original_message_ref: Optional[str] = None,
    now: datetime,
    oid: Optional[ObjectId] = None,
) -> dict:
    """A pacs.004 as a `paymentExecutions` record on the RETURN payment (wire returns plan RT1).

    A message record, not an attempt: `attempt` is 0, so it never advances an attempt counter.
    `direction` is RECEIVED for a return of our outgoing wire (the beneficiary bank sent it) and
    SENT for the return we send of an incoming one. `originalPaymentExecutionId` and
    `originalMessageRef` link back to the original's pacs.008. Insert-only.
    """
    oid = oid or ObjectId()
    return {
        "_id": oid,
        "paymentExecutionId": derive_ref("PE", oid),
        "paymentId": payment.get("paymentId"),
        "attempt": 0,
        "leg": PRIMARY_LEG,
        "uetr": payment.get("uetr"),
        "rail": payment.get("rail"),
        "amount": payment.get("amount"),
        "currency": payment.get("currency"),
        "messageType": PACS004,
        "direction": direction,
        "messageStandard": MESSAGE_STANDARDS[PACS004],
        "messageFormat": MESSAGE_FORMATS[PACS004],
        "message": message,
        "originalPaymentExecutionId": (original_execution or {}).get("paymentExecutionId"),
        "originalMessageRef": original_message_ref,
        "status": ACKNOWLEDGED,
        "railStatus": {"code": "RTRN", "reason": reason_text or reason_code, "messageRef": message_id},
        "reasonCode": reason_code,
        "submittedAt": now,
        "acknowledgedAt": now,
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


def payment_execution(
    *,
    payment: dict,
    strategy: Any,
    message: dict,
    payment_message_id: Optional[str],
    attempt: int = 1,
    now: datetime,
    oid: Optional[ObjectId] = None,
    leg: str = PRIMARY_LEG,
    message_type: str = PACS008,
) -> dict:
    """One execution **attempt** against a rail, with the message that was sent.

    Her L854-862: one document per attempt, and *"this is where the canonical payment is
    transformed into a rail-specific message"* — so the message travels on the artifact that
    records the attempt, not on the payment.

    `leg` is PRIMARY for the payment's own message; a cover message is a further leg of the
    same attempt. `uetr` is copied up from the payment so a record can be found by it without
    opening the ISO message.

    `status` starts at `SUBMITTED` because that is true at insert: the message has been
    handed to the rail and no answer has arrived. `acknowledge()` moves it.
    """
    oid = oid or ObjectId()
    refs = payment.get("refs") or {}
    return {
        "_id": oid,
        "paymentExecutionId": derive_ref("PE", oid),
        "paymentId": payment.get("paymentId"),
        "attempt": attempt,
        "leg": leg,
        "uetr": payment.get("uetr"),
        # --- what was executed, and how -------------------------------------
        "rail": payment.get("rail"),
        "clearingNetwork": getattr(strategy, "network", None),
        "executionStrategy": getattr(strategy, "strategy", None),
        "valueDate": getattr(strategy, "value_date", None),
        "amount": payment.get("amount"),
        "currency": payment.get("currency"),
        # --- the message, as sent -------------------------------------------
        "messageType": message_type,
        "direction": SENT,
        "messageStandard": MESSAGE_STANDARDS[message_type],
        "messageFormat": MESSAGE_FORMATS[message_type],
        "message": message,
        # --- the decisions this attempt rests on -----------------------------
        "paymentMessageId": payment_message_id,
        "routingSnapshotId": refs.get("routingSnapshotId"),
        "paymentOrderId": refs.get("paymentOrderId"),
        # --- status: ours, and the rail's (her L255-258) ---------------------
        "status": SUBMITTED,
        "railStatus": {"code": None, "reason": None, "messageRef": None},
        "submittedAt": now,
        "acknowledgedAt": None,
        # --- provenance -------------------------------------------------------
        # SIMULATED and the document says so: *"the demo will not connect to a real payment
        # network"*. Same discipline as the routing snapshot's correspondent block.
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


def acknowledge(ack: Any, *, now: datetime) -> dict:
    """The one permitted `$set` on an execution attempt: the rail's answer to it.

    Three fields, named here so the AST guard can assert nothing else is ever updated. A
    repair or retry does **not** come through here — it inserts a new attempt.
    """
    return {
        "status": ACKNOWLEDGED if ack.accepted else FAILED,
        "railStatus": {
            "code": ack.status_code,
            "reason": ack.reason,
            "messageRef": ack.message_ref,
        },
        "acknowledgedAt": now,
    }


def ach_entry_execution(
    *,
    payment: dict,
    now: datetime,
    oid: Optional[ObjectId] = None,
) -> dict:
    """The execution record of one ACH entry, created QUEUED (stage 1) before any file exists.

    Not a message: `messageType` is `nacha.entry`, so readers that filter on
    `{"messageType": {"$ne": PACS002}}` still see it as an attempt. `traceNumber`, `achFileId`
    and `batchNumber` are null until the entry is batched. Returns and NOCs are further
    documents (never an overwrite of this one).
    """
    oid = oid or ObjectId()
    ach = payment.get("achDetails") or {}
    return {
        "_id": oid,
        "paymentExecutionId": derive_ref("PE", oid),
        "paymentId": payment.get("paymentId"),
        "attempt": 1,
        "leg": PRIMARY_LEG,
        "rail": payment.get("rail"),
        "amount": payment.get("amount"),
        "currency": payment.get("currency"),
        "messageType": ACH_ENTRY,
        "direction": OUTBOUND,
        "messageStandard": ACH_MESSAGE_STANDARD,
        "messageFormat": ACH_MESSAGE_FORMAT,
        "secCode": ach.get("secCode"),
        "transactionCode": ach.get("transactionCode"),
        "amountCents": _cents(payment.get("amount")),
        "effectiveEntryDate": ach.get("effectiveEntryDate"),
        "receiver": _receiver_summary(ach.get("receiver")),
        "authorizationRef": ach.get("authorizationRef"),
        "approvalState": APPROVAL_PENDING,
        "traceNumber": None,
        "achFileId": None,
        "batchNumber": None,
        "status": QUEUED,
        "railStatus": None,
        "submittedAt": None,
        "acknowledgedAt": None,
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


def ach_inbound_entry_execution(*, payment: dict, now: datetime, trace_number: Optional[str],
                                oid: Optional[ObjectId] = None) -> dict:
    """The execution record of one entry Leafy received as RDFI, created RECEIVED when the entry
    is parsed (decision 2, ACH-DR-3). Same `nacha.entry` shape as an outbound entry, `direction
    INBOUND`. `trace_number` is None only for an entry that carries Leafy's own ODFI id (ON_US_ENTRY):
    it would collide with the outbound entry on the global unique `traceNumber` index, so the
    trace stays on the payment's `achDetails` alone."""
    ach = payment.get("achDetails") or {}
    return {
        **ach_entry_execution(payment=payment, now=now, oid=oid),
        "direction": INBOUND,
        "approvalState": None,
        "traceNumber": trace_number,
        "achFileId": ach.get("achFileId"),
        "window": ach.get("window"),
        "settlementDate": ach.get("settlementDate"),
        "status": RECEIVED_STATUS,
    }


def inbound_key(original_trace_number: str, code: str) -> str:
    """The idempotency key of a return (R-code) or NOC (C-code): one per original trace number and
    code. A single string so one unique partial index guards both (`idx_payment_execution_inbound_key_unique`)."""
    return f"{original_trace_number}:{code}"


def ach_return_execution(*, payment: dict, entry: dict, ach_file_id: str, entry_record: dict,
                         addenda: dict, reason_text: str, return_date: str, now: datetime,
                         oid: Optional[ObjectId] = None) -> dict:
    """The record of a return the operator delivered: a new execution document linked to the
    original entry by `originalPaymentExecutionId` and `originalTraceNumber`. `returnTraceNumber`
    is the receiving bank's own trace number (not the entry's, so it cannot collide with the
    unique `traceNumber` index)."""
    oid = oid or ObjectId()
    code = addenda["returnReasonCode"]
    return {
        "_id": oid,
        "paymentExecutionId": derive_ref("PE", oid),
        "paymentId": payment.get("paymentId"),
        "rail": payment.get("rail"),
        "messageType": ACH_RETURN,
        "direction": INBOUND,
        "messageStandard": ACH_MESSAGE_STANDARD,
        "messageFormat": ACH_MESSAGE_FORMAT,
        "status": RECEIVED_STATUS,
        "originalPaymentExecutionId": entry.get("paymentExecutionId"),
        "originalTraceNumber": addenda["originalTraceNumber"],
        "returnTraceNumber": addenda.get("traceNumber"),
        "inboundKey": inbound_key(addenda["originalTraceNumber"], code),
        "returnReasonCode": code,
        "returnReasonText": reason_text,
        "secCode": entry.get("secCode"),
        "transactionCode": entry.get("transactionCode"),
        "amountCents": entry_record.get("amountCents"),
        "achFileId": ach_file_id,
        "returnDate": return_date,
        "initiator": "RDFI",
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


def rdfi_return_key(original_trace_number: str) -> str:
    """The idempotency key of a return Leafy sends as the RDFI: one per original trace number,
    whatever the R-code (an entry is returned once). It rides `inboundKey`, so the same unique
    partial index that guards received returns refuses a second one."""
    return f"RDFI-RET-{original_trace_number}"


def ach_rdfi_return_execution(*, payment: dict, entry_execution: Optional[dict], ach_file_id: str,
                              trace_number: str, code: str, reason_text: str, return_date: str,
                              file_ref: Optional[str], now: datetime,
                              oid: Optional[ObjectId] = None) -> dict:
    """The record of a return Leafy SENT for an entry it received as RDFI: a further document, the
    inbound entry execution it names is never touched. `traceNumber` is the return entry's own
    trace, Leafy-prefixed, so the global unique index and the trace sequence both see it."""
    oid = oid or ObjectId()
    ach = payment.get("achDetails") or {}
    return {
        "_id": oid,
        "paymentExecutionId": derive_ref("PE", oid),
        "paymentId": payment.get("paymentId"),
        "rail": payment.get("rail"),
        "messageType": ACH_RETURN,
        "direction": OUTBOUND,
        "messageStandard": ACH_MESSAGE_STANDARD,
        "messageFormat": ACH_MESSAGE_FORMAT,
        "status": ACKNOWLEDGED,
        "originalPaymentExecutionId": (entry_execution or {}).get("paymentExecutionId"),
        "originalTraceNumber": ach.get("traceNumber"),
        "traceNumber": trace_number,
        "inboundKey": rdfi_return_key(ach.get("traceNumber")),
        "returnReasonCode": code,
        "returnReasonText": reason_text,
        "secCode": ach.get("secCode"),
        "transactionCode": ach.get("transactionCode"),
        "amountCents": _cents(payment.get("amount")),
        "achFileId": ach_file_id,
        "returnDate": return_date,
        "initiator": "RDFI",
        "railStatus": {"code": "ACK", "fileRef": file_ref,
                       "message": "Return file acknowledged by the operator."},
        "submittedAt": now,
        "acknowledgedAt": now,
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


def rdfi_noc_key(original_trace_number: str) -> str:
    """The idempotency key of a NOC Leafy sends as the RDFI: one per original trace number (C05 is
    the only code sent). It rides `inboundKey`, so the same unique partial index that guards
    received NOCs refuses a second one."""
    return f"RDFI-NOC-{original_trace_number}"


def ach_rdfi_noc_execution(*, payment: dict, entry_execution: Optional[dict], ach_file_id: str,
                           trace_number: str, change_code: str, change_text: str, corrected: dict,
                           notice_by: Optional[str], update_by: Optional[str],
                           file_ref: Optional[str], now: datetime,
                           oid: Optional[ObjectId] = None) -> dict:
    """The record of a NOC Leafy SENT for an entry it received as RDFI: informational, zero dollars.
    `traceNumber` is the NOC entry's own trace, Leafy-prefixed, so the global unique index and the
    trace sequence both see it. The inbound entry execution it names is never touched."""
    oid = oid or ObjectId()
    ach = payment.get("achDetails") or {}
    return {
        "_id": oid,
        "paymentExecutionId": derive_ref("PE", oid),
        "paymentId": payment.get("paymentId"),
        "rail": payment.get("rail"),
        "messageType": ACH_NOC,
        "direction": OUTBOUND,
        "messageStandard": ACH_MESSAGE_STANDARD,
        "messageFormat": ACH_MESSAGE_FORMAT,
        "status": ACKNOWLEDGED,
        "originalPaymentExecutionId": (entry_execution or {}).get("paymentExecutionId"),
        "originalTraceNumber": ach.get("traceNumber"),
        "traceNumber": trace_number,
        "inboundKey": rdfi_noc_key(ach.get("traceNumber")),
        "changeCode": change_code,
        "changeText": change_text,
        "correctedData": corrected,
        "secCode": ach.get("secCode"),
        "amountCents": 0,
        "achFileId": ach_file_id,
        "noticeToOriginatorBy": notice_by,
        "originatorUpdateBy": update_by,
        "railStatus": {"code": "ACK", "fileRef": file_ref,
                       "message": "NOC file acknowledged by the operator."},
        "submittedAt": now,
        "acknowledgedAt": now,
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


def ach_noc_execution(*, payment: dict, entry: dict, ach_file_id: str, addenda: dict,
                      corrected: dict, change_text: str, notice_by: str, update_by: str,
                      now: datetime, oid: Optional[ObjectId] = None) -> dict:
    """The record of a notification of change: informational, no funds. The original entry and the
    payment are untouched; `correctedData` is what future entries to this receiver should use."""
    oid = oid or ObjectId()
    code = addenda["changeCode"]
    return {
        "_id": oid,
        "paymentExecutionId": derive_ref("PE", oid),
        "paymentId": payment.get("paymentId"),
        "rail": payment.get("rail"),
        "messageType": ACH_NOC,
        "direction": INBOUND,
        "messageStandard": ACH_MESSAGE_STANDARD,
        "messageFormat": ACH_MESSAGE_FORMAT,
        "status": RECEIVED_STATUS,
        "originalPaymentExecutionId": entry.get("paymentExecutionId"),
        "originalTraceNumber": addenda["originalTraceNumber"],
        "inboundKey": inbound_key(addenda["originalTraceNumber"], code),
        "changeCode": code,
        "changeText": change_text,
        "correctedData": corrected,
        "secCode": entry.get("secCode"),
        "achFileId": ach_file_id,
        "noticeToOriginatorBy": notice_by,
        "originatorUpdateBy": update_by,
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


def _cents(amount) -> Optional[int]:
    return None if amount is None else int(round(float(amount) * 100))


def _receiver_summary(receiver: Optional[dict]) -> Optional[dict]:
    if not receiver:
        return None
    return {"routingNumber": receiver.get("routingNumber"),
            "accountType": receiver.get("accountType"), "name": receiver.get("name")}


def advance_ach_entry(current_status: str, new_status: str, *, now: datetime,
                      trace_number: Optional[str] = None, ach_file_id: Optional[str] = None,
                      batch_number: Optional[int] = None,
                      rail_status: Optional[dict] = None,
                      approval_state: Optional[str] = None,
                      inbound: bool = False, details: Optional[dict] = None) -> dict:
    """The one `$set` that moves an ACH entry execution forward in place.

    `inbound` selects the queue of an entry Leafy received (RECEIVED, QUEUED, HELD, SETTLED); its
    `$set` is the status, a `<status>At` stamp and the caller's `details` (the decision, a pending NOC).

    Raises ValueError for a transition the queue does not allow. Only the fields that belong to
    the new state are set: batching sets the file, batch and trace; transmission stamps
    `submittedAt`; an acknowledgement or rejection stamps `acknowledgedAt` and `railStatus`.
    """
    table = _ACH_INBOUND_TRANSITIONS if inbound else _ACH_TRANSITIONS
    if new_status not in table.get(current_status, set()):
        raise ValueError(f"ACH entry cannot move from {current_status} to {new_status}")
    if inbound:
        return {"status": new_status, f"{new_status.lower()}At": now, **(details or {})}
    update: dict = {"status": new_status}
    if new_status == BATCHED:
        update.update({"traceNumber": trace_number, "achFileId": ach_file_id,
                       "batchNumber": batch_number})
        if approval_state is not None:
            update["approvalState"] = approval_state
    elif new_status == TRANSMITTED:
        update["submittedAt"] = now
    else:
        update["acknowledgedAt"] = now
        update["railStatus"] = rail_status
    return update


def payment_message(
    *,
    payment: dict,
    message: dict,
    payment_execution_id: Optional[str],
    settlement_mtd: Optional[str],
    now: datetime,
    direction: str = OUTBOUND,
    oid: Optional[ObjectId] = None,
    message_type: str = PACS008,
) -> dict:
    """The canonicalized message/protocol representation (her L887-892).

    ⚠️ **This document is not a second canonical payment.** Her L887 is explicit: *"Do not
    allow both `payments` and [this collection] to be authoritative canonical payment
    collections."* So it carries no `status`, no balance and no lifecycle — only the payload
    that was mapped, what it was mapped to, and the audit of the mapping.
    `test_the_payment_message_is_not_a_second_canonical_payment` holds the line.

    `payload` is the **normalised canonical payload the mapper consumed** — the projection of
    `payments` that the ISO document was built from. It is what makes the demo's BUSINESS
    VIEW / ISO VIEW pair renderable side by side from one document.
    """
    oid = oid or ObjectId()
    return {
        "_id": oid,
        "paymentMessageId": derive_ref("PM", oid),
        "paymentId": payment.get("paymentId"),
        # Her L892: *"shall include `paymentId` and, where applicable, `paymentExecutionId`
        # so it is traceable to the lifecycle."* Null on an inbound message, which has no
        # execution attempt.
        "paymentExecutionId": payment_execution_id,
        "direction": direction,
        # --- what it was mapped to -------------------------------------------
        "messageStandard": MESSAGE_STANDARDS[message_type],
        "messageFormat": MESSAGE_FORMATS[message_type],
        "mappingVersion": MAPPING_VERSIONS[message_type],
        **({"purpose": COVER_PURPOSE} if message_type == PACS009 else {}),
        # --- the payload the mapper consumed ---------------------------------
        "payload": canonical_payload(payment),
        # No raw wire message exists: the rail is simulated and nothing is serialised to
        # SWIFT/Fedwire syntax. Null rather than a fabricated reference (her *"raw-message
        # references"* is a real requirement the moment a real gateway exists).
        "rawMessageRef": None,
        # --- transformation audit (her L892) ---------------------------------
        "transformationAudit": transformation_audit(
            message, settlement_mtd=settlement_mtd, now=now, message_type=message_type
        ),
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


# The INBOUND confirmation message (DR-8.2). pacs.002 is the ISO 20022 payment-status
# message the rail returns; the values parallel pacs008.MESSAGE_* for the OUTBOUND request.
# No serialised body is built (the rail is simulated) — this identifies the message type.
STATUS_MESSAGE_STANDARD = "ISO20022"
STATUS_MESSAGE_FORMAT = "pacs.002.001.08"

# `messageStandard` / `messageFormat` per `messageType`, so an execution record names the message
# it carries instead of assuming pacs.008. A new message type (pacs.009 at step 3) adds a row.
MESSAGE_STANDARDS = {PACS008: pacs008.MESSAGE_STANDARD, PACS009: pacs009.MESSAGE_STANDARD,
                     PACS002: STATUS_MESSAGE_STANDARD, PACS004: pacs004.MESSAGE_STANDARD}
MESSAGE_FORMATS = {PACS008: pacs008.MESSAGE_FORMAT, PACS009: pacs009.MESSAGE_FORMAT,
                   PACS002: STATUS_MESSAGE_FORMAT, PACS004: pacs004.MESSAGE_FORMAT}
MAPPING_VERSIONS = {PACS008: pacs008.MAPPING_VERSION, PACS009: pacs009.MAPPING_VERSION}
# `canonicalJsonStorage.purpose` of the cover message, so a reader can pick it without parsing.
COVER_PURPOSE = "COVER_PAYMENT"


def status_message(
    *,
    payment: dict,
    execution: dict,
    ack: Any,
    now: datetime,
    oid: Optional[ObjectId] = None,
) -> dict:
    """The rail's confirmation/status response, stored as an INBOUND message (DR-8.2).

    The message collection carries both directions: the OUTBOUND pacs.008 request and, now,
    the INBOUND status response the rail returns for it. Same discipline as
    `payment_message()` — no `status`, `balance` or `lifecycle` (a message is never a second
    canonical payment — `test_the_payment_message_is_not_a_second_canonical_payment` holds),
    and no serialised wire body (the request likewise carries `rawMessageRef: None`). What
    distinguishes a status response is that no canonical mapping occurred: it carries the
    acknowledgement fields (`statusCode`, `reason`, `messageRef`, ...) instead of a `payload`
    / `transformationAudit`.

    `paymentExecutions.railStatus` stays the source for reconciliation FR-8.1 — this is the
    stored-response half, additive. `originalMessageRef` links back to the request message it
    answers. Written even on a refusal (RJCT): a rejection is a status response too.
    """
    oid = oid or ObjectId()
    return {
        "_id": oid,
        "paymentMessageId": derive_ref("PM", oid),
        "paymentId": payment.get("paymentId"),
        "paymentExecutionId": execution.get("paymentExecutionId"),
        "direction": INBOUND,
        "messageStandard": STATUS_MESSAGE_STANDARD,
        "messageFormat": STATUS_MESSAGE_FORMAT,
        # the rail's answer (RailAck) --------------------------------------------
        "statusCode": ack.status_code,
        "reason": ack.reason,
        "messageRef": ack.message_ref,
        "networkRef": ack.network_ref,
        "settlementDate": ack.settlement_date,
        "accepted": ack.accepted,
        "acknowledgedAt": now,
        # the OUTBOUND request this response answers ----------------------------
        "originalMessageRef": execution.get("paymentMessageId"),
        # no serialised wire body — see the module docstring ---------------------
        "rawMessageRef": None,
        # provenance -------------------------------------------------------------
        "simulated": True,
        "sourceSystem": SOURCE_SYSTEM,
        "createdAt": now,
    }


def canonical_payload(payment: dict) -> dict:
    """The normalised canonical payload — the BUSINESS VIEW half of her two tabs.

    Her L550-553 names three lines (payment id, `debtor -> creditor`, amount); the rest is
    what a reader needs to check the ISO view against. Copied by value from `payments`, and
    deliberately **flat**: this is the projection the mapper consumed, not a second envelope.
    """
    debtor = payment.get("debtor") or {}
    creditor = payment.get("creditor") or {}
    remittance = payment.get("remittance") or {}
    wire = payment.get("wireDetails") or {}
    return {
        "paymentId": payment.get("paymentId"),
        "endToEndId": payment.get("endToEndId"),
        "uetr": payment.get("uetr"),
        "type": payment.get("type"),
        "rail": payment.get("rail"),
        "clearingNetwork": wire.get("network"),
        "amount": payment.get("amount"),
        "currency": payment.get("currency"),
        "chargeBearer": payment.get("chargeBearer"),
        "requestedExecutionDate": payment.get("requestedExecutionDate"),
        "debtorName": debtor.get("name"),
        "debtorAccountNo": debtor.get("accountNo"),
        "debtorBic": debtor.get("bic"),
        "creditorName": creditor.get("name"),
        "creditorAccountNo": creditor.get("accountNo"),
        "creditorBic": creditor.get("bic"),
        "creditorBankName": creditor.get("bankName"),
        "creditorBankCountry": creditor.get("bankCountry"),
        "purposeCode": remittance.get("purposeCode"),
        "remittanceInfo": remittance.get("unstructured"),
    }


def transformation_audit(message: dict, *, settlement_mtd: Optional[str],
                         now: datetime, message_type: str = PACS008) -> list:
    """One entry per produced element group, plus the one value we derived.

    The derived entry matters: `SttlmMtd` is the single element in the message with no home in
    the canonical model (Q40), so the audit records that we derived it rather than read it.
    Everything else is a projection, and saying so is what makes the claim checkable.
    """
    entries = [
        {
            "element": path,
            "source": "PROJECTION",
            "detail": "Mapped by value from the canonical payment.",
            "at": now,
        }
        for path in (pacs009 if message_type == PACS009 else pacs008).elements(message)
    ]
    entries.append({
        "element": "GrpHdr/SttlmInf/SttlmMtd",
        "source": "DERIVED",
        "detail": (
            f"{settlement_mtd} derived from the stage-4 routing decision — no settlement "
            "method is modelled anywhere in the canonical spec (Q40)."
        ),
        "at": now,
    })
    if message_type == PACS009:
        entries.append({
            "element": "CdtTrfTxInf/UndrlygCstmrCdtTrf",
            "source": "PROJECTION",
            "detail": (
                "The customer transfer this cover funds, mapped by value; InstdAgt and "
                "IntrmyAgt1 are the route's COVER_INTERMEDIARY hops (routingSnapshots.route)."
            ),
            "at": now,
        })
        return entries
    instd = (((pacs008.body(message).get("GrpHdr") or {}).get("InstdAgt") or {})
             .get("FinInstnId") or {}).get("BICFI")
    cdtr = ((((pacs008.body(message).get("CdtTrfTxInf") or [{}])[0].get("CdtrAgt") or {})
             .get("FinInstnId") or {}).get("BICFI"))
    if instd and instd != cdtr:
        entries.append({
            "element": "GrpHdr/InstdAgt",
            "source": "ROUTING_SNAPSHOT",
            "detail": (
                f"{instd} is the route's SENDER_CORRESPONDENT hop (routingSnapshots.route), "
                "not the creditor agent — the payment leaves through our correspondent."
            ),
            "at": now,
        })
    return entries
