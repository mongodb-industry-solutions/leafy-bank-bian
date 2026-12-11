"""NACHA core (ACH phase 2, items 2.1 to 2.5): record layouts, controls, writer, parser.

The sample fixture is rebuilt from the field layout in Doina's Dec 3 requirements (the PDF extract
wraps the records and loses spacing). It was assembled independently of the writer, so the
writer is checked against bytes it did not produce.
"""

import ast
from pathlib import Path

import pytest

from contexts.payment_rail.domain import nacha_controls as controls
from contexts.payment_rail.domain import nacha_records as rec
from contexts.payment_rail.domain.nacha_format import (
    RECORD_LENGTH, NachaFormatError, dollars_to_cents, format_yymmdd, parse_yymmdd)
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.domain.nacha_writer import write

_TRANSACTIONS = Path(__file__).resolve().parent.parent
SAMPLE = (_TRANSACTIONS / "tests/fixtures/sample_nacha_ppd_ccd.ach").read_text()

_NEW_MODULES = [
    "contexts/payment_rail/domain/nacha_format.py",
    "contexts/payment_rail/domain/nacha_records.py",
    "contexts/payment_rail/domain/nacha_controls.py",
    "contexts/payment_rail/domain/nacha_parser.py",
    "contexts/payment_rail/domain/nacha_writer.py",
    "contexts/payment_rail/domain/ach_validation.py",
    "contexts/payment_rail/domain/ach_return_reasons.py",
    "contexts/payment_orchestration/domain/ach_windows.py",
]


def _writer_input(parsed: dict) -> dict:
    return {
        "fileHeader": parsed["fileHeader"],
        "batches": [{"header": b["header"], "entries": b["entries"]} for b in parsed["batches"]],
    }


def _entry(sequence: int, cents: int, *, code="22", receiving="11122233", check="7") -> dict:
    return {
        "transactionCode": code, "receivingDfiId": receiving, "checkDigit": check,
        "dfiAccountNumber": "123456789", "amountCents": cents,
        "individualIdNumber": f"EMP{sequence:05d}", "individualName": f"PERSON {sequence}",
        "traceNumber": f"87654321{sequence:07d}",
    }


def _file(entries: list[dict], *, sec="PPD") -> dict:
    return {
        "fileHeader": {
            "immediateDestination": "123456780", "immediateOrigin": "876543212",
            "fileCreationDate": "261203", "fileCreationTime": "1530",
            "immediateDestinationName": "ACH OPERATOR", "immediateOriginName": "LEAFY BANK",
        },
        "batches": [{"header": {
            "companyName": "ABC MFG INC", "companyIdentification": "1123456789",
            "standardEntryClass": sec, "companyEntryDescription": "PAYROLL",
            "effectiveEntryDate": "261204", "odfiIdentification": "87654321", "batchNumber": 1,
        }, "entries": entries}],
    }


# --- 2.1 the sample fixture -----------------------------------------------------

def test_every_sample_record_is_94_characters_and_the_file_is_whole_blocks():
    lines = SAMPLE.splitlines()
    assert all(len(line) == RECORD_LENGTH for line in lines)
    assert len(lines) % 10 == 0


def test_the_sample_parses_to_the_numbers_in_the_requirements():
    parsed = parse(SAMPLE)
    assert parsed["malformed"] == [] and parsed["structuralErrors"] == []
    assert parsed["controlDiscrepancies"] == []
    assert len(parsed["batches"]) == 2
    assert sum(len(b["entries"]) for b in parsed["batches"]) == 3
    assert parsed["recordCount"] == 9 and parsed["paddingCount"] == 1
    control = parsed["fileControl"]
    assert control["entryHash"] == 44578921                      # 0044578921
    assert control["totalCreditCents"] == 223050
    assert control["totalDebitCents"] == 485000
    assert control["blockCount"] == 1 and control["entryAddendaCount"] == 3
    first = parsed["batches"][0]["entries"][0]
    assert (first["transactionCode"], first["receivingDfiId"], first["checkDigit"]) == (
        "22", "11122233", "7")
    assert first["amountCents"] == 125000 and first["traceNumber"] == "876543210000001"
    assert [b["header"]["standardEntryClass"] for b in parsed["batches"]] == ["PPD", "CCD"]


