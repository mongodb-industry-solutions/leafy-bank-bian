"""The `settlementMethod` of a wire: how the interbank funds reach the beneficiary bank.

SERIAL is one pacs.008 passed bank to bank along the route. COVER splits it in two: a pacs.008
sent direct to the beneficiary bank carrying the customer instruction (`SttlmMtd` COVE), and a
pacs.009 COV through the correspondent chain carrying the funds. Both carry the payment's UETR.

Only a WIRE carries a method; every other rail stores None. A payment written before the field
existed has none and reads as SERIAL.

The ledger keeps its own copy of these values: it must not import transactions code.
"""

SERIAL = "SERIAL"
COVER = "COVER"
METHODS = (SERIAL, COVER)


def of(payment: dict) -> str:
    """The payment's method, SERIAL when it carries none (legacy documents, non-wires)."""
    return (payment or {}).get("settlementMethod") or SERIAL
