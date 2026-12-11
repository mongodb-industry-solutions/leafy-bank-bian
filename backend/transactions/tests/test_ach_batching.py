"""ACH batching (phase 4.5): grouping, trace numbers, deterministic bytes."""

import pathlib
from datetime import datetime
from zoneinfo import ZoneInfo

from contexts.payment_rail.domain import ach_batching as b
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.domain.nacha_writer import write

NOW_ET = datetime(2026, 12, 10, 9, 30, tzinfo=ZoneInfo("America/New_York"))


def _payment(n, *, sec="PPD", company="1123456789", desc="PAYROLL", date="2026-12-10",
             routing="111222337", amount=1250.0, code="22"):
    return {"paymentId": f"PAY-{n}", "amount": amount, "achDetails": {
        "secCode": sec, "companyId": company, "companyName": "ABC MFG INC",
        "entryDescription": desc, "effectiveEntryDate": date, "transactionCode": code,
        "receiver": {"routingNumber": routing, "accountNumber": "123456789",
                     "accountType": "CHECKING", "receiverType": "CONSUMER",
                     "name": f"PERSON {n}", "individualId": f"EMP{n:05d}"}}}


def _entries(*payments):
    return [b.queue_entry(p) for p in payments]


def test_compatible_entries_share_a_batch_and_incompatible_ones_do_not():
    entries = _entries(_payment(1), _payment(2), _payment(3, sec="CCD", routing="223344556"),
                       _payment(4, desc="BONUS"), _payment(5, date="2026-12-11"))
    sizes = sorted(len(g) for g in b.group_entries(entries))
    assert sizes == [1, 1, 1, 2]
    assert len(b.group_entries(entries)) == 4


def test_every_entry_lands_in_exactly_one_batch_and_none_is_split():
    entries = _entries(*[_payment(n, desc="A" if n % 2 else "B") for n in range(1, 8)])
    grouped = b.group_entries(entries)
    assert sorted(e["paymentId"] for g in grouped for e in g) == sorted(
        e["paymentId"] for e in entries)


def test_trace_numbers_follow_file_order_from_the_reserved_block():
    entries = _entries(_payment(2), _payment(1), _payment(3, sec="CCD"))
    built = b.build_file(entries, now_et=NOW_ET, first_sequence=100)
    traces = [e["traceNumber"] for batch in built["file"]["batches"] for e in batch["entries"]]
    assert traces == [f"87654321{n:07d}" for n in (100, 101, 102)]
    # Batches sort by key (CCD before PPD), entries by payment id within a batch.
    assert [built["byTrace"][t] for t in traces] == ["PAY-3", "PAY-1", "PAY-2"]
    assert built["placement"]["PAY-3"] == {"traceNumber": traces[0], "batchNumber": 1}
    assert built["placement"]["PAY-2"] == {"traceNumber": traces[2], "batchNumber": 2}


def test_the_built_file_writes_parses_and_ties_out():
    entries = _entries(_payment(1), _payment(2, amount=980.5),
                       _payment(3, sec="CCD", routing="223344556", amount=4850.0, desc="INV 20261"))
    built = b.build_file(entries, now_et=NOW_ET, first_sequence=1)
    written = write(built["file"])
    parsed = written["parsed"]
    assert parsed["malformed"] == [] and parsed["controlDiscrepancies"] == []
    assert parsed["fileControl"]["entryAddendaCount"] == 3
    assert parsed["fileControl"]["totalCreditCents"] == 125000 + 98050 + 485000
    assert parsed["fileControl"]["totalDebitCents"] == 0
    assert [x["header"]["standardEntryClass"] for x in parsed["batches"]] == ["CCD", "PPD"]
    assert all(len(line) == 94 for line in written["text"].splitlines())


def test_excluded_entries_leave_the_file_but_the_others_keep_their_numbers():
    entries = _entries(_payment(1), _payment(2), _payment(3, sec="CCD"))
    full = b.build_file(entries, now_et=NOW_ET, first_sequence=100)
    partial = b.build_file(entries, now_et=NOW_ET, first_sequence=100, exclude=frozenset({"PAY-1"}))
    assert "PAY-1" not in partial["placement"]
    assert "PAY-1" not in partial["byTrace"].values()
    for payment_id in ("PAY-2", "PAY-3"):
        assert partial["placement"][payment_id] == full["placement"][payment_id]
    written = [e["traceNumber"] for batch in partial["file"]["batches"] for e in batch["entries"]]
    assert sorted(written) == sorted(partial["byTrace"])
    assert write(partial["file"])["parsed"]["controlDiscrepancies"] == []


def test_a_batch_whose_entries_are_all_excluded_is_dropped():
    entries = _entries(_payment(1), _payment(2, sec="CCD"))
    built = b.build_file(entries, now_et=NOW_ET, first_sequence=1, exclude=frozenset({"PAY-2"}))
    assert [x["header"]["standardEntryClass"] for x in built["file"]["batches"]] == ["PPD"]


def test_the_same_queue_gives_the_same_bytes_whatever_its_order():
    ps = [_payment(n, sec="CCD" if n == 3 else "PPD") for n in (1, 2, 3, 4)]
    first = write(b.build_file(_entries(*ps), now_et=NOW_ET, first_sequence=7)["file"])["text"]
    second = write(b.build_file(_entries(*reversed(ps)), now_et=NOW_ET, first_sequence=7)["file"])["text"]
    assert first == second


def test_an_addenda_string_becomes_one_addenda_record():
    p = _payment(1)
    p["achDetails"]["addenda"] = "INVOICE 42"
    built = b.build_file(_entries(p), now_et=NOW_ET, first_sequence=1)
    parsed = write(built["file"])["parsed"]
    assert parsed["fileControl"]["entryAddendaCount"] == 2


def test_the_module_does_no_io():
    source = pathlib.Path(b.__file__).read_text()
    for banned in ("pymongo", "import os", "open(", "datetime.now", "requests"):
        assert banned not in source
