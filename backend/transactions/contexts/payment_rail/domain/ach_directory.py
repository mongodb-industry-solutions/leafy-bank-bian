"""Two simulated routing directories. Pure: stdlib only, no I/O.

Stage 3 checks the receiver's routing number against LEAFY's directory. The simulated FedACH
checks its own. A number present in Leafy's directory but absent from FedACH's is the "directory
out of date" trigger of scenario A-R1: the entry passes validation, is originated, and the
network rejects it because it cannot find the routing number.

⚠️ SIMULATED. Every number passes the 3-7-1 checksum (asserted in the tests).
"""

from __future__ import annotations

FEDACH_DIRECTORY: dict[str, str] = {
    "111222337": "FIRST SAMPLE BANK",
    "223344556": "CONTOSO TRUST",
    "102000306": "RIVERSIDE SAVINGS",
    "311400412": "LAKESHORE NATIONAL",
    "555077889": "HARBOR CREDIT UNION",
    "876543212": "LEAFY BANK",
}

# What Leafy last downloaded: everything FedACH lists, plus banks FedACH has since dropped.
STALE_ROUTING_NUMBERS: dict[str, str] = {
    "440011222": "OLD MILL BANK (MERGED)",
    "666088990": "SUMMIT SAVINGS (CLOSED)",
}
LEAFY_DIRECTORY: dict[str, str] = {**FEDACH_DIRECTORY, **STALE_ROUTING_NUMBERS}


def in_leafy_directory(routing_number: str) -> bool:
    return str(routing_number) in LEAFY_DIRECTORY


def in_fedach_directory(routing_number: str) -> bool:
    return str(routing_number) in FEDACH_DIRECTORY
