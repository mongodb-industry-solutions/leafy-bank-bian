"""The `settlementMethod` of a wire, as the ledger reads it: SERIAL (default) or COVER.

A COVER wire settles twice on `settlementPositions`: a COVER leg (the pacs.009 funds) before the
PRIMARY leg (the beneficiary credit). A payment with no method reads as SERIAL.

Mirrors `transactions/shared/settlement_method.py`; the ledger must not import that service.
"""

SERIAL = "SERIAL"
COVER = "COVER"


def of(payment: dict) -> str:
    return (payment or {}).get("settlementMethod") or SERIAL