def test_the_sample_round_trips_byte_for_byte():
    parsed = parse(SAMPLE)
    written = write(_writer_input(parsed))
    assert written["text"] == SAMPLE
    assert written["parsed"] == parsed
    assert written["truncations"] == []


def test_the_same_input_gives_the_same_bytes():
    entries = [_entry(1, 5000), _entry(2, 7500)]
    assert write(_file(entries))["text"] == write(_file(entries))["text"]


# --- 2.2 format primitives ---------------------------------------------------------

def test_amounts_convert_to_integer_cents_and_refuse_a_third_decimal():
    assert dollars_to_cents(1250.0) == 125000
    assert dollars_to_cents("0.07") == 7
    with pytest.raises(NachaFormatError):
        dollars_to_cents(10.005)


def test_yymmdd_round_trips_and_refuses_nonsense():
    assert parse_yymmdd("261204").isoformat() == "2026-12-04"
    assert format_yymmdd(parse_yymmdd("270917")) == "270917"
    for bad in ("26120", "261304", "26-12-"):
        with pytest.raises(NachaFormatError):
            parse_yymmdd(bad)


# --- 2.3 controls --------------------------------------------------------------------

def test_the_entry_hash_keeps_the_rightmost_ten_digits():
    assert controls.entry_hash(["11122233", "11122233"]) == 22244466
    assert controls.entry_hash(["99999999"] * 200) == (99999999 * 200) % 10 ** 10


def test_blocks_and_padding():
    assert [controls.block_count(n) for n in (1, 10, 11)] == [1, 1, 2]
    assert [controls.padding_records(n) for n in (9, 10, 11)] == [1, 0, 9]


def test_a_batch_control_counts_addenda_and_splits_debits_from_credits():
    entries = [_entry(1, 100), {**_entry(2, 250, code="27"), "addenda": [{}]}]
    assert controls.batch_controls(entries) == {
        "entryAddendaCount": 3, "entryHash": 22244466,
        "totalDebitCents": 250, "totalCreditCents": 100}


def test_an_unknown_transaction_code_is_refused_by_the_totals():
    with pytest.raises(ValueError):
        controls.batch_controls([_entry(1, 100, code="99")])


def _sample_lines() -> list[str]:
    return SAMPLE.splitlines()


def _by_field(parsed: dict, scope_prefix: str) -> dict:
    return {d["field"]: d for d in parsed["controlDiscrepancies"]
            if d["scope"].startswith(scope_prefix)}


def test_a_changed_amount_is_named_by_the_verifier():
    lines = _sample_lines()
    lines[2] = lines[2].replace("0000125000", "0000135000")
    found = _by_field(parse("\n".join(lines) + "\n"), "BATCH 1")
    assert set(found) == {"totalCreditCents"}
    assert found["totalCreditCents"]["difference"] == -10000


def test_a_dropped_entry_is_named_by_the_verifier():
    lines = _sample_lines()
    del lines[3]
    parsed = parse("\n".join(lines) + "\n")
    found = _by_field(parsed, "BATCH 1")
    assert found["entryAddendaCount"]["difference"] == 1
    assert found["totalCreditCents"]["difference"] == 98050
    assert "entryHash" in found


def test_a_duplicated_entry_is_named_by_the_verifier():
    lines = _sample_lines()
    lines.insert(3, lines[3])
    found = _by_field(parse("\n".join(lines) + "\n"), "BATCH 1")
    assert found["entryAddendaCount"]["difference"] == -1
    assert found["totalCreditCents"]["difference"] == -98050


# --- 2.4 writer ---------------------------------------------------------------------

def test_every_written_record_is_94_characters_in_whole_blocks():
    text = write(_file([_entry(n, 1000 + n) for n in range(1, 24)]))["text"]
    lines = text.splitlines()
    assert all(len(line) == RECORD_LENGTH for line in lines)
    assert len(lines) % 10 == 0


def test_the_writer_computes_controls_and_leaves_the_settlement_date_blank():
    parsed = write(_file([_entry(1, 1000), _entry(2, 2500, code="27")]))["parsed"]
    batch = parsed["batches"][0]
    assert batch["header"]["serviceClassCode"] == "200"
    assert batch["header"]["settlementDate"] == ""
    assert batch["control"]["totalCreditCents"] == 1000
    assert batch["control"]["totalDebitCents"] == 2500
    assert parsed["controlDiscrepancies"] == []


