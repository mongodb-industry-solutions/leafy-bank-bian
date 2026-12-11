"""The six NACHA record layouts, each written once. Pure: stdlib only, no I/O.

Record types: 1 file header, 5 batch header, 6 entry detail, 7 addenda, 8 batch control,
9 file control. A record is a plain dict keyed by the field names below; the parser produces the
same dicts the writer consumes, which is what makes a byte-identical round trip testable.

Scope (the Dec 3 requirements): USD, SEC codes PPD and CCD only, credits and debits. IAT, WEB, TEL,
prenotes and reversing files are out of scope, so the writer refuses them.
"""

from __future__ import annotations

from .nacha_format import ALPHA, DIGITS, NUMBER, Field

FILE_HEADER, BATCH_HEADER, ENTRY_DETAIL, ADDENDA, BATCH_CONTROL, FILE_CONTROL = (
    "1", "5", "6", "7", "8", "9")

LAYOUTS: dict[str, tuple[Field, ...]] = {
    FILE_HEADER: (
        Field("recordType", 1, DIGITS), Field("priorityCode", 2, DIGITS),
        Field("immediateDestination", 10, ALPHA), Field("immediateOrigin", 10, ALPHA),
        Field("fileCreationDate", 6, DIGITS), Field("fileCreationTime", 4, DIGITS),
        Field("fileIdModifier", 1, ALPHA), Field("recordSize", 3, DIGITS),
        Field("blockingFactor", 2, DIGITS), Field("formatCode", 1, DIGITS),
        Field("immediateDestinationName", 23, ALPHA), Field("immediateOriginName", 23, ALPHA),
        Field("referenceCode", 8, ALPHA),
    ),
    BATCH_HEADER: (
        Field("recordType", 1, DIGITS), Field("serviceClassCode", 3, DIGITS),
        Field("companyName", 16, ALPHA), Field("companyDiscretionaryData", 20, ALPHA),
        Field("companyIdentification", 10, ALPHA), Field("standardEntryClass", 3, ALPHA),
        Field("companyEntryDescription", 10, ALPHA), Field("companyDescriptiveDate", 6, ALPHA),
        Field("effectiveEntryDate", 6, ALPHA), Field("settlementDate", 3, ALPHA),
        Field("originatorStatusCode", 1, ALPHA), Field("odfiIdentification", 8, DIGITS),
        Field("batchNumber", 7, NUMBER),
    ),
    ENTRY_DETAIL: (
        Field("recordType", 1, DIGITS), Field("transactionCode", 2, DIGITS),
        Field("receivingDfiId", 8, DIGITS), Field("checkDigit", 1, DIGITS),
        Field("dfiAccountNumber", 17, ALPHA), Field("amountCents", 10, NUMBER),
        Field("individualIdNumber", 15, ALPHA), Field("individualName", 22, ALPHA),
        Field("discretionaryData", 2, ALPHA), Field("addendaRecordIndicator", 1, DIGITS),
        Field("traceNumber", 15, DIGITS),
    ),
    ADDENDA: (
        Field("recordType", 1, DIGITS), Field("addendaTypeCode", 2, DIGITS),
        Field("paymentRelatedInformation", 80, ALPHA), Field("addendaSequenceNumber", 4, NUMBER),
        Field("entryDetailSequenceNumber", 7, NUMBER),
    ),
    BATCH_CONTROL: (
        Field("recordType", 1, DIGITS), Field("serviceClassCode", 3, DIGITS),
        Field("entryAddendaCount", 6, NUMBER), Field("entryHash", 10, NUMBER),
        Field("totalDebitCents", 12, NUMBER), Field("totalCreditCents", 12, NUMBER),
        Field("companyIdentification", 10, ALPHA), Field("messageAuthenticationCode", 19, ALPHA),
        Field("reserved", 6, ALPHA), Field("odfiIdentification", 8, DIGITS),
        Field("batchNumber", 7, NUMBER),
    ),
    FILE_CONTROL: (
        Field("recordType", 1, DIGITS), Field("batchCount", 6, NUMBER),
        Field("blockCount", 6, NUMBER), Field("entryAddendaCount", 8, NUMBER),
        Field("entryHash", 10, NUMBER), Field("totalDebitCents", 12, NUMBER),
        Field("totalCreditCents", 12, NUMBER), Field("reserved", 39, ALPHA),
    ),
}

