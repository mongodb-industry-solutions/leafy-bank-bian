"""The `leg` of a `settlementPositions` record, as the ledger reads it.

A payment's own movement is the PRIMARY leg; a cover settlement and a return are further legs
of the same payment. Records written before `leg` existed carry none and read as PRIMARY, so
the filter accepts PRIMARY or a missing `leg`. A position the backfill retired
(`SUPERSEDED-<n>`) is neither, so it is invisible to every reader.

Mirrors `transactions/shared/settlement_legs.py`; the ledger must not import that service.
"""

PRIMARY = "PRIMARY"
COVER = "COVER"
RETURN = "RETURN"

PRIMARY_LEG_FILTER = {"leg": {"$in": [PRIMARY, None]}}
