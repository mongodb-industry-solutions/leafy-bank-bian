"""NACHA file text -> structure. Pure: stdlib only, no I/O.

The parser never stops at the first bad record and never raises on file content. Scenario A-R3
needs 411 parsed entries plus one malformed entry held out while the file control still says 412,
so a record that cannot be read is reported in `malformed` (entries and addenda) or
`structuralErrors` (everything else), and the rest of the file is still read.

Returns:
    fileHeader, fileControl     the decoded records, or None when missing
    batches                     [{header, entries: [{..., addenda}], control}]
    malformed                   [{line, rawRecord, recordType, reason, batchNumber, and, when
                                  readable, transactionCode, receivingDfiId, amountCents}]
    structuralErrors            [{line, reason, rawRecord}]; line is None for a missing record
    controlDiscrepancies        stated vs computed control values, at batch and file level
    recordCount, paddingCount   real records, and all-nines padding records

`nacha_writer` returns this same shape, so `parse(write(x).text) == write(x).parsed`.
"""

from __future__ import annotations

from . import nacha_controls as controls
from . import nacha_records as rec
from .nacha_format import PADDING_RECORD, RECORD_LENGTH, NachaFormatError, decode


def parse(text: str) -> dict:
    result: dict = {
        "fileHeader": None, "fileControl": None, "batches": [], "malformed": [],
        "structuralErrors": [], "controlDiscrepancies": [], "recordCount": 0, "paddingCount": 0,
    }
    state = _State(result)
    for number, line in enumerate(text.splitlines(), start=1):
        if line == "":
            continue
        if line == PADDING_RECORD:
            result["paddingCount"] += 1
            continue
        result["recordCount"] += 1
        state.read(number, line)
    state.finish()
    return result


