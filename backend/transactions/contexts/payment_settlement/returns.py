"""Wire returns: a settled wire sent back (Wire Processing Extensions PDF, plan-wire-returns.md).

A return is a SEPARATE payment (its own `payments` document, ids, position and ledger events),
linked both ways to the original, which ends RETURNED. The original's own position, execution and
ledger records are never written to. Returns of OUTGOING wires are built here; the money path is the
existing inbound one (`apply._credit`, `apply._settle_on_arrival`), so the ledger needs no new rule:
`Dr 1131 / Cr customer` then `Dr 1111 / Cr 1131`.

Order matters and is the recovery story: (1) one transaction inserts the return document and moves
the original to RETURNED, so "once" is decided before any money moves (the unique idempotency key
`RETURN-<originalPaymentId>` is the database-level guard); (2) the pacs.004 is recorded; (3) the
return walks the inbound path and the customer is credited. A failure after (1) leaves a return
that is not yet SETTLED; `resume_unfinished` finishes it.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from contexts.financial_gateway.application import apply, suspense
from contexts.financial_gateway.domain import clearing_systems, pacs004
from contexts.financial_gateway.domain.inbound_documents import return_message_doc
from contexts.payment_order_initiation.domain import (
    checks, lifecycle, payment_document, return_reasons,
)
from contexts.payment_rail.application import gpi_tracking
from contexts.payment_rail.domain import execution_documents, gpi
from process.payment_context import PaymentContext
from shared import payment_method as payment_method_codes
from shared.refs import derive_ref

logger = logging.getLogger(__name__)

STAGE = "9 returns"
ACTOR = "payment-return-service"

_RETURNABLE_STATES = (lifecycle.SETTLED, lifecycle.RECONCILED)
_WALK = (
    (lifecycle.RECEIVED, "Return received from the beneficiary bank (pacs.004)"),
    (lifecycle.VALIDATED, "Return linked to its original payment"),
    (lifecycle.ENRICHED, "Return leg enriched from the original (no FX, no charges)"),
    (lifecycle.FINAL_VALIDATED, "Return validated against the original"),
    (lifecycle.ACCEPTED, "Return accepted; funds will be applied to the original debtor"),
)


class ReturnRefused(ValueError):
    """The payment cannot be returned (not settled, rejected, already returned, ...)."""


def idempotency_key(original_payment_id: str) -> str:
    return f"RETURN-{original_payment_id}"


# --- guards ------------------------------------------------------------------

def check_returnable_outgoing(original: dict) -> None:
    """Refuse unless `original` is an outgoing wire that is settled, not rejected, not returned."""
    pid = original.get("paymentId")
    state = (original.get("lifecycle") or {}).get("currentState")
    if original.get("returnOf"):
        raise ReturnRefused(f"{pid} is itself a return; a return cannot be returned.")
    if original.get("rail") != "WIRE" or original.get("direction") == "INBOUND":
        raise ReturnRefused(f"{pid} is not an outgoing wire; only outgoing wires are returned here.")
    if original.get("rejection") or state == lifecycle.REJECTED:
        raise ReturnRefused(f"{pid} was rejected; a rejected payment cannot be returned.")
    if original.get("return") or state == lifecycle.RETURNED:
        raise ReturnRefused(f"{pid} has already been returned; a wire is returned once.")
    if payment_method_codes.of(original) == payment_method_codes.COVER:
        raise ReturnRefused(f"{pid} is a COVER wire; cover wires cannot be returned.")
    settled = (original.get("lifecycle") or {}).get("settlementStatus") == "SETTLED"
    if state not in _RETURNABLE_STATES or not settled:
        raise ReturnRefused(f"{pid} is {state}, not settled; a return is allowed only after settlement.")


def check_returnable_incoming(original: dict) -> None:
    """Refuse unless `original` is an incoming payment whose funds sit in suspense."""
    pid = original.get("paymentId")
    state = (original.get("lifecycle") or {}).get("currentState")
    if original.get("returnOf"):
        raise ReturnRefused(f"{pid} is itself a return; a return cannot be returned.")
    if original.get("return") or state == lifecycle.RETURNED:
        raise ReturnRefused(f"{pid} has already been returned; a wire is returned once.")
    if original.get("rejection") or state == lifecycle.REJECTED:
        raise ReturnRefused(f"{pid} was rejected; a rejected payment cannot be returned.")
    if original.get("direction") != "INBOUND" or original.get("rail") != "WIRE":
        raise ReturnRefused(f"{pid} is not an incoming wire.")
    if state != lifecycle.RECEIVED or not suspense.is_held(original):
        raise ReturnRefused(
            f"{pid} is {state} with no funds held in suspense; only unapplied funds can be returned.")


# --- outgoing ----------------------------------------------------------------

def return_outgoing(collections: Any, original: dict, *, reason_code: str,
                    additional_text: Optional[str] = None) -> dict:
    """Return a settled outgoing wire in full. Returns the RETURN payment (SETTLED).

    Simulates the beneficiary bank's pacs.004 arriving: the customer is credited when the funds do.
    """
    c = collections
    reason = return_reasons.resolve(reason_code, return_reasons.OUTGOING, additional_text)
    original = c.payments.find_one({"_id": original["_id"]})
    if original is None:
        raise ReturnRefused("The payment to return was not found.")
    check_returnable_outgoing(original)

    debtor_account = c.accounts.find_one({"accountId": (original.get("debtor") or {}).get("accountId")})
    if debtor_account is None:
        raise ReturnRefused(f"{original['paymentId']} has no Leafy Bank debtor account to credit.")
    customer = c.customers.find_one({"customerId": original.get("customerId")})

    now = datetime.now(timezone.utc)
    ctx = _context(c, original, debtor_account, customer, now)
    doc = _return_document(ctx, original, reason, now)
    ctx.payment_doc = doc

    record = lifecycle.build_return_record(
        reason_code=reason.code, reason_text=reason.text, initiator=reason.initiator,
        additional_text=reason.additional_text, return_payment_id=doc["paymentId"],
        originating_stage=STAGE,
    )
    state = original["lifecycle"]["currentState"]

    def claim(session):
        lifecycle.insert_payment(c.payments, doc, session=session)
        return lifecycle.advance(
            c.payments, original["_id"], lifecycle.RETURNED,
            actor=ACTOR, reason=f"Returned by the beneficiary bank — {reason.code} {reason.text}",
            from_state=state, session=session, returned=record, at=now,
            extra={"refs.returnPaymentId": doc["paymentId"]},
        )

    try:
        with c.db.client.start_session() as session:
            returned_original = session.with_transaction(claim)
    except DuplicateKeyError as exc:
        raise ReturnRefused(
            f"{original['paymentId']} has already been returned; a wire is returned once.") from exc

    ctx.current_state = lifecycle.DRAFT
    _record_message(c, original, doc, reason, now)
    _drive(ctx, now)

    gpi_tracking.track(c.payments, returned_original, now=now, outcome=gpi.RETURNED)
    return c.payments.find_one({"_id": doc["_id"]})


def return_incoming(collections: Any, original: dict, *, reason_code: str,
                    additional_text: Optional[str] = None) -> dict:
    """Return an incoming payment whose funds sit in suspense. Returns the RETURN payment (SETTLED).

    We send the pacs.004; the funds leave suspense through the nostro. The original (held at RECEIVED
    as Unable to Apply) ends RETURNED, with its suspense record RELEASED.
    """
    c = collections
    reason = return_reasons.resolve(reason_code, return_reasons.INCOMING, additional_text)
    original = c.payments.find_one({"_id": original["_id"]})
    if original is None:
        raise ReturnRefused("The payment to return was not found.")
    check_returnable_incoming(original)
    if suspense.accounts_of(c) is None:
        raise ReturnRefused("Suspense accounts are not seeded; cannot return the held funds.")

    now = datetime.now(timezone.utc)
    held = original["suspense"]
    # the amount held is what was received, before any FX the normal flow would have applied
    original = {**original, "amount": held["amount"], "currency": held["currency"]}
    ctx = _context(c, original, None, None, now, incoming=True)
    doc = _return_document(ctx, original, reason, now)
    ctx.payment_doc = doc

    record = lifecycle.build_return_record(
        reason_code=reason.code, reason_text=reason.text, initiator=reason.initiator,
        additional_text=reason.additional_text, return_payment_id=doc["paymentId"],
        originating_stage=STAGE,
    )

    def claim(session):
        lifecycle.insert_payment(c.payments, doc, session=session)
        return lifecycle.advance(
            c.payments, original["_id"], lifecycle.RETURNED,
            actor=ACTOR, reason=f"Returned to the sender — {reason.code} {reason.text}",
            from_state=lifecycle.RECEIVED, session=session, returned=record, at=now,
            extra={"refs.returnPaymentId": doc["paymentId"], "suspense.status": suspense.RELEASED,
                   "suspense.releasedAt": now, "suspense.releaseRef": doc["paymentId"]},
        )

    try:
        with c.db.client.start_session() as session:
            session.with_transaction(claim)
    except DuplicateKeyError as exc:
        raise ReturnRefused(
            f"{original['paymentId']} has already been returned; a wire is returned once.") from exc

    ctx.current_state = lifecycle.DRAFT
    _record_message(c, original, doc, reason, now, incoming=True)
    _drive(ctx, now)
    return c.payments.find_one({"_id": doc["_id"]})


# --- the return payment --------------------------------------------------------

def _context(c, original: dict, debtor_account: Optional[dict], customer: Optional[dict],
             now: datetime, *, incoming: bool = False) -> PaymentContext:
    """The context a RETURN payment runs under. `incoming` is True when the ORIGINAL was incoming:
    the return then pays funds out of suspense (direction OUTBOUND, no customer to credit)."""
    oid = ObjectId()
    creditor = original.get("creditor") or {}
    ctx = PaymentContext(
        customer_ref=original.get("customerId") or "",
        debtor_account_ref="",
        instructed_amount=original["amount"],
        instructed_currency=original["currency"],
        payment_type=original.get("type") or "",
        payment_rail="WIRE",
        direction="OUTBOUND" if incoming else "INBOUND",
        collections=c,
        creditor_account_ref=(debtor_account or {}).get("accountId"),
    )
    ctx.now = now
    ctx.payment_oid = oid
    ctx.payment_id = derive_ref("PAY", oid)
    ctx.end_to_end_id = derive_ref("E2E", oid, last_n=12)
    ctx.txn_code = "PMNT-RCDT-ESCT"
    ctx.creditor_account = debtor_account
    ctx.creditor_customer = customer
    ctx.creditor_customer_id = original.get("customerId")
    ctx.inbound_parsed = {"debtor": dict(creditor), "settlementDate": None}
    ctx.return_of = _return_of(original)
    if incoming:
        ctx.return_of["suspenseRelease"] = True
    return ctx


def _return_of(original: dict) -> dict:
    return {
        "paymentId": original["paymentId"],
        "uetr": original.get("uetr"),
        "endToEndId": original.get("endToEndId"),
        "clearingRef": (original.get("clearing") or {}).get("networkRef"),
    }


def _return_document(ctx: PaymentContext, original: dict, reason, now: datetime) -> dict:
    """The RETURN `payments` document: built by the canonical builder, then marked as a return."""
    doc = payment_document.build(
        ctx, debtor=dict(original.get("creditor") or {}), creditor=dict(original.get("debtor") or {}))
    doc["uetr"] = original.get("uetr")
    doc["customerId"] = original.get("customerId")
    doc["direction"] = ctx.direction
    doc["paymentMethod"] = None
    doc["idempotency"]["idempotencyKey"] = idempotency_key(original["paymentId"])
    doc["initiation"]["initiatedBy"] = "FINANCIAL-GATEWAY"
    doc["initiation"]["channel"] = "GATEWAY"
    doc["remittance"]["unstructured"] = f"Return of {original['paymentId']}: {reason.code}"
    doc["returnOf"] = {
        **ctx.return_of,
        "originalMessageId": ((original.get("senderReferences") or {}).get("msgId")
                              or original.get("msgId")),
        "originalMessageName": execution_documents.MESSAGE_FORMATS[execution_documents.PACS008],
    }
    doc["returnReason"] = {k: v for k, v in {
        "reasonCode": reason.code, "reasonText": reason.text, "initiator": reason.initiator,
        "additionalText": reason.additional_text,
    }.items() if v is not None}
    return doc


def _record_message(c, original: dict, doc: dict, reason, now: datetime, *,
                    incoming: bool = False) -> None:
    """The pacs.004 as a `canonicalJsonStorage` message and a `paymentExecutions` record.

    RECEIVED from the beneficiary bank when the original was outgoing; SENT by us when it was
    incoming (an incoming payment has no execution attempt, so its message ref is the stored pacs.008).
    """
    wire = original.get("wireDetails") or {}
    if incoming:
        domestic = (original.get("validation") or {}).get("determinedCategory") == "DOMESTIC"
        original_execution = None
        original_message_ref = (original.get("refs") or {}).get("canonicalJsonId")
        network = None
    else:
        domestic = wire.get("wireType") == "DOMESTIC"
        original_execution = _original_execution(c, original["paymentId"])
        original_message_ref = (original_execution or {}).get("paymentMessageId")
        network = wire.get("network")
    method, clearing_system = clearing_systems.settlement_for(domestic=domestic, network=network)

    message = pacs004.build_return(
        original=original, return_payment=doc,
        direction="INCOMING" if incoming else "OUTGOING",
        reason_code=reason.code, additional_text=reason.additional_text,
        settlement_method=method, clearing_system=clearing_system,
        original_message_ref=original_message_ref,
        clearing_ref=(original.get("clearing") or {}).get("networkRef"), now=now,
    )
    stored = return_message_doc(
        oid=ObjectId(), return_payment=doc, message=message,
        direction="OUTBOUND" if incoming else "INBOUND",
        original_message_ref=original_message_ref, reason_code=reason.code, now=now,
    )
    execution = execution_documents.return_execution(
        payment=doc,
        direction=execution_documents.SENT if incoming else execution_documents.RECEIVED,
        message=message,
        reason_code=reason.code, reason_text=reason.text,
        message_id=pacs004.body(message)["GrpHdr"]["MsgId"],
        original_execution=original_execution, original_message_ref=original_message_ref, now=now,
    )

    def write(session):
        c.db["canonicalJsonStorage"].insert_one(stored, session=session)
        c.db["paymentExecutions"].insert_one(execution, session=session)
        c.payments.update_one(
            {"_id": doc["_id"]},
            {"$set": {"refs.returnMessageId": stored["paymentMessageId"]}}, session=session)

    _in_transaction(c, write)


def _original_execution(c, payment_id: str) -> Optional[dict]:
    attempts = sorted(
        (e for e in c.db["paymentExecutions"].find(
            {"paymentId": payment_id, "leg": {"$ne": execution_documents.COVER_LEG}}, {"_id": 0})
         if e.get("messageType") in (None, execution_documents.PACS008)),
        key=lambda e: e.get("attempt") or 0,
    )
    return attempts[-1] if attempts else None


def _drive(ctx: PaymentContext, now: datetime) -> None:
    """Walk the return from wherever it stands to SETTLED. Safe to call on a half-built return."""
    c = ctx.collections
    state = ctx.current_state
    if state in (lifecycle.SETTLED, lifecycle.RECONCILED):
        return
    steps = [s for s, _ in _WALK]
    if state in (lifecycle.DRAFT, *steps[:-1]):
        remaining = steps[steps.index(state) + 1:] if state in steps else steps
        for target in remaining:
            lifecycle.advance_ctx(ctx, target, actor=ACTOR, reason=dict(_WALK)[target])
        state = ctx.current_state
    if state == lifecycle.ACCEPTED:
        already = c.transactions.find_one({"paymentId": ctx.payment_id}, {"txnId": 1})
        if already is None:
            if ctx.return_of.get("suspenseRelease"):
                _release_from_suspense(ctx, now)
            else:
                apply._credit(ctx, now)
        else:
            lifecycle.advance_ctx(
                ctx, lifecycle.IN_PROGRESS, actor=ACTOR,
                reason="Funds already applied; resuming the return",
                extra={"refs.transactionId": already.get("txnId")},
            )
        state = ctx.current_state
    if state == lifecycle.IN_PROGRESS:
        apply._settle_on_arrival(ctx, now)
        checks.append_checks(c.payments, ctx.payment_oid, [checks.check(
            STAGE, "return_settled", checks.PASS, mode=checks.SYNC,
            detail=(
                f"Return of {ctx.return_of['paymentId']} settled: the customer was credited "
                f"{ctx.instructed_currency} {ctx.instructed_amount:,.2f} through new entries."
            ),
            actor=ACTOR, at=now,
        )])


def _release_from_suspense(ctx: PaymentContext, now: datetime) -> None:
    """The money step of a return of unapplied incoming funds: pay them out of suspense, through the
    nostro. The txn is the RETURN payment's own (`Dr 2411 / Cr 1111`), so it posts and writes back
    like any payment."""
    c = ctx.collections
    pair = suspense.accounts_of(c)
    if pair is None:
        raise ReturnRefused("Suspense accounts are not seeded; cannot release the held funds.")
    nostro, held = pair

    def work(session):
        return suspense.move(
            c, payer=held, payee=nostro, amount=ctx.instructed_amount,
            currency=ctx.instructed_currency, payment_oid=ctx.payment_oid,
            payment_id=ctx.payment_id, kind=suspense.RELEASE,
            description=f"Return of funds — {ctx.return_of.get('paymentId')}", now=now, session=session)

    txn = _in_transaction(c, work)
    lifecycle.advance_ctx(
        ctx, lifecycle.IN_PROGRESS, actor=ACTOR,
        reason=(f"Funds released from suspense: {ctx.instructed_currency} "
                f"{ctx.instructed_amount:,.2f} paid out through the nostro"),
        extra={"refs.transactionId": txn.get("txnId")},
    )


def _in_transaction(c, work):
    client = getattr(getattr(c, "db", None), "client", None)
    if client is None:
        return work(None)
    with client.start_session() as session:
        return session.with_transaction(work)


def _settled_at(payment: dict) -> Optional[datetime]:
    value = (payment.get("clearing") or {}).get("settledAt")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def run_due(connection: Any, db_name: str, *, delay_seconds: float = 20.0) -> int:
    """Return every settled wire that carries a `simulatedReturn`, once its SETTLED state has been
    visible for `delay_seconds`. Returns how many were returned this cycle.

    The lever is the demo's stand-in for the beneficiary bank's pacs.004 arriving. A refusal
    (the wire cannot be returned after all) is recorded on the lever so the sweep does not retry
    it every cycle.
    """
    from process.payment_context import PaymentCollections

    db = connection.get_database(db_name)
    c = PaymentCollections(
        db=db, customers=db["customers"], accounts=db["accounts"], payments=db["payments"],
        transactions=db["transactions"], notifications=db["notifications"],
    )
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=delay_seconds)
    done = 0
    for doc in db["payments"].find({
        "simulatedReturn": {"$ne": None},
        "lifecycle.currentState": {"$in": list(_RETURNABLE_STATES)},
        "lifecycle.settlementStatus": "SETTLED",
    }):
        lever = doc.get("simulatedReturn") or {}
        settled_at = _settled_at(doc)
        if doc.get("return") or lever.get("refusedReason") or settled_at is None or settled_at > cutoff:
            continue
        try:
            return_outgoing(c, doc, reason_code=lever.get("reasonCode"),
                            additional_text=lever.get("additionalText"))
            done += 1
        except (ReturnRefused, return_reasons.ReturnReasonError) as exc:
            logger.warning("simulated return of %s refused: %s", doc["paymentId"], exc)
            db["payments"].update_one(
                {"_id": doc["_id"]}, {"$set": {"simulatedReturn.refusedReason": str(exc)}})
        except Exception:  # noqa: BLE001 - one wire must not stop the sweep
            logger.exception("simulated return of %s failed; retried next cycle", doc["paymentId"])
    return done


def resume_unfinished(connection: Any, db_name: str, *, older_than_seconds: float = 30.0) -> int:
    """Finish returns left half-built by a crash. Returns how many were completed."""
    from process.payment_context import PaymentCollections

    db = connection.get_database(db_name)
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)
    c = PaymentCollections(
        db=db, customers=db["customers"], accounts=db["accounts"], payments=db["payments"],
        transactions=db["transactions"], notifications=db["notifications"],
    )
    done = 0
    for doc in db["payments"].find({
        "returnOf": {"$exists": True},
        "lifecycle.currentState": {"$nin": [lifecycle.SETTLED, lifecycle.RECONCILED]},
        "createdAt": {"$lte": cutoff},
    }):
        original = db["payments"].find_one({"paymentId": doc["returnOf"]["paymentId"]})
        incoming_return = bool((doc.get("returnOf") or {}).get("suspenseRelease"))
        account = db["accounts"].find_one({"accountId": (doc.get("creditor") or {}).get("accountId")})
        if original is None or (account is None and not incoming_return):
            continue
        customer = db["customers"].find_one({"customerId": doc.get("customerId")})
        now = datetime.now(timezone.utc)
        incoming = bool((doc.get("returnOf") or {}).get("suspenseRelease"))
        if incoming:
            held = original.get("suspense") or {}
            original = {**original, "amount": held.get("amount", original["amount"]),
                        "currency": held.get("currency", original["currency"])}
        ctx = _context(c, original, account, customer, now, incoming=incoming)
        ctx.payment_oid, ctx.payment_id = doc["_id"], doc["paymentId"]
        ctx.end_to_end_id = doc["endToEndId"]
        ctx.payment_doc = doc
        ctx.current_state = doc["lifecycle"]["currentState"]
        try:
            if not (doc.get("refs") or {}).get("returnMessageId"):
                # The claim committed but the pacs.004 was never recorded; the three writes of
                # `_record_message` are one transaction, so none of them exists yet.
                returned = doc.get("returnReason") or {}
                reason = return_reasons.resolve(
                    returned.get("reasonCode"),
                    return_reasons.INCOMING if incoming else return_reasons.OUTGOING,
                    returned.get("additionalText"))
                _record_message(c, original, doc, reason, doc.get("createdAt") or now,
                                incoming=incoming)
            _drive(ctx, now)
            done += 1
        except Exception:  # noqa: BLE001 - one stuck return must not stop the others
            logger.exception("could not resume return %s", doc["paymentId"])
    return done
