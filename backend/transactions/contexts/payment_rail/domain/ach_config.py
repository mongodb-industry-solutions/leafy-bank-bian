"""ACH origination configuration. Pure: stdlib only, no I/O.

⚠️ SIMULATED. The routing numbers are the fictional ones from Doina's Dec 3 sample file; they pass
the checksum. Window times and the same-day limit live in `ach_windows`; this module holds what
the origination job and stage 3 need around them.

`exposure_limit_cents` is the "simple originator exposure limit" the requirements list under
Payment Confirmation. The PDF gives no amount: it is a per customer, per business day total of
queued and originated ACH credits, a demo assumption kept in configuration.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class AchConfig:
    odfi_routing_number: str = "876543212"
    odfi_id: str = "87654321"                      # the routing number without its check digit
    odfi_name: str = "LEAFY BANK"
    operator_routing_number: str = "123456780"
    operator_name: str = "ACH OPERATOR"
    exposure_limit_cents: int = 500_000_000        # $5,000,000 per customer per business day
    # How long after transmission the simulated operator's entry reject notices arrive, and how
    # long after a window's settlement time its advice is due, before a missing one is "late".
    reject_notice_delay_seconds: int = 0
    advice_grace_minutes: int = 30

    @classmethod
    def from_env(cls) -> "AchConfig":
        limit = os.getenv("ACH_EXPOSURE_LIMIT_CENTS")
        return cls(exposure_limit_cents=int(limit)) if limit else cls()


DEFAULT_CONFIG = AchConfig()