class _State:
    def __init__(self, result: dict):
        self.result = result
        self.batch: dict | None = None
        # "ok" or "malformed" once an entry has been seen in this batch; an addenda record
        # belongs to the entry before it.
        self.last_entry: str | None = None

    def read(self, number: int, line: str) -> None:
        kind = line[0]
        if kind == rec.ENTRY_DETAIL:
            self._entry(number, line)
        elif kind == rec.ADDENDA:
            self._addenda(number, line)
        elif len(line) != RECORD_LENGTH:
            self._structural(number, line, f"record is {len(line)} characters, expected "
                                           f"{RECORD_LENGTH}")
        elif kind == rec.FILE_HEADER:
            self._file_header(number, line)
        elif kind == rec.BATCH_HEADER:
            self._batch_header(number, line)
        elif kind == rec.BATCH_CONTROL:
            self._batch_control(number, line)
        elif kind == rec.FILE_CONTROL:
            self._file_control(number, line)
        else:
            self._structural(number, line, f"unknown record type {kind!r}")

    def finish(self) -> None:
        result = self.result
        if result["fileHeader"] is None:
            self._structural(None, None, "no file header record")
        if self.batch is not None:
            self._structural(None, None, f"batch {self._batch_label()} has no batch control")
        if result["fileControl"] is None:
            self._structural(None, None, "no file control record")
            return
        total = result["recordCount"] + result["paddingCount"]
        if total % 10:
            self._structural(None, None, f"file holds {total} records, not a multiple of 10")
        computed = controls.file_controls(result["batches"])
        computed["blockCount"] = controls.block_count(result["recordCount"])
        result["controlDiscrepancies"].extend(
            controls.discrepancies(result["fileControl"], computed, scope="FILE"))

    def _file_header(self, number: int, line: str) -> None:
        if self.result["fileHeader"] is not None:
            self._structural(number, line, "second file header record")
            return
        self.result["fileHeader"] = self._decode(number, line, rec.FILE_HEADER)

    def _batch_header(self, number: int, line: str) -> None:
        if self.batch is not None:
            self._structural(number, line,
                             f"batch {self._batch_label()} has no batch control")
        self.batch = {"header": self._decode(number, line, rec.BATCH_HEADER),
                      "entries": [], "control": None}
        self.last_entry = None
        self.result["batches"].append(self.batch)

    def _entry(self, number: int, line: str) -> None:
        if self.batch is None:
            self._structural(number, line, "entry detail record outside a batch")
            return
        reason = self._entry_problem(line)
        if reason is not None:
            self._hold(number, line, reason)
            self.last_entry = "malformed"
            return
        entry = decode(rec.LAYOUTS[rec.ENTRY_DETAIL], line)
        entry["addenda"] = []
        self.batch["entries"].append(entry)
        self.last_entry = "ok"

    def _addenda(self, number: int, line: str) -> None:
        if self.batch is None or self.last_entry is None:
            self._structural(number, line, "addenda record with no entry before it")
            return
        if self.last_entry == "malformed":
            self._hold(number, line, "addenda of a malformed entry")
            return
        layout = rec.ADDENDA_LAYOUTS.get(line[1:3])
        if layout is None:
            self._hold(number, line, f"unknown addenda type {line[1:3]!r}")
            return
        try:
            addenda = decode(layout, line)
        except NachaFormatError as exc:
            self._hold(number, line, str(exc))
            return
        self.batch["entries"][-1]["addenda"].append(addenda)

    def _batch_control(self, number: int, line: str) -> None:
        if self.batch is None:
            self._structural(number, line, "batch control record outside a batch")
            return
        control = self._decode(number, line, rec.BATCH_CONTROL)
        self.batch["control"] = control
        if control is not None:
            header = self.batch["header"]
            if header is not None and (
                    control["batchNumber"] != header["batchNumber"]
                    or control["odfiIdentification"] != header["odfiIdentification"]):
                self._structural(number, line, "batch control does not match its batch header")
            computed = controls.batch_controls(self.batch["entries"])
            self.result["controlDiscrepancies"].extend(controls.discrepancies(
                control, computed, scope=f"BATCH {self._batch_label()}"))
        self.batch = None
        self.last_entry = None

    def _file_control(self, number: int, line: str) -> None:
        if self.result["fileControl"] is not None:
            self._structural(number, line, "second file control record")
            return
        self.result["fileControl"] = self._decode(number, line, rec.FILE_CONTROL)

    def _decode(self, number: int, line: str, record_type: str) -> dict | None:
        try:
            return decode(rec.LAYOUTS[record_type], line)
        except NachaFormatError as exc:
            self._structural(number, line, str(exc))
            return None

    def _entry_problem(self, line: str) -> str | None:
        if len(line) != RECORD_LENGTH:
            return f"record is {len(line)} characters, expected {RECORD_LENGTH}"
        try:
            entry = decode(rec.LAYOUTS[rec.ENTRY_DETAIL], line)
        except NachaFormatError as exc:
            return str(exc)
        if not (rec.is_credit(entry["transactionCode"]) or rec.is_debit(entry["transactionCode"])):
            return f"unknown transaction code {entry['transactionCode']!r}"
        return None

    def _hold(self, number: int, line: str, reason: str) -> None:
        """Hold a record out of the parsed entries, keeping whatever is still readable."""
        item = {"line": number, "rawRecord": line, "recordType": line[0], "reason": reason,
                "batchNumber": self._batch_label()}
        if line[0] == rec.ENTRY_DETAIL:
            for key, start, stop, number_like in (("transactionCode", 1, 3, False),
                                                  ("receivingDfiId", 3, 11, False),
                                                  ("amountCents", 29, 39, True)):
                chunk = line[start:stop]
                if len(chunk) == stop - start and chunk.isdigit():
                    item[key] = int(chunk) if number_like else chunk
        self.result["malformed"].append(item)

    def _structural(self, number: int | None, line: str | None, reason: str) -> None:
        self.result["structuralErrors"].append(
            {"line": number, "reason": reason, "rawRecord": line})

    def _batch_label(self) -> str | None:
        header = self.batch["header"] if self.batch else None
        return str(header["batchNumber"]) if header else None
