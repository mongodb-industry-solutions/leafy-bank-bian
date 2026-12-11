"""NACHA return and NOC addenda, types 99 and 98 (ACH phase 5, item 5.2)."""

import pytest

from contexts.payment_rail.domain import ach_return_reasons as reasons
from contexts.payment_rail.domain import nacha_records as rec
from contexts.payment_rail.domain.nacha_format import RECORD_LENGTH, NachaFormatError
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.domain.nacha_writer import write

ODFI_ID = "87654321"
RDFI_ID = "11122233"


def _return_addenda(code="R03", original_trace="876543210000001"):
    return {"addendaTypeCode": "99", "returnReasonCode": code,
            "originalTraceNumber": original_trace, "originalReceivingDfiId": RDFI_ID}


def _noc_addenda(code="C01", original_trace="876543210000001", data="987654321"):
    return {"addendaTypeCode": "98", "changeCode": code, "originalTraceNumber": original_trace,
            "originalReceivingDfiId": RDFI_ID,
            "correctedData": reasons.format_corrected_data(code, {"accountNumber": data})}


def _return_entry(addenda, *, code="21", cents=140_000, trace=f"{RDFI_ID}0000001"):
    return {"transactionCode": code, "receivingDfiId": ODFI_ID, "checkDigit": "2",
            "dfiAccountNumber": "123456789", "amountCents": cents,
            "individualIdNumber": "EMP00123", "individualName": "JANE DOE",
            "traceNumber": trace, "addenda": [addenda]}


def _file(entries, *, sec="PPD"):
    """A return file as the RDFI sends it: the RDFI is the batch's originating DFI."""
    return {
        "fileHeader": {
            "immediateDestination": "123456780", "immediateOrigin": "111222337",
            "fileCreationDate": "261215", "fileCreationTime": "0600",
            "immediateDestinationName": "LEAFY BANK", "immediateOriginName": "FEDACH SIM",
        },
        "batches": [{"header": {
            "companyName": "ABC MFG INC", "companyIdentification": "1123456789",
            "standardEntryClass": sec, "companyEntryDescription": "RETURN",
            "effectiveEntryDate": "261215", "odfiIdentification": RDFI_ID, "batchNumber": 1,
        }, "entries": entries}],
    }


def test_a_return_file_writes_94_character_records_and_reads_back_identically():
    result = write(_file([_return_entry(_return_addenda())]))
    assert all(len(line) == RECORD_LENGTH for line in result["text"].splitlines())
    assert parse(result["text"]) == result["parsed"]
    assert result["parsed"]["malformed"] == [] and result["parsed"]["structuralErrors"] == []
    assert result["parsed"]["controlDiscrepancies"] == []


def test_the_type_99_fields_sit_where_nacha_puts_them():
    text = write(_file([_return_entry(_return_addenda("R03"))]))["text"]
    line = next(l for l in text.splitlines() if l.startswith("799"))
    assert line[3:6] == "R03"
    assert line[6:21] == "876543210000001"          # original entry trace number
    assert line[27:35] == RDFI_ID                    # original receiving DFI
    assert line[79:94] == f"{RDFI_ID}0000001"        # the entry's own trace number


def test_the_parser_names_the_return_fields():
    parsed = write(_file([_return_entry(_return_addenda("R10"))]))["parsed"]
    addenda = parsed["batches"][0]["entries"][0]["addenda"][0]
    assert addenda["addendaTypeCode"] == "99"
    assert addenda["returnReasonCode"] == "R10"
    assert addenda["originalTraceNumber"] == "876543210000001"
    assert addenda["traceNumber"] == f"{RDFI_ID}0000001"


def test_a_noc_round_trips_and_its_corrected_data_parses():
    parsed = write(_file([_return_entry(_noc_addenda("C01", data="555566667"), cents=0)]))["parsed"]
    addenda = parsed["batches"][0]["entries"][0]["addenda"][0]
    assert (addenda["addendaTypeCode"], addenda["changeCode"]) == ("98", "C01")
    assert reasons.parse_corrected_data("C01", addenda["correctedData"]) == {
        "accountNumber": "555566667"}


def test_the_controls_of_a_return_file_tie_out_and_count_the_addenda():
    parsed = write(_file([_return_entry(_return_addenda()),
                          _return_entry(_return_addenda("R02"), trace=f"{RDFI_ID}0000002")]))["parsed"]
    assert parsed["controlDiscrepancies"] == []
    assert parsed["batches"][0]["control"]["entryAddendaCount"] == 4


def test_the_return_transaction_code_is_one_lower_than_the_original():
    assert rec.RETURN_CODE_FOR == {"22": "21", "27": "26", "32": "31", "37": "36"}
    assert set(rec.RETURN_CODE_FOR.values()) == rec.RETURN_CODES


@pytest.mark.parametrize("build, message", [
    (lambda: _file([{**_return_entry(_return_addenda()), "addenda": []}]), "exactly one type 98 or 99"),
    (lambda: _file([_return_entry({"paymentRelatedInformation": "x"})]), "exactly one type 98 or 99"),
    (lambda: _file([_return_entry({**_return_addenda(), "addendaTypeCode": "77"})]), "not supported"),
    (lambda: _file([{**_return_entry(_return_addenda()), "transactionCode": "22"}]),
     "needs a return transaction code"),
])
def test_the_writer_refuses_a_misplaced_or_unknown_addenda(build, message):
    with pytest.raises(NachaFormatError, match=message):
        write(build())


def test_an_origination_entry_with_a_payment_related_addenda_is_unchanged():
    entry = {**_return_entry({"paymentRelatedInformation": "INV 1"}), "transactionCode": "22"}
    parsed = write(_file([entry]))["parsed"]
    addenda = parsed["batches"][0]["entries"][0]["addenda"][0]
    assert addenda["addendaTypeCode"] == "05" and addenda["paymentRelatedInformation"] == "INV 1"


def test_a_return_addenda_of_an_unknown_type_is_held_out_not_raised():
    text = write(_file([_return_entry(_return_addenda())]))["text"]
    broken = text.replace("\n799", "\n777", 1)
    parsed = parse(broken)
    assert parsed["malformed"] and "unknown addenda type" in parsed["malformed"][0]["reason"]


def test_a_return_file_is_deterministic():
    one = write(_file([_return_entry(_return_addenda())]))["text"]
    two = write(_file([_return_entry(_return_addenda())]))["text"]
    assert one == two


def test_a_noc_entry_is_a_zero_dollar_entry_and_a_return_is_not():
    with pytest.raises(NachaFormatError, match="0 on a notification of change"):
        write(_file([_return_entry(_noc_addenda())]))
    with pytest.raises(NachaFormatError, match="positive integer of cents"):
        write(_file([_return_entry(_return_addenda(), cents=0)]))
