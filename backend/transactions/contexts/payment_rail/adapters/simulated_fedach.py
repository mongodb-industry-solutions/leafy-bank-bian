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
* `return_file`, `noc_file`: the receiving bank's side. NACHA text built with `nacha_writer`: one
  return entry (addenda 99) or zero-dollar NOC entry (addenda 98) per item, batched by SEC code,
  company and receiving bank, from the operator to Leafy. The caller supplies each item's
  original-entry details; an item may name a trace number Leafy never issued (the orphan return).
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from contexts.payment_rail.domain import ach_config, ach_directory, ach_return_reasons
from contexts.payment_rail.domain import nacha_records as rec
from contexts.payment_rail.domain.ach_validation import build_trace_number
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.domain.nacha_writer import write
from contexts.payment_rail.ports.ach_gateway import (
    AchFileAck, AchNocItem, AchRejectNotice, AchReturnItem, AchSettlementAdvice,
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
        return _build_file(items, now_et, _return_addenda, _return_amount, "RETURN")

    def noc_file(self, items: list[AchNocItem], *, now_et: datetime) -> str:
        return _build_file(items, now_et, _noc_addenda, lambda _: 0, "NOC")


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


def _build_file(items, now_et: datetime, addenda_for, amount_for, description: str) -> str:
    if not items:
        raise ValueError("a return or NOC file needs at least one item")
    config = ach_config.DEFAULT_CONFIG
    groups: dict[tuple, list] = {}
    for item in items:
        rdfi_id = str(item.receiving_routing_number)[:8]
        groups.setdefault((item.sec_code, item.company_id, rdfi_id), []).append(item)
    sequence: dict[str, int] = {}
    batches = []
    for number, key in enumerate(sorted(groups), start=1):
        sec, company_id, rdfi_id = key
        entries = []
        for item in groups[key]:
            sequence[rdfi_id] = sequence.get(rdfi_id, 0) + 1
            entries.append({
                "transactionCode": rec.RETURN_CODE_FOR[str(item.original_transaction_code)],
                "receivingDfiId": config.odfi_id, "checkDigit": config.odfi_routing_number[8],
                "dfiAccountNumber": item.account_number, "amountCents": amount_for(item),
                "individualIdNumber": item.individual_id, "individualName": item.individual_name,
                "traceNumber": build_trace_number(rdfi_id, sequence[rdfi_id]),
                "addenda": [addenda_for(item, rdfi_id)],
            })
        batches.append({"header": {
            "companyName": groups[key][0].company_name, "companyIdentification": company_id,
            "standardEntryClass": sec, "companyEntryDescription": description,
            "effectiveEntryDate": now_et.strftime("%y%m%d"), "odfiIdentification": rdfi_id,
            "batchNumber": number,
        }, "entries": entries})
    return write({
        "fileHeader": {
            "immediateDestination": config.odfi_routing_number,
            "immediateOrigin": config.operator_routing_number,
            "fileCreationDate": now_et.strftime("%y%m%d"),
            "fileCreationTime": now_et.strftime("%H%M"),
            "immediateDestinationName": config.odfi_name,
            "immediateOriginName": config.operator_name,
        },
        "batches": batches,
    })["text"]
