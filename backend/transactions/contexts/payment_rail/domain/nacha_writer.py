"""Structure -> NACHA file text. Pure: stdlib only, no I/O, no clock reads.

Same input, same bytes. The writer computes every control value (service class, counts, hash,
totals, block count) itself and ignores any it is given, so a file it writes always ties out.
Padding records of nines fill the last block to ten records. The settlement date stays blank in
batch headers: the operator fills it in.

Input is the shape `nacha_parser.parse` returns, minus what the writer owns:

    {"fileHeader": {immediateDestination, immediateOrigin, fileCreationDate, fileCreationTime,
                    immediateDestinationName, immediateOriginName, [fileIdModifier, referenceCode]},
     "batches": [{"header": {companyName, companyIdentification, standardEntryClass,
                             companyEntryDescription, effectiveEntryDate, odfiIdentification,
                             batchNumber, [companyDiscretionaryData, companyDescriptiveDate,
                             originatorStatusCode]},
                  "entries": [{transactionCode, receivingDfiId, checkDigit, dfiAccountNumber,
                               amountCents, individualIdNumber, individualName, traceNumber,
                               [discretionaryData, addenda: [{paymentRelatedInformation}]]}]}]}

A return or NOC entry (transaction code 21, 26, 31, 36) carries exactly one addenda record of type
99 `{addendaTypeCode: "99", returnReasonCode, originalTraceNumber, originalReceivingDfiId,
[dateOfDeath, addendaInformation]}` or type 98 `{addendaTypeCode: "98", changeCode,
originalTraceNumber, originalReceivingDfiId, correctedData}`. The addenda's own trace number is
the entry's, so it is not supplied.

Trace numbers are supplied, never invented here: the sequence counter needs persistence.

Refuses (NachaFormatError): an SEC code outside PPD and CCD, an entry whose own
`standardEntryClass` differs from its batch, a prenote code, an amount that is not
positive (zero on a notification of change) or does not fit 10 digits, more than one addenda record, a trace number that does not
start with the batch's ODFI id, a non-ASCII field, an empty batch or file.

Returns `{"text", "parsed", "truncations"}`; `parsed` is the parser's own reading of `text`, and
`truncations` names alphanumeric fields that were cut to fit.
"""

from __future__ import annotations

from . import nacha_controls as controls
from . import nacha_records as rec
from .nacha_format import PADDING_RECORD, NachaFormatError, encode
from .nacha_parser import parse


def write(file: dict) -> dict:
    batches = file.get("batches") or []
    if not batches:
        raise NachaFormatError("a file needs at least one batch")
    records: list[str] = []
    truncations: list[dict] = []

    def emit(record_type: str, values: dict, where: str, layout=None) -> None:
        text, cut = encode(layout or rec.LAYOUTS[record_type], {"recordType": record_type, **values})
        records.append(text)
        truncations.extend({"record": where, "field": name} for name in cut)

    header = file["fileHeader"]
    emit(rec.FILE_HEADER, {
        "priorityCode": rec.PRIORITY_CODE, "fileIdModifier": "A", "recordSize": rec.RECORD_SIZE,
        "blockingFactor": "10", "formatCode": rec.FORMAT_CODE, "referenceCode": "",
        **header,
        "immediateDestination": _routing_field(header["immediateDestination"]),
        "immediateOrigin": _routing_field(header["immediateOrigin"]),
    }, "file header")

    for batch in batches:
        _write_batch(batch, emit)

    batch_controls = controls.file_controls(batches)
    emit(rec.FILE_CONTROL, batch_controls, "file control")
    records.extend([PADDING_RECORD] * controls.padding_records(len(records)))
    text = "\n".join(records) + "\n"
    return {"text": text, "parsed": parse(text), "truncations": truncations}