@pytest.mark.parametrize("code, expected", [("22", "220"), ("27", "225")])
def test_a_one_directional_batch_gets_its_own_service_class(code, expected):
    parsed = write(_file([_entry(1, 1000, code=code)]))["parsed"]
    assert parsed["batches"][0]["header"]["serviceClassCode"] == expected


def test_an_addenda_record_is_written_and_read_back():
    entry = {**_entry(1, 1000), "addenda": [{"paymentRelatedInformation": "INVOICE 42"}]}
    written = write(_file([entry]))
    back = written["parsed"]["batches"][0]["entries"][0]
    assert back["addendaRecordIndicator"] == "1"
    assert back["addenda"][0]["paymentRelatedInformation"] == "INVOICE 42"
    assert back["addenda"][0]["entryDetailSequenceNumber"] == 1
    assert written["parsed"]["batches"][0]["control"]["entryAddendaCount"] == 2
    assert written["parsed"]["controlDiscrepancies"] == []


def test_a_field_cut_to_fit_is_reported():
    entry = {**_entry(1, 1000), "individualName": "N" * 30}
    written = write(_file([entry]))
    assert {"record": "batch 1 entry 876543210000001", "field": "individualName"} in (
        written["truncations"])
    assert written["parsed"]["batches"][0]["entries"][0]["individualName"] == "N" * 22


@pytest.mark.parametrize("build, message", [
    (lambda: _file([_entry(1, 1000)], sec="WEB"), "out of scope"),
    (lambda: _file([_entry(1, 1000)], sec="IAT"), "out of scope"),
    (lambda: _file([_entry(1, 0)]), "positive integer"),
    (lambda: _file([_entry(1, -5)]), "positive integer"),
    (lambda: _file([_entry(1, 10 ** 10)]), "does not fit"),
    (lambda: _file([_entry(1, 1000, code="23")]), "not writable"),
    (lambda: _file([{**_entry(1, 1000), "standardEntryClass": "CCD"}]), "differs from the batch"),
    (lambda: _file([{**_entry(1, 1000), "addenda": [{"paymentRelatedInformation": "A"}] * 2}]),
     "one addenda"),
    (lambda: _file([{**_entry(1, 1000), "traceNumber": "111111110000001"}]), "ODFI id"),
    (lambda: _file([{**_entry(1, 1000), "individualName": "JOSÉ"}]), "printable ASCII"),
    (lambda: _file([]), "no entries"),
])
def test_the_writer_refuses_what_is_out_of_scope_or_malformed(build, message):
    with pytest.raises(NachaFormatError, match=message):
        write(build())


def test_a_file_with_no_batches_is_refused():
    with pytest.raises(NachaFormatError, match="at least one batch"):
        write({"fileHeader": _file([_entry(1, 1)])["fileHeader"], "batches": []})


# --- 2.5 parser: never stops at the first bad record ---------------------------------

def _payroll_file_text() -> tuple[str, list[dict]]:
    """A 412-entry PPD credit file whose control record says 412 entries and $2,418,900.00."""
    amounts = [583_000] * 410 + [580_000, 2_280_000]
    entries = [_entry(n, cents) for n, cents in enumerate(amounts, start=1)]
    assert sum(amounts) == 241_890_000
    return write(_file(entries))["text"], entries


def test_a_malformed_entry_is_held_out_and_explains_the_control_gap_exactly():
    """Scenario A-R3: control says 412 entries and $2,418,900.00; 411 parse and $2,396,100.00
    is posted. The held-out record is the $22,800.00 entry that closes the gap."""
    text, _ = _payroll_file_text()
    lines = text.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("6") and
                 line[29:39] == "0002280000")
    lines[index] = lines[index][:-4] + "XXXX"                   # unreadable trace number
    parsed = parse("\n".join(lines) + "\n")

    assert parsed["fileControl"]["entryAddendaCount"] == 412
    assert parsed["fileControl"]["totalCreditCents"] == 241_890_000
    assert sum(len(b["entries"]) for b in parsed["batches"]) == 411
    assert len(parsed["malformed"]) == 1
    held = parsed["malformed"][0]
    assert held["amountCents"] == 2_280_000 and held["transactionCode"] == "22"
    assert held["line"] == index + 1 and "traceNumber" in held["reason"]

    file_gap = _by_field(parsed, "FILE")
    assert file_gap["entryAddendaCount"]["difference"] == 1
    assert file_gap["totalCreditCents"]["difference"] == 2_280_000
    assert _by_field(parsed, "BATCH 1")["totalCreditCents"]["difference"] == 2_280_000
    assert controls.gap_explained_by(
        [d for d in parsed["controlDiscrepancies"] if d["scope"] == "FILE"], parsed["malformed"])
    assert parsed["structuralErrors"] == []


