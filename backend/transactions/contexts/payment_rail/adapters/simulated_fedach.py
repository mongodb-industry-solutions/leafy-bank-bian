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
"""

from __future__ import annotations

from typing import Optional

from contexts.payment_rail.domain import ach_directory
from contexts.payment_rail.domain.nacha_parser import parse
from contexts.payment_rail.ports.ach_gateway import (
    AchFileAck, AchRejectNotice, AchSettlementAdvice,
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
