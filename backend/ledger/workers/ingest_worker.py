"""Ingest worker — Stage ①: transactions → ledgerEvents.

Change stream on `transactions` inserts. For each settled payment, decomposes it
into a one-doc ledgerEvent with debitLeg + creditLeg and writes it to `ledgerEvents`.
Idempotent via unique idempotencyKey (= paymentId).

Resume token persisted in `changeStreamTokens` so a restart replays nothing and
misses nothing.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone

from bson import ObjectId
from dotenv import load_dotenv
from pymongo.errors import DuplicateKeyError, OperationFailure

from database.connection import MongoDBConnection
from shared.change_stream import iter_with_idle_checkpoint
from shared.coa_cache import ChartOfAccounts
from shared.posting_rules import (
    MAPPING_VERSION,
    SIDE_CREDIT,
    SIDE_DEBIT,
    decompose_fee,
    decompose_principal_payment,
    decompose_reversal,
    decompose_settled_return,
    decompose_settled_debit_return,
)
from shared.refs import PREFIX_GROUP, PREFIX_LEDGER_EVENT, derive_ref

logger = logging.getLogger(__name__)

WORKER_ID = "ingest_worker"

# BIAN SourceSystemReference / SourceTransactionType constants for ledgerEvents.
_SOURCE_SYSTEM = "LEDGER_PIPELINE"
_SOURCE_TYPE_PAYMENT = "PAYMENT"

# `leafy_bank_bian.transactions` is shared with the ThreatSight 360 demo. Every doc it
# writes is stamped with this `sourceSystem`; the change stream filters them out.
_FOREIGN_SOURCE_SYSTEM = "threatsight360"


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def build_ledger_event(
    txn: dict,
    payer_account: dict,
    payee_account: dict,
    coa: ChartOfAccounts,
) -> dict:
    """Pure: assemble the one-doc ledgerEvent from a transaction and its two accounts.

    Stage 9 reversal branch (doc 24 B5): a compensating ``transactions`` doc carries
    ``reversalOf`` pointing at the original txnId. When set, the legs are decomposed with
    debtor/creditor swapped (Dr clearing / Cr customer deposit) so 1131 nets back to zero,
    and the event's ``reversalOf`` is stamped. The idempotency key is ``{paymentId}-REV`` —
    distinct from the principal (``paymentId``), fee (``-FEE``) and settlement
    (``-SETTLEMENT``) events, so a reversal is a second accounting event, not a collision.
    """
    reversal_of = txn.get("reversalOf")
    if reversal_of:
        if txn.get("settlementReversed") and txn.get("returnedDebit"):
            # A settled ACH DEBIT that came back: payer is the clearing account, payee the
            # customer, and the funds leave through the settlement account.
            legs = decompose_settled_debit_return(
                amount=txn["amount"],
                currency=txn.get("currency", "USD"),
                customer_account=payee_account,
                settlement_account_code=txn["settlementAccountCode"],
                clearing_account_id=payer_account["accountId"],
                coa=coa,
            )
        elif txn.get("settlementReversed"):
            # A settled ACH entry that came back: the funds return from the settlement account,
            # not the clearing account, which already nets to zero (ACH phase 5, decision 6).
            legs = decompose_settled_return(
                amount=txn["amount"],
                currency=txn.get("currency", "USD"),
                debtor_account=payer_account,
                settlement_account_code=txn["settlementAccountCode"],
                clearing_account_id=payee_account["accountId"],
                coa=coa,
            )
        else:
            legs = decompose_reversal(
                amount=txn["amount"],
                currency=txn.get("currency", "USD"),
                debtor_account=payer_account,
                creditor_account=payee_account,
                coa=coa,
            )
        return _event_from_legs(
            txn, legs, coa,
            idempotency_suffix="-REV",
            reversal_of=reversal_of,
        )
    legs = decompose_principal_payment(
        amount=txn["amount"],
        currency=txn.get("currency", "USD"),
        debtor_account=payer_account,
        creditor_account=payee_account,
        coa=coa,
    )
    return _event_from_legs(txn, legs, coa)


def build_fee_event(
    txn: dict,
    payer_account: dict,
    coa: ChartOfAccounts,
) -> dict | None:
    """Pure: the SECOND ledgerEvent, for a debtor-borne charge (stage 6, doc 20 B3).

    ## Why a second event rather than two more legs

    `ledgerEvents` carries exactly **one** `debitLeg` and **one** `creditLeg` — not a
    `legs[]` array (decisions.md 2026-06-18, Payton's document-grain model) — and the
    collection validator enforces `debitLeg.amount == creditLeg.amount` per document. So a
    four-leg payment cannot be one event. It is two, which is the better reading anyway:
    recognising fee income is a distinct accounting event from moving the principal.

    The principal event keeps `idempotencyKey == paymentId` **untouched**, because
    `pipeline_read_service.trace_payment` looks the event up by exactly that value. The fee
    event takes `{paymentId}-FEE` — unique, no collision, every existing reader still works.

    Returns None when there is no fee to post, which is the common case.
    """
    legs = decompose_fee(
        fee_amount=txn.get("feeAmount") or 0,
        currency=txn.get("feeCurrency") or txn.get("currency", "USD"),
        debtor_account=payer_account,
        coa=coa,
    )
    if not legs:
        return None
    return _event_from_legs(
        txn, legs, coa,
        idempotency_suffix="-FEE",
        sub_ledger_type="FEE_INCOME",
    )


def _event_from_legs(
    txn: dict,
    legs: list,
    coa: ChartOfAccounts,
    *,
    idempotency_suffix: str = "",
    sub_ledger_type: str = "CUSTOMER_DEPOSITS",
    reversal_of: str | None = None,
) -> dict:
    """The shared ledgerEvent envelope: one debit leg, one credit leg, per the document grain.

    `sub_ledger_type` is passed rather than hardcoded because `subledger_service` copies it
    onto every `subLedgerEntries` row (`:33`). Left at `CUSTOMER_DEPOSITS` a fee event would
    file its revenue credit under customer deposits — a mislabelled sub-ledger, silent, and
    only visible to someone reading the rows.

    `reversal_of` (stage 9) stamps the event's `reversalOf` with the original txnId when the
    source `transactions` doc is a compensating reversal — the field already exists in the
    emitted shape as `None`, so this fills a declared slot, not a new field.
    """
    debit_leg = next(l for l in legs if l.side == SIDE_DEBIT)
    credit_leg = next(l for l in legs if l.side == SIDE_CREDIT)

    oid = ObjectId()
    payment_id = txn["paymentId"]
    occurred_at = txn.get("settledAt") or txn.get("updatedAt") or _now_utc()
    if isinstance(occurred_at, str):
        occurred_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
    period_code = occurred_at.strftime("%Y-%m")
    description = f"{debit_leg.event_type}: {payment_id}"
    if reversal_of:
        description += f" (reversal of {reversal_of})"

    return {
        "_id": oid,
        "eventId": derive_ref(PREFIX_LEDGER_EVENT, oid),
        "idempotencyKey": f"{payment_id}{idempotency_suffix}",
        "groupId": derive_ref(PREFIX_GROUP, oid),
        "occurredAt": occurred_at,
        "valueDate": occurred_at,
        "periodName": occurred_at.strftime("%B %Y"),
        "description": description,
        "meta": {
            "subLedgerType": sub_ledger_type,
            "periodCode": period_code,
            "sourceSystem": _SOURCE_SYSTEM,
        },
        "eventType": debit_leg.event_type,
        "debitLeg": {
            "glAccountCode": debit_leg.gl_account_code,
            "controlAccountCode": coa.control_account_for(debit_leg.gl_account_code),
            "amount": debit_leg.amount_minor,
            "currency": debit_leg.currency,
            "functionalAmount": debit_leg.amount_minor,
            "entityReference": {
                "entityType": "ACCOUNT",
                "entityId": debit_leg.account_id,
            },
        },
        "creditLeg": {
            "glAccountCode": credit_leg.gl_account_code,
            "controlAccountCode": coa.control_account_for(credit_leg.gl_account_code),
            "amount": credit_leg.amount_minor,
            "currency": credit_leg.currency,
            "functionalAmount": credit_leg.amount_minor,
            "entityReference": {
                "entityType": "ACCOUNT",
                "entityId": credit_leg.account_id,
            },
        },
        "sourceReference": {
            "sourceCollection": "transactions",
            "sourceId": payment_id,
            "sourceSystem": _SOURCE_SYSTEM,
            "sourceType": _SOURCE_TYPE_PAYMENT,
        },
        "rail": txn.get("rail"),
        "paymentType": txn.get("paymentType"),
        # All events settle via the scheduled gl_batch sweep; no realtime path.
        "postingMode": {"type": "BATCH"},
        "reversalOf": reversal_of,
        "postingStatus": "PENDING",
        "postingResult": None,
        "mappingVersion": MAPPING_VERSION,
        "createdAt": _now_utc(),
    }


def _load_resume_token(connection: MongoDBConnection, db_name: str) -> dict | None:
    doc = connection.get_collection(db_name, "changeStreamTokens").find_one({"workerId": WORKER_ID})
    return doc.get("resumeToken") if doc else None


def _save_resume_token(connection: MongoDBConnection, db_name: str, token: dict) -> None:
    connection.get_collection(db_name, "changeStreamTokens").update_one(
        {"workerId": WORKER_ID},
        {"$set": {"resumeToken": token, "updatedAt": _now_utc()}},
        upsert=True,
    )


def _clear_resume_token(connection: MongoDBConnection, db_name: str) -> None:
    connection.get_collection(db_name, "changeStreamTokens").delete_one({"workerId": WORKER_ID})


# Bounded retry for account lookups only — covers the transient case where a
# transaction's change-stream event is seen before its payer/payee account
# write has propagated.
_ACCOUNT_LOOKUP_ATTEMPTS = 3
_ACCOUNT_LOOKUP_RETRY_SECONDS = 0.25


def process_transaction(
    txn: dict,
    connection: MongoDBConnection,
    db_name: str,
    coa: ChartOfAccounts,
) -> None:
    """Fetch accounts, build and insert the ledgerEvent for one transaction."""
    payment_id = txn.get("paymentId")
    if not payment_id:
        raise ValueError("transaction missing paymentId")

    payer_account_id = (txn.get("payer") or {}).get("accountId")
    payee_account_id = (txn.get("payee") or {}).get("accountId")
    if not payer_account_id or not payee_account_id:
        raise ValueError(f"transaction {payment_id} missing payer/payee accountId")

    accounts_coll = connection.get_collection(db_name, "accounts")
    payer_account = payee_account = None
    for attempt in range(_ACCOUNT_LOOKUP_ATTEMPTS):
        payer_account = accounts_coll.find_one({"accountId": payer_account_id})
        payee_account = accounts_coll.find_one({"accountId": payee_account_id})
        if payer_account is not None and payee_account is not None:
            break
        if attempt < _ACCOUNT_LOOKUP_ATTEMPTS - 1:
            time.sleep(_ACCOUNT_LOOKUP_RETRY_SECONDS)

    if payer_account is None:
        raise ValueError(f"payer account {payer_account_id!r} not found")
    if payee_account is None:
        raise ValueError(f"payee account {payee_account_id!r} not found")

    le_coll = connection.get_collection(db_name, "ledgerEvents")

    event = build_ledger_event(txn, payer_account, payee_account, coa)
    try:
        le_coll.insert_one(event)
        logger.info("ledgerEvent %s created for paymentId=%s", event["eventId"], payment_id)
    except DuplicateKeyError:
        logger.info("ledgerEvent already exists for paymentId=%s; skipping", payment_id)

    # The fee event is independent and must never stop the principal from posting, so every
    # failure mode is contained here.
    #
    # ⚠️ The broad `except` is deliberate and is the 2026-07-01 prevention rule, not
    # laziness. The principal is already inserted by the time this runs; a raise would
    # escape `process_transaction`, the resume token would never be saved, and the change
    # stream would replay the same event forever — the crash-loop that has fired twice in
    # this repo. `fee_gl_account` handles the missing/non-leaf `4211` case cleanly, but
    # `control_account_for` still raises if `4211` has no non-posting ancestor (`4210`) in
    # the live chart of accounts, and that is a data condition we cannot check from here.
    # A missing fee leg degrades the demo; a crash-looping worker stops it.
    try:
        fee_event = build_fee_event(txn, payer_account, coa)
    except Exception:  # noqa: BLE001 - see above
        logger.exception(
            "could not build the fee event for paymentId=%s — the principal ledgerEvent is "
            "already created and unaffected. Check that GL 4211 and its control account 4210 "
            "exist and are ACTIVE.", payment_id,
        )
        fee_event = None

    if fee_event is not None:
        try:
            le_coll.insert_one(fee_event)
            logger.info(
                "fee ledgerEvent %s created for paymentId=%s (%s minor units to %s)",
                fee_event["eventId"], payment_id,
                fee_event["creditLeg"]["amount"], fee_event["creditLeg"]["glAccountCode"],
            )
        except DuplicateKeyError:
            logger.info("fee ledgerEvent already exists for paymentId=%s; skipping", payment_id)


def run(connection: MongoDBConnection, db_name: str, coa: ChartOfAccounts) -> None:
    logger.info("ingest_worker starting — watching transactions on %s", db_name)
    transactions = connection.get_collection(db_name, "transactions")
    pipeline = [
        {
            "$match": {
                "operationType": "insert",
                # `transactions` is shared with the ThreatSight 360 demo, which loads
                # ~21k rows carrying payer.accountId = "CUST-…" (a customer ref, not an
                # account) and payee.accountId = null. Those are not payments and have
                # no ledger meaning; without this filter process_transaction raises
                # ValueError and the loop below exits on it, taking the worker down.
                # Filtering by provenance rather than by shape so a malformed *payment*
                # still fails loudly instead of being skipped.
                "fullDocument.sourceSystem": {"$ne": _FOREIGN_SOURCE_SYSTEM},
            }
        }
    ]

    # Loops (rather than watching once) because NonResumableChangeStreamError can be
    # raised by a getMore on an already-open cursor, not just by the initial watch()
    # call — a stream that falls behind the oplog window mid-iteration hits the same
    # error later. Both cases need the same clear-token-and-reopen recovery.
    while True:
        resume_token = _load_resume_token(connection, db_name)
        kwargs: dict = {"resume_after": resume_token} if resume_token else {}
        try:
            with transactions.watch(pipeline, **kwargs) as stream:
                checkpoint = lambda token: _save_resume_token(connection, db_name, token)  # noqa: E731
                for change in iter_with_idle_checkpoint(stream, checkpoint):
                    txn = change.get("fullDocument", {})
                    try:
                        process_transaction(txn, connection, db_name, coa)
                        _save_resume_token(connection, db_name, change["_id"])
                    except Exception:
                        logger.exception("error processing paymentId=%s", txn.get("paymentId"))
                        raise
        except OperationFailure as exc:
            if exc.has_error_label("NonResumableChangeStreamError") and resume_token is not None:
                logger.critical(
                    "resume token no longer in oplog (%s); clearing and starting a fresh stream — "
                    "any transactions inserted since the last saved token were NOT ingested into "
                    "ledgerEvents and will not be retried.",
                    exc.details.get("codeName") if exc.details else exc,
                )
                _clear_resume_token(connection, db_name)
                continue
            raise


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

    uri = os.getenv("MONGODB_URI")
    if not uri:
        raise SystemExit("MONGODB_URI is not set")
    db_name = os.getenv("LEAFYBANK_DB_NAME", "leafy_bank_bian")

    connection = MongoDBConnection(uri)
    coa = ChartOfAccounts.from_db(connection, db_name)
    logger.info("CoA loaded: %d accounts", len(coa))

    while True:
        try:
            run(connection, db_name, coa)
        except Exception:
            logger.exception("ingest_worker crashed; restarting in 5s")
            time.sleep(5)


if __name__ == "__main__":
    main()
