"""Fixed-width primitives for NACHA records. Pure: stdlib only, no I/O.

A NACHA file is text, one 94-character record per line. Every field is one of three kinds:

* `A` alphanumeric: left-justified, space padded, printable ASCII only.
* `Z` number: right-justified, zero padded, held as an `int` (amounts are integer cents).
* `D` digit string: fixed width, held as a `str` (routing ids, trace numbers, codes).

`nacha_records` writes each record's field layout once; `encode` and `decode` below turn a layout
plus values into a record and back, so the writer and the parser cannot disagree about a position.
"""

from __future__ import annotations

from datetime import date
from typing import Iterable, NamedTuple

RECORD_LENGTH = 94
BLOCKING_FACTOR = 10
PADDING_RECORD = "9" * RECORD_LENGTH

ALPHA, NUMBER, DIGITS = "A", "Z", "D"


class NachaFormatError(ValueError):
    """A value cannot be written to, or read from, its field."""


class Field(NamedTuple):
    name: str
    width: int
    kind: str


def encode(layout: Iterable[Field], values: dict) -> tuple[str, list[str]]:
    """The 94-character record for `values`, and the names of any alphanumeric fields that were
    cut to fit. A number or digit string that does not fit is an error, never a silent cut."""
    parts: list[str] = []
    truncated: list[str] = []
    for field in layout:
        value = values.get(field.name)
        if field.kind == ALPHA:
            text, was_cut = _alpha(value, field)
            if was_cut:
                truncated.append(field.name)
            parts.append(text)
        elif field.kind == NUMBER:
            parts.append(_number(value, field))
        else:
            parts.append(_digits(value, field))
    record = "".join(parts)
    if len(record) != RECORD_LENGTH:
        raise NachaFormatError(f"layout is {len(record)} characters wide, expected {RECORD_LENGTH}")
    return record, truncated


def decode(layout: Iterable[Field], record: str) -> dict:
    """The field values of a 94-character record. Raises NachaFormatError on a field that does
    not hold what its kind requires (a letter in a number, say)."""
    if len(record) != RECORD_LENGTH:
        raise NachaFormatError(f"record is {len(record)} characters, expected {RECORD_LENGTH}")
    values: dict = {}
    position = 0
    for field in layout:
        raw = record[position:position + field.width]
        position += field.width
        if field.kind == NUMBER:
            if not raw.isdigit():
                raise NachaFormatError(f"{field.name} is not numeric: {raw!r}")
            values[field.name] = int(raw)
        elif field.kind == DIGITS:
            if not raw.isdigit():
                raise NachaFormatError(f"{field.name} is not numeric: {raw!r}")
            values[field.name] = raw
        else:
            values[field.name] = raw.rstrip(" ")
    return values


def format_yymmdd(d: date) -> str:
    return d.strftime("%y%m%d")


def parse_yymmdd(text: str) -> date:
    """A NACHA `YYMMDD` date. Two-digit years map to 2000 to 2099."""
    if len(text) != 6 or not text.isdigit():
        raise NachaFormatError(f"not a YYMMDD date: {text!r}")
    try:
        return date(2000 + int(text[:2]), int(text[2:4]), int(text[4:]))
    except ValueError as exc:
        raise NachaFormatError(f"not a YYMMDD date: {text!r}") from exc


def dollars_to_cents(amount) -> int:
    """Cents for a dollar amount, refusing more than two decimals. The rest of the code holds
    floats, so this is the one boundary where a float becomes an integer."""
    cents = round(float(amount) * 100)
    if abs(float(amount) * 100 - cents) > 1e-6:
        raise NachaFormatError(f"{amount!r} has more than two decimal places")
    return cents


def _alpha(value, field: Field) -> tuple[str, bool]:
    text = "" if value is None else str(value)
    if not (text.isascii() and text.isprintable()):
        raise NachaFormatError(f"{field.name} must be printable ASCII: {text!r}")
    return text[:field.width].ljust(field.width), len(text) > field.width


def _number(value, field: Field) -> str:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise NachaFormatError(f"{field.name} must be a non-negative integer, got {value!r}")
    text = str(value)
    if len(text) > field.width:
        raise NachaFormatError(f"{field.name} {value} does not fit in {field.width} digits")
    return text.rjust(field.width, "0")


def _digits(value, field: Field) -> str:
    text = "" if value is None else str(value)
    if not text.isdigit() or len(text) != field.width:
        raise NachaFormatError(f"{field.name} must be exactly {field.width} digits, got {text!r}")
    return text