def _write_batch(batch: dict, emit) -> None:
    header, entries = batch["header"], batch.get("entries") or []
    label = f"batch {header['batchNumber']}"
    sec = header["standardEntryClass"]
    if sec not in rec.SUPPORTED_SEC:
        raise NachaFormatError(f"{label}: SEC code {sec!r} is out of scope; only "
                               f"{', '.join(sorted(rec.SUPPORTED_SEC))} are supported")
    if not entries:
        raise NachaFormatError(f"{label} has no entries")
    for entry in entries:
        _check_entry(entry, header, label)

    computed = controls.batch_controls(entries)
    service_class = _service_class(computed)
    emit(rec.BATCH_HEADER, {
        "companyDiscretionaryData": "", "companyDescriptiveDate": "", "settlementDate": "",
        "originatorStatusCode": "1", **header, "serviceClassCode": service_class,
    }, f"{label} header")
    for entry in entries:
        addenda = entry.get("addenda") or []
        emit(rec.ENTRY_DETAIL, {
            "discretionaryData": "", **entry, "addendaRecordIndicator": "1" if addenda else "0",
        }, f"{label} entry {entry['traceNumber']}")
        for sequence, item in enumerate(addenda, start=1):
            _emit_addenda(emit, entry, item, sequence, label)
    emit(rec.BATCH_CONTROL, {
        "serviceClassCode": service_class,
        "companyIdentification": header["companyIdentification"],
        "messageAuthenticationCode": "", "reserved": "",
        "odfiIdentification": header["odfiIdentification"],
        "batchNumber": header["batchNumber"], **computed,
    }, f"{label} control")


def _emit_addenda(emit, entry: dict, item: dict, sequence: int, label: str) -> None:
    kind = _addenda_type(item)
    where = f"{label} addenda {entry['traceNumber']}"
    if kind == rec.ADDENDA_TYPE_PAYMENT_RELATED:
        emit(rec.ADDENDA, {
            "addendaTypeCode": kind,
            "paymentRelatedInformation": item["paymentRelatedInformation"],
            "addendaSequenceNumber": sequence,
            "entryDetailSequenceNumber": int(entry["traceNumber"][-7:]),
        }, where)
    else:
        emit(rec.ADDENDA, {**item, "addendaTypeCode": kind, "traceNumber": entry["traceNumber"]},
             where, layout=rec.ADDENDA_LAYOUTS[kind])


def _addenda_type(item: dict) -> str:
    kind = item.get("addendaTypeCode") or rec.ADDENDA_TYPE_PAYMENT_RELATED
    if kind not in rec.ADDENDA_LAYOUTS:
        raise NachaFormatError(f"addenda type {kind!r} is not supported")
    return kind


def _check_entry(entry: dict, header: dict, label: str) -> None:
    code = str(entry["transactionCode"])
    if code not in rec.WRITABLE_CODES:
        raise NachaFormatError(f"{label}: transaction code {code!r} is not writable")
    own_sec = entry.get("standardEntryClass")
    if own_sec is not None and own_sec != header["standardEntryClass"]:
        raise NachaFormatError(f"{label}: entry SEC {own_sec!r} differs from the batch's "
                               f"{header['standardEntryClass']!r}")
    addenda = entry.get("addenda") or []
    amount = entry["amountCents"]
    is_noc = any(_addenda_type(item) == rec.ADDENDA_TYPE_NOC for item in addenda)
    if not isinstance(amount, int) or isinstance(amount, bool) or amount < 0 or (
            amount == 0) != is_noc:
        raise NachaFormatError(
            f"{label}: amount must be "
            f"{'0 on a notification of change' if is_noc else 'a positive integer of cents'}, "
            f"got {amount!r}")
    if len(addenda) > rec.MAX_ADDENDA_PER_ENTRY:
        raise NachaFormatError(f"{label}: {header['standardEntryClass']} allows one addenda "
                               f"record per entry")
    kinds = {_addenda_type(item) for item in addenda}
    if code in rec.RETURN_CODES:
        if len(addenda) != 1 or not kinds <= rec.RETURN_ADDENDA_TYPES:
            raise NachaFormatError(f"{label}: return entry {entry['traceNumber']} needs exactly "
                                   f"one type 98 or 99 addenda record")
    elif kinds & rec.RETURN_ADDENDA_TYPES:
        raise NachaFormatError(f"{label}: addenda type 98 or 99 needs a return transaction code")
    if not str(entry["traceNumber"]).startswith(header["odfiIdentification"]):
        raise NachaFormatError(f"{label}: trace number {entry['traceNumber']!r} does not start "
                               f"with the ODFI id {header['odfiIdentification']!r}")


def _service_class(computed: dict) -> str:
    if computed["totalDebitCents"] and computed["totalCreditCents"]:
        return rec.SERVICE_MIXED
    return rec.SERVICE_DEBITS if computed["totalDebitCents"] else rec.SERVICE_CREDITS


def _routing_field(value) -> str:
    """The 10-character immediate destination/origin: a space and the 9-digit routing number."""
    text = str(value)
    return " " + text if len(text) == 9 and text.isdigit() else text
