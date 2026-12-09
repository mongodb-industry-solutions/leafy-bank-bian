"""Canonical payment -> ISO 20022 pacs.009.001.08 COV (the cover payment). Pure.

A cover wire is two linked messages. The pacs.008 carries the customer credit transfer direct to
the beneficiary bank (`SttlmMtd` COVE, see `pacs008`). This pacs.009 COV is the interbank funds
movement that covers it, sent through the correspondent chain, and it repeats the customer
transfer in `UndrlygCstmrCdtTrf` so each bank on the chain can screen it. Both carry the same
UETR and EndToEndId (PDF: "The same UETR should link the related payment messages").

pacs.009.001.08 is `FinancialInstitutionCreditTransferV08`. As in `pacs008`, every value is read
from the payment or its routing snapshot; the only literals are ISO constants and the `-COV`
suffix that keeps the message's own identifiers distinct from the pacs.008's.

The chain comes from the snapshot's COVER_INTERMEDIARY hops: the first is the instructed agent,
the second (if any) is `IntrmyAgt1`. A third hop has no ISO slot in one transaction here, so the
mapper takes the first two; the router never builds more than two.

Imports nothing but the standard library, `bank_identity` and `pacs008`. Enforced by the same
no-I/O test as `pacs008`.
"""

from __future__ import annotations

from typing import Optional

from contexts.payment_order_initiation.domain import bank_identity
from contexts.payment_rail.domain import pacs008
from contexts.payment_rail.domain.pacs008 import ATTRIBUTE_PREFIX, ROOT, TEXT_KEY

MESSAGE_FORMAT = "pacs.009.001.08"
MESSAGE_STANDARD = "ISO20022"
MAPPING_VERSION = "1.0.0"
MESSAGE_ROOT = "FICdtTrf"
NAMESPACE = "urn:iso:std:iso:20022:tech:xsd:pacs.009.001.08"

# The cover settles across the first intermediary's books.
SETTLEMENT_INSTRUCTED_AGENT = pacs008.SETTLEMENT_INSTRUCTED_AGENT
COVER_ROLE = "COVER_INTERMEDIARY"
_NB_OF_TXS = "1"
_COVER_SUFFIX = "-COV"


def _suffixed(value: Optional[str]) -> Optional[str]:
    return f"{value}{_COVER_SUFFIX}" if value else value


def chain(snapshot: Optional[dict]) -> list:
    """The snapshot's cover hops in order; [] when the route carries none."""
    hops = [h for h in (snapshot or {}).get("route") or [] if h.get("role") == COVER_ROLE]
    return sorted(hops, key=lambda h: h["seq"])


def build(payment: dict, *, snapshot: Optional[dict] = None) -> dict:
    """The pacs.009 COV document for one payment. Pure."""
    debtor = payment.get("debtor") or {}
    creditor = payment.get("creditor") or {}
    remittance = payment.get("remittance") or {}
    clearing = payment.get("clearing") or {}
    snap = snapshot or {}
    snap_instructing = snap.get("instructingAgent") or {}
    snap_beneficiary = snap.get("beneficiaryAgent") or {}

    instg = snap_instructing or {
        "bic": bank_identity.OUR_BIC,
        "bankName": bank_identity.OUR_BANK_NAME,
        "clearingSystemMemberId": debtor.get("clearingSystemMemberId") or bank_identity.OUR_ABA,
        "clearingSystemCode": debtor.get("clearingSystemCode") or bank_identity.OUR_CLEARING_SYSTEM_CODE,
    }
    cdtr_agt = snap_beneficiary or {
        "bic": creditor.get("bic"),
        "bankName": creditor.get("bankName"),
        "clearingSystemMemberId": creditor.get("clearingSystemMemberId"),
        "clearingSystemCode": creditor.get("clearingSystemCode"),
    }
    hops = chain(snap)
    first = hops[0] if hops else {}
    second = hops[1] if len(hops) > 1 else {}

    value_date = (
        snap.get("valueDate") or clearing.get("settlementDate")
        or payment.get("requestedExecutionDate")
    )
    amount = {
        f"{ATTRIBUTE_PREFIX}Ccy": payment.get("currency"),
        TEXT_KEY: payment.get("amount"),
    }

    def fi(source: dict) -> Optional[dict]:
        return pacs008._agent(
            source.get("bic"), source.get("bankName"),
            source.get("clearingSystemMemberId"), source.get("clearingSystemCode"),
        )

    group_header = {
        "MsgId": _suffixed(payment.get("msgId")),
        "CreDtTm": payment.get("initiatedAt"),
        "NbOfTxs": _NB_OF_TXS,
        "SttlmInf": {"SttlmMtd": SETTLEMENT_INSTRUCTED_AGENT},
        "InstgAgt": fi(instg),
        "InstdAgt": pacs008._agent(first.get("bic"), first.get("bankName")),
    }
    transaction = {
        "PmtId": {
            "InstrId": _suffixed(payment.get("instructionId")),
            "EndToEndId": payment.get("endToEndId"),
            "TxId": _suffixed(payment.get("txnId")),
            "UETR": pacs008.iso_uetr(payment.get("uetr")),
        },
        "IntrBkSttlmAmt": dict(amount),
        "IntrBkSttlmDt": value_date,
        "InstgAgt": fi(instg),
        "InstdAgt": pacs008._agent(first.get("bic"), first.get("bankName")),
        "IntrmyAgt1": pacs008._agent(second.get("bic"), second.get("bankName")),
        # The interbank debtor and creditor are the two banks, not the customers.
        "Dbtr": fi(instg),
        "CdtrAgt": fi(cdtr_agt),
        "Cdtr": fi(cdtr_agt),
        # The COV block: the customer transfer this cover funds.
        "UndrlygCstmrCdtTrf": {
            "Dbtr": pacs008._party(debtor),
            "DbtrAcct": pacs008._account(debtor),
            "DbtrAgt": fi(instg),
            "CdtrAgt": fi(cdtr_agt),
            "Cdtr": pacs008._party(creditor),
            "CdtrAcct": pacs008._account(creditor),
            "InstdAmt": dict(amount),
            "RmtInf": pacs008._remittance(remittance),
        },
    }
    return {ROOT: {MESSAGE_ROOT: {"GrpHdr": group_header, "CdtTrfTxInf": [transaction]}}}


def body(message: dict) -> dict:
    """The `FICdtTrf` body of a message, tolerating an already-unwrapped one."""
    return ((message or {}).get(ROOT) or {}).get(MESSAGE_ROOT) or message or {}


def elements(message: dict) -> list:
    """Element path of every populated node, relative to `FICdtTrf`, for the audit and ISO view."""
    return pacs008._elements_of(body(message))


def to_xml(message: dict, *, indent: bool = True) -> str:
    """Well-formed pacs.009 XML, not XSD-validated (same caveat as `pacs008.to_xml`)."""
    return pacs008._serialise(message, MESSAGE_ROOT, NAMESPACE, indent=indent)