def test_a_gap_the_held_out_records_do_not_match_is_not_called_explained():
    text, _ = _payroll_file_text()
    lines = text.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("6"))
    lines[index] = lines[index][:-4] + "XXXX"                   # a $5,830.00 entry
    parsed = parse("\n".join(lines) + "\n")
    file_gap = [d for d in parsed["controlDiscrepancies"] if d["scope"] == "FILE"]
    assert controls.gap_explained_by(file_gap, parsed["malformed"])
    assert not controls.gap_explained_by(file_gap, [])
    other_amount = [{**parsed["malformed"][0], "amountCents": 2_280_000}]
    assert not controls.gap_explained_by(file_gap, other_amount)


def test_a_short_entry_record_is_held_out_with_its_readable_amount():
    lines = _sample_lines()
    lines[2] = lines[2][:60]
    parsed = parse("\n".join(lines) + "\n")
    assert parsed["malformed"][0]["amountCents"] == 125000
    assert "60 characters" in parsed["malformed"][0]["reason"]
    assert len(parsed["batches"][0]["entries"]) == 1


def test_an_unknown_transaction_code_is_held_out():
    lines = _sample_lines()
    lines[2] = lines[2][:1] + "99" + lines[2][3:]
    parsed = parse("\n".join(lines) + "\n")
    assert "unknown transaction code" in parsed["malformed"][0]["reason"]


def test_addenda_of_a_malformed_entry_is_held_out_with_it():
    entry = {**_entry(1, 1000), "addenda": [{"paymentRelatedInformation": "X"}]}
    lines = write(_file([entry]))["text"].splitlines()
    lines[2] = lines[2][:-4] + "XXXX"
    parsed = parse("\n".join(lines) + "\n")
    assert [m["recordType"] for m in parsed["malformed"]] == ["6", "7"]


def test_structural_problems_are_reported_not_raised():
    lines = _sample_lines()
    del lines[4]                                                # batch 1 control
    lines.insert(1, "7" + "x" * 93)                             # addenda with no entry before
    lines.append("Z" * 94)                                      # unknown record type
    parsed = parse("\n".join(lines) + "\n")
    reasons = " | ".join(e["reason"] for e in parsed["structuralErrors"])
    assert "has no batch control" in reasons
    assert "addenda record with no entry" in reasons
    assert "unknown record type" in reasons


def test_an_empty_or_garbage_file_does_not_raise():
    for text in ("", "not a nacha file\n", "\n\n"):
        parsed = parse(text)
        assert parsed["batches"] == []
    assert "no file header record" in [e["reason"] for e in parse("")["structuralErrors"]]


def test_a_file_that_is_not_padded_to_a_block_is_reported():
    lines = [line for line in _sample_lines() if line != "9" * 94]
    parsed = parse("\n".join(lines) + "\n")
    assert any("not a multiple of 10" in e["reason"] for e in parsed["structuralErrors"])


def test_windows_line_endings_and_a_missing_final_newline_parse_the_same():
    expected = parse(SAMPLE)
    assert parse(SAMPLE.replace("\n", "\r\n")) == expected
    assert parse(SAMPLE.rstrip("\n")) == expected


# --- no I/O -------------------------------------------------------------------------

@pytest.mark.parametrize("module", _NEW_MODULES)
def test_the_ach_core_does_no_io(module):
    """Pure modules: callable with a dict and nothing else. Standard library, siblings in the
    same package, and the banking-day calendar are the only imports allowed."""
    tree = ast.parse((_TRANSACTIONS / module).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            imported.add(node.module or "")
    forbidden = [m for m in imported
                 if m.split(".")[0] in {"pymongo", "bson", "process", "requests", "httpx",
                                        "database", "services", "os", "socket", "pathlib"}]
    assert not forbidden, f"{module} must stay pure; it imports {forbidden}"
    assert {m for m in imported if m.startswith("shared")} <= {"shared"}


def test_the_unsupported_sec_codes_stay_out_of_the_supported_set():
    assert rec.SUPPORTED_SEC == {"PPD", "CCD"}
