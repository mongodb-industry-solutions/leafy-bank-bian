"""The simulated operator delivers payment files to Leafy (phase 6.12): the demo's way in.

`simulate` builds a file from a named scenario or from caller entries and feeds it through
`ach_inbound_processing.receive`, the same path a raw upload takes. `retransmit` is the operator's
answer to an incomplete file (A-R3): it re-sends the COMPLETE file for an inbound file that has an
open `ACH_FILE_INCOMPLETE`.

The simulator keeps no files (`AchGateway.retransmit` is stateless), so the file to re-send is rebuilt
from what the stored file records: the scenario name is the header's reference code, the window and
settlement date are on the `achFiles` document, the creation date and time (which with the origin key
the retransmission, `ach_inbound_files._open_incomplete_original`) are on the document too, and the
originating bank id is read back from the stored batch headers (a run may have replaced it with
`originatorOdfiId`). A file built from caller `entries` has no scenario name and cannot be re-sent.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from typing import Optional

from contexts.payment_rail.adapters import ach_inbound_scenarios as scenarios
from contexts.payment_rail.application import ach_inbound_processing as processing
from contexts.payment_rail.domain import ach_file_documents as files
from contexts.payment_rail.ports.ach_gateway import AchInboundEntry
from process.exceptions import CATEGORY_ACH_FILE_INCOMPLETE, STATUS_OPEN
from shared import business_clock

_RETRANSMIT_MODIFIER = "B"


class RetransmitConflict(RuntimeError):
    """The file is not waiting for a retransmission."""


def simulate(service, *, window: str, settlement_date: str, scenario: Optional[str] = None,
             entries: Optional[list[dict]] = None, originator_odfi_id: Optional[str] = None,
             as_of: Optional[datetime] = None) -> dict:
    """Build and receive one payment file. `entries` are `AchInboundEntry` field dicts."""
    now = as_of or datetime.now(timezone.utc)
    built = _entries(scenario, entries, originator_odfi_id)
    file = service.ach_gateway.inbound_file(
        built, window=window, settlement_date=settlement_date,
        now_et=business_clock.to_et(now), scenario=scenario)
    return processing.receive(service, file.text, now=now, delivery=file.delivery)


def receive_raw(service, text: str, *, window: str, settlement_date: str,
                as_of: Optional[datetime] = None) -> dict:
    """The operator-upload path: a raw NACHA file and its envelope."""
    return processing.receive(service, text, now=as_of or datetime.now(timezone.utc),
                              delivery={"window": window, "settlementDate": settlement_date})


def retransmit(service, ach_file_id: str, *, as_of: Optional[datetime] = None) -> dict:
    """Deliver the complete file for `ach_file_id`. Raises `LookupError` (no such inbound file),
    `RetransmitConflict` (no open `ACH_FILE_INCOMPLETE` for it) or `ValueError` (not rebuildable)."""
    db = service.db
    file_doc = db[files.ACH_FILES].find_one({"achFileId": ach_file_id, "direction": files.INBOUND})
    if file_doc is None:
        raise LookupError(f"Inbound ACH file {ach_file_id} not found")
    if db["exceptions"].find_one({"paymentId": ach_file_id, "category": CATEGORY_ACH_FILE_INCOMPLETE,
                                  "status": STATUS_OPEN}) is None:
        raise RetransmitConflict(f"File {ach_file_id} has no open ACH_FILE_INCOMPLETE exception; "
                                 "there is nothing to retransmit.")
    stored = db["canonicalJsonStorage"].find_one(
        {"achFileId": ach_file_id, "purpose": files.ACH_FILE_PURPOSE}) or {}
    parsed = stored.get("parsed") or {}
    scenario = ((parsed.get("fileHeader") or {}).get("referenceCode") or "").strip()
    if scenario not in scenarios.SCENARIOS:
        raise ValueError(f"File {ach_file_id} was not built from a named scenario ({scenario or 'none'}), "
                         "so the simulator cannot rebuild the complete file.")
    banks = {b["header"]["odfiIdentification"] for b in parsed.get("batches", [])}
    entries = [replace(e, originator_odfi_id=next(iter(banks))) if len(banks) == 1 else e
               for e in scenarios.SCENARIOS[scenario]()]
    now = as_of or datetime.now(timezone.utc)
    whole = service.ach_gateway.retransmit(
        entries, window=file_doc["window"], settlement_date=file_doc["settlementDate"],
        now_et=_creation_time(file_doc), file_id_modifier=_RETRANSMIT_MODIFIER, scenario=scenario)
    return processing.receive(service, whole.text, now=now, delivery=whole.delivery)


def _entries(scenario: Optional[str], entries: Optional[list[dict]],
             originator_odfi_id: Optional[str]) -> list[AchInboundEntry]:
    if bool(scenario) == bool(entries):
        raise ValueError("Give exactly one of scenario and entries.")
    if scenario is not None and scenario not in scenarios.SCENARIOS:
        raise ValueError(f"Unknown scenario {scenario!r}; use one of {sorted(scenarios.SCENARIOS)}.")
    built = scenarios.SCENARIOS[scenario]() if scenario else [AchInboundEntry(**e) for e in entries]
    if originator_odfi_id:
        built = [replace(e, originator_odfi_id=originator_odfi_id) for e in built]
    return built


def _creation_time(file_doc: dict) -> datetime:
    """The Eastern wall-clock the file header was written at (`yymmdd` and `HHMM`)."""
    stamp = datetime.strptime(f"{file_doc['fileCreationDate']}{file_doc['fileCreationTime']}",
                              "%y%m%d%H%M")
    return stamp.replace(tzinfo=business_clock.ET)
