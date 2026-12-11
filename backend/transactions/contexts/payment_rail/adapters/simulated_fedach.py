"""A simulated FedACH. Deterministic, offline, stateless, and labelled as simulated.

*"There is no live FedACH or bank connection. A simulator produces operator acknowledgments,
reject notices, settlement advices per window"* (Dec 3 requirements). Everything is derived from
the file text or the arguments, so the same file always gets the same answers.

* `transmit`: parses the file itself and acknowledges it, or rejects it when a structure or
  control total does not tie, or when the demo asked for a file reject.
* `reject_notices`: one notice per entry whose receiving bank is not in FedACH's directory.
  Leafy's own directory may be out of date (`ach_directory`), which is scenario A-R1's trigger.
* `settlement_advice`: the operator settles the expected amount less rejected entries.
  MATCHED settles exactly that. UNMATCHED settles `short_by_cents` less. EXCEPTION settles
  nothing. DELAYED sends no advice yet (scenario A-TL).
* `inbound_file`, `inbound_advice`, `retransmit`: payment files the operator delivers to Leafy
  (it is the RDFI), the advice for the window, and the complete file again after a damaged one.
* `rdfi_return_file`, `rdfi_noc_file`: Leafy as the RDFI sends a return or a NOC. Same builder as
  the next item with the sender and receiver swapped, so Leafy is the origin and the batch's ODFI.
* `return_file`, `noc_file`: the receiving bank's side. NACHA text built with `nacha_writer`: one
  return entry (addenda 99) or zero-dollar NOC entry (addenda 98) per item, batched by SEC code,
  company and receiving bank, from the operator to Leafy. The caller supplies each item's
  original-entry details; an item may name a trace number Leafy never issued (the orphan return).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Optional

from contexts.payment_rail.domain import (
    ach_config, ach_directory, ach_return_reasons, ach_validation)
from contexts.payment_rail.domain import nacha_records as rec
from contexts.payment_rail.domain.ach_validation import build_trace_number
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.domain.nacha_writer import write
from contexts.payment_rail.ports.ach_gateway import (
    AchFileAck, AchInboundEntry, AchInboundFile, AchNocItem, AchRejectNotice, AchReturnItem,
    AchSettlementAdvice,
)

MATCHED, DELAYED, UNMATCHED, EXCEPTION = "MATCHED", "DELAYED", "UNMATCHED", "EXCEPTION"
OUTCOMES = (MATCHED, DELAYED, UNMATCHED, EXCEPTION)

ROUTING_NOT_FOUND = "NOROUTE"
_ROUTING_NOT_FOUND_TEXT = ("Receiving DFI routing number not found in the FedACH directory "
                           "(SIMULATED operator reject, not a NACHA return code).")


class SimulatedFedAch:
    def transmit(self, text: str, *, ach_file_id: str,
                 reject_reason: Optional[str] = None) -> AchFileAck:
        if reject_reason:
            return AchFileAck(accepted=False, reason=reject_reason)
        parsed = parse(text)
        problems = [*parsed["structuralErrors"], *parsed["controlDiscrepancies"],
                    *parsed["malformed"]]
        if problems:
            return AchFileAck(accepted=False,
                              reason=f"File failed operator validation: {len(problems)} problem(s).")
        return AchFileAck(accepted=True, file_ref=f"FEDACH-{ach_file_id}")

    def reject_notices(self, text: str) -> list[AchRejectNotice]:
        notices = []
        for batch in parse(text)["batches"]:
            for entry in batch["entries"]:
                routing = f"{entry['receivingDfiId']}{entry['checkDigit']}"
                if not ach_directory.in_fedach_directory(routing):
                    notices.append(AchRejectNotice(
                        trace_number=entry["traceNumber"], reason_code=ROUTING_NOT_FOUND,
                        reason_text=_ROUTING_NOT_FOUND_TEXT))
        return notices

    def settlement_advice(self, *, window: str, direction: str, settlement_date: str,
                          expected_cents: int, rejected_cents: int, outcome: str,
                          short_by_cents: int = 0) -> Optional[AchSettlementAdvice]:
        if outcome not in OUTCOMES:
            raise ValueError(f"unknown settlement outcome {outcome!r}")
        if outcome == DELAYED:
            return None
        settled = expected_cents - rejected_cents
        actual = {MATCHED: settled, UNMATCHED: settled - short_by_cents, EXCEPTION: 0}[outcome]
        return AchSettlementAdvice(
            advice_ref=f"ADV-{window}-{direction}-{settlement_date}", window=window,
            direction=direction, settlement_date=settlement_date,
            actual_cents=max(actual, 0), outcome=outcome)


    def return_file(self, items: list[AchReturnItem], *, now_et: datetime) -> str:
        return _build_return_file(items, now_et, _return_addenda, _return_amount, "RETURN")["text"]

    def noc_file(self, items: list[AchNocItem], *, now_et: datetime) -> str:
        return _build_return_file(items, now_et, _noc_addenda, lambda _: 0, "NOC")["text"]

    def rdfi_return_file(self, items: list[AchReturnItem], *, now_et: datetime,
                         first_sequence: int = 1) -> dict:
        """The return file Leafy sends as the RDFI (writer result: text, parsed, truncations)."""
        return rdfi_return_file(items, now_et=now_et, first_sequence=first_sequence)

    def rdfi_noc_file(self, items: list[AchNocItem], *, now_et: datetime,
                      first_sequence: int = 1) -> dict:
        """The NOC file Leafy sends as the RDFI (writer result: text, parsed, truncations)."""
        return rdfi_noc_file(items, now_et=now_et, first_sequence=first_sequence)

    def inbound_file(self, entries: list[AchInboundEntry], *, window: str, settlement_date: str,
                     now_et: datetime, file_id_modifier: str = "A",
                     scenario: Optional[str] = None) -> AchInboundFile:
        """A payment file from the operator to Leafy. The control record counts every intended
        entry, so a `malformed` one leaves the gap scenario A-R3 describes."""
        return _inbound_file(entries, window, settlement_date, now_et, file_id_modifier, scenario)

    def inbound_advice(self, *, window: str, direction: str, settlement_date: str,
                       expected_cents: int, outcome: str,
                       short_by_cents: int = 0) -> Optional[AchSettlementAdvice]:
        advice = self.settlement_advice(
            window=window, direction=direction, settlement_date=settlement_date,
            expected_cents=expected_cents, rejected_cents=0, outcome=outcome,
            short_by_cents=short_by_cents)
        return advice and replace(
            advice, advice_ref=f"ADV-IN-{window}-{direction}-{settlement_date}")

    def retransmit(self, entries: list[AchInboundEntry], *, window: str, settlement_date: str,
                   now_et: datetime, file_id_modifier: str = "B",
                   scenario: Optional[str] = None) -> AchInboundFile:
        """The complete file again. The simulator keeps no files, so the caller passes the
        intended entries and the original `now_et`: the header creation date and time (with the
        origin, the file's key) stay, the modifier changes, and no entry is damaged."""
        whole = [replace(entry, malformed=False) for entry in entries]
        return _inbound_file(whole, window, settlement_date, now_et, file_id_modifier, scenario)


def _operator_party() -> tuple[str, str]:
    config = ach_config.DEFAULT_CONFIG
    return config.operator_routing_number, config.operator_name


def _leafy_party() -> tuple[str, str]:
    return ach_config.DEFAULT_CONFIG.odfi_routing_number, ach_config.DEFAULT_CONFIG.odfi_name


def build_file(origin: tuple[str, str], destination: tuple[str, str], batches: list[dict],
               now_et: datetime, *, file_id_modifier: str = "A", reference_code: str = "") -> dict:
    """Write `batches` as a file from `origin` to `destination`, each a (routing number, name).
    Nothing here assumes Leafy is the sender or the receiver. Returns the writer's result."""
    return write({
        "fileHeader": {
            "immediateDestination": destination[0], "immediateOrigin": origin[0],
            "fileCreationDate": now_et.strftime("%y%m%d"),
            "fileCreationTime": now_et.strftime("%H%M"),
            "immediateDestinationName": destination[1], "immediateOriginName": origin[1],
            "fileIdModifier": file_id_modifier, "referenceCode": reference_code,
        },
        "batches": batches,
    })


def _return_amount(item: AchReturnItem) -> int:
    return item.amount_cents


def _return_addenda(item: AchReturnItem, rdfi_id: str) -> dict:
    return {"addendaTypeCode": rec.ADDENDA_TYPE_RETURN, "returnReasonCode": item.return_code,
            "originalTraceNumber": item.original_trace_number, "originalReceivingDfiId": rdfi_id,
            "addendaInformation": ach_return_reasons.return_text(item.return_code) or ""}


def _noc_addenda(item: AchNocItem, rdfi_id: str) -> dict:
    return {"addendaTypeCode": rec.ADDENDA_TYPE_NOC, "changeCode": item.change_code,
            "originalTraceNumber": item.original_trace_number, "originalReceivingDfiId": rdfi_id,
            "correctedData": ach_return_reasons.format_corrected_data(
                item.change_code, item.corrected)}


def _build_return_file(items, now_et: datetime, addenda_for, amount_for, description: str,
                       *, leafy_sends: bool = False, first_sequence: int = 1) -> dict:
    """Return or NOC entries batched by SEC code, company and the other bank.

    The sender of a return is the RDFI of the original entry, and it is the batch's ODFI. By
    default the operator speaks for the receiving bank and the entry goes back to Leafy. With
    `leafy_sends` Leafy is that RDFI and the entry goes to the bank that originated the original
    (the first 8 digits of the original trace number); the file runs Leafy to operator."""
    if not items:
        raise ValueError("a return or NOC file needs at least one item")
    config = ach_config.DEFAULT_CONFIG
    groups: dict[tuple, list] = {}
    for item in items:
        other_id = (item.original_trace_number if leafy_sends
                    else str(item.receiving_routing_number))[:8]
        groups.setdefault((item.sec_code, item.company_id, other_id), []).append(item)
    sequence: dict[str, int] = {}
    batches = []
    for number, key in enumerate(sorted(groups), start=1):
        sec, company_id, other_id = key
        sender_id, receiver_id = (config.odfi_id, other_id) if leafy_sends else (
            other_id, config.odfi_id)
        entries = []
        for item in groups[key]:
            sequence[sender_id] = sequence.get(sender_id, first_sequence - 1) + 1
            entries.append({
                "transactionCode": rec.RETURN_CODE_FOR[str(item.original_transaction_code)],
                "receivingDfiId": receiver_id,
                "checkDigit": ach_validation.routing_check_digit(receiver_id),
                "dfiAccountNumber": item.account_number, "amountCents": amount_for(item),
                "individualIdNumber": item.individual_id, "individualName": item.individual_name,
                "traceNumber": build_trace_number(sender_id, sequence[sender_id]),
                "addenda": [addenda_for(item, sender_id)],
            })
        batches.append({"header": {
            "companyName": groups[key][0].company_name, "companyIdentification": company_id,
            "standardEntryClass": sec, "companyEntryDescription": description,
            "effectiveEntryDate": now_et.strftime("%y%m%d"), "odfiIdentification": sender_id,
            "batchNumber": number,
        }, "entries": entries})
    origin, destination = ((_leafy_party(), _operator_party()) if leafy_sends
                           else (_operator_party(), _leafy_party()))
    return build_file(origin, destination, batches, now_et)


def rdfi_return_file(items: list[AchReturnItem], *, now_et: datetime,
                     first_sequence: int = 1) -> dict:
    """A return file Leafy sends as the RDFI (writer result: text, parsed, truncations). Each
    item names the original entry by its trace number; `receiving_routing_number` is not read.
    `first_sequence` starts the trace numbers under Leafy's id, which the caller reserves."""
    return _build_return_file(items, now_et, _rdfi_return_addenda, _return_amount, "RETURN",
                              leafy_sends=True, first_sequence=first_sequence)


def rdfi_noc_file(items: list[AchNocItem], *, now_et: datetime, first_sequence: int = 1) -> dict:
    """A NOC file Leafy sends as the RDFI (C05 only), shaped like `rdfi_return_file`."""
    return _build_return_file(items, now_et, _rdfi_noc_addenda, lambda _: 0, "NOC",
                              leafy_sends=True, first_sequence=first_sequence)


def _rdfi_return_addenda(item: AchReturnItem, rdfi_id: str) -> dict:
    return {**_return_addenda(item, rdfi_id),
            "addendaInformation": ach_return_reasons.rdfi_return_text(item.return_code)}


def _rdfi_noc_addenda(item: AchNocItem, rdfi_id: str) -> dict:
    return {**_noc_addenda(item, rdfi_id),
            "correctedData": ach_return_reasons.rdfi_noc_corrected_data(
                item.change_code, item.corrected)}


def _inbound_file(entries: list[AchInboundEntry], window: str, settlement_date: str,
                  now_et: datetime, file_id_modifier: str,
                  scenario: Optional[str]) -> AchInboundFile:
    """Trace numbers run from 1 per originating bank in input order, so the same entries always
    get the same traces, whichever file carries them."""
    if not entries:
        raise ValueError("an inbound file needs at least one entry")
    config = ach_config.DEFAULT_CONFIG
    sequence: dict[str, int] = {}
    groups: dict[tuple, list] = {}
    damaged: set[str] = set()
    for entry in entries:
        odfi_id = entry.originator_odfi_id
        sequence[odfi_id] = sequence.get(odfi_id, 0) + 1
        trace = build_trace_number(odfi_id, sequence[odfi_id])
        if entry.malformed:
            damaged.add(trace)
        key = (odfi_id, entry.sec_code, entry.company_id, entry.description)
        groups.setdefault(key, []).append((entry, trace))
    batches = []
    for number, key in enumerate(sorted(groups), start=1):
        odfi_id, sec, company_id, description = key
        batches.append({"header": {
            "companyName": groups[key][0][0].company_name, "companyIdentification": company_id,
            "standardEntryClass": sec, "companyEntryDescription": description,
            "effectiveEntryDate": now_et.strftime("%y%m%d"), "odfiIdentification": odfi_id,
            "batchNumber": number,
        }, "entries": [{
            "transactionCode": entry.transaction_code, "receivingDfiId": config.odfi_id,
            "checkDigit": ach_validation.routing_check_digit(config.odfi_id),
            "dfiAccountNumber": entry.account_number, "amountCents": entry.amount_cents,
            "individualIdNumber": entry.individual_id, "individualName": entry.individual_name,
            "traceNumber": trace,
        } for entry, trace in groups[key]]})
    text = build_file(_operator_party(), _leafy_party(), batches, now_et,
                      file_id_modifier=file_id_modifier, reference_code=scenario or "")["text"]
    return AchInboundFile(text=_damage(text, damaged),
                          delivery={"window": window, "settlementDate": settlement_date})


def _damage(text: str, traces: set[str]) -> str:
    """Put a letter in the check digit of each named entry record. The record keeps its length,
    so the parser holds it out as malformed with its transaction code, receiving bank and amount
    still readable, while the control record (written before this) still counts it."""
    if not traces:
        return text
    lines = text.split("\n")
    for index, line in enumerate(lines):
        if line[:1] == rec.ENTRY_DETAIL and line[-15:] in traces:
            lines[index] = line[:11] + "X" + line[12:]
    return "\n".join(lines)