# Addenda types. 05 carries payment-related information on an origination entry; 98 and 99 ride
# on a return or NOC entry and name the original entry by its trace number.
ADDENDA_TYPE_PAYMENT_RELATED, ADDENDA_TYPE_NOC, ADDENDA_TYPE_RETURN = "05", "98", "99"

ADDENDA_LAYOUTS: dict[str, tuple[Field, ...]] = {
    ADDENDA_TYPE_PAYMENT_RELATED: LAYOUTS[ADDENDA],
    ADDENDA_TYPE_NOC: (
        Field("recordType", 1, DIGITS), Field("addendaTypeCode", 2, DIGITS),
        Field("changeCode", 3, ALPHA), Field("originalTraceNumber", 15, DIGITS),
        Field("reserved1", 6, ALPHA), Field("originalReceivingDfiId", 8, DIGITS),
        Field("correctedData", 29, ALPHA), Field("reserved2", 15, ALPHA),
        Field("traceNumber", 15, DIGITS),
    ),
    ADDENDA_TYPE_RETURN: (
        Field("recordType", 1, DIGITS), Field("addendaTypeCode", 2, DIGITS),
        Field("returnReasonCode", 3, ALPHA), Field("originalTraceNumber", 15, DIGITS),
        Field("dateOfDeath", 6, ALPHA), Field("originalReceivingDfiId", 8, DIGITS),
        Field("addendaInformation", 44, ALPHA), Field("traceNumber", 15, DIGITS),
    ),
}

PRIORITY_CODE = "01"
RECORD_SIZE = "094"
FORMAT_CODE = "1"

# Service class: 200 mixed debits and credits, 220 credits only, 225 debits only.
SERVICE_MIXED, SERVICE_CREDITS, SERVICE_DEBITS = "200", "220", "225"

SEC_PPD, SEC_CCD = "PPD", "CCD"
SUPPORTED_SEC = frozenset({SEC_PPD, SEC_CCD})

# Transaction codes by direction. 22/27 checking and 32/37 savings are what Leafy originates;
# 21/26/31/36 are return and NOC entries, and 23/28/33/38 prenotes (out of scope, read-only).
CREDIT_CODES = frozenset({"21", "22", "23", "24", "31", "32", "33", "34"})
DEBIT_CODES = frozenset({"26", "27", "28", "29", "36", "37", "38", "39"})
CHECKING_CODES = frozenset({"21", "22", "23", "24", "26", "27", "28", "29"})
SAVINGS_CODES = frozenset({"31", "32", "33", "34", "36", "37", "38", "39"})
ORIGINATION_CODES = frozenset({"22", "27", "32", "37"})
RETURN_CODES = frozenset({"21", "26", "31", "36"})
WRITABLE_CODES = ORIGINATION_CODES | RETURN_CODES

# A return or NOC entry takes the original entry's transaction code one lower: 22 to 21, 27 to 26,
# 32 to 31, 37 to 36. Simulated rule; full Nacha rules conformance is out of scope.
RETURN_CODE_FOR = {"22": "21", "27": "26", "32": "31", "37": "36"}
RETURN_ADDENDA_TYPES = frozenset({ADDENDA_TYPE_NOC, ADDENDA_TYPE_RETURN})

# PPD and CCD allow at most one addenda record per entry.
MAX_ADDENDA_PER_ENTRY = 1


def is_credit(transaction_code: str) -> bool:
    return str(transaction_code) in CREDIT_CODES


def is_debit(transaction_code: str) -> bool:
    return str(transaction_code) in DEBIT_CODES
