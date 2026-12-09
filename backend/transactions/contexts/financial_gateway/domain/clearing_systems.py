"""Settlement method and clearing system code of a wire return (pacs.004). Pure.

Wire Processing Extensions PDF: a domestic return uses settlement method `CLRG` with the clearing
system `LYX` or `FDW`; a cross-border return settles through the correspondent chain (`INDA`,
never `COVE`: pacs.009 returns are not modeled).

FEDWIRE -> FDW and LYNX -> LYX come from the PDF. CHIPS has no PDF code and is where non-urgent
domestic USD wires route today (`routing._wire`), so its value is PROVISIONAL and simulated, pending
Doina (plan-wire-returns Q2).
"""

from __future__ import annotations

from typing import Optional

from contexts.payment_rail.domain import pacs008

CLEARING_SYSTEM_CODE = {
    "FEDWIRE": "FDW",
    "LYNX": "LYX",
    "CHIPS": "CHP",  # provisional, not in the PDF
}
PROVISIONAL = frozenset({"CHIPS"})

# The network an inbound domestic wire is assumed to have arrived on when the message names none.
DEFAULT_DOMESTIC_NETWORK = "FEDWIRE"


def settlement_for(*, domestic: bool, network: Optional[str]) -> tuple[str, Optional[str]]:
    """`(SttlmMtd, ClrSys code)` for a return of a wire that was `domestic` or cross-border."""
    if not domestic:
        return pacs008.SETTLEMENT_INSTRUCTED_AGENT, None
    code = CLEARING_SYSTEM_CODE.get((network or DEFAULT_DOMESTIC_NETWORK).upper())
    return pacs008.SETTLEMENT_CLEARING, code
