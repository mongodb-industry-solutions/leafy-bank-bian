"""The `leg` of a `settlementPositions` or `paymentExecutions` record.

A payment's own movement is the PRIMARY leg. A cover settlement (pacs.009) and a return are
further legs of the same payment, so a reader that wants "the payment's position" or "the
payment's attempt" must say PRIMARY. Records written before `leg` existed carry none and read
as PRIMARY, so the filter accepts PRIMARY or a missing `leg`. A position the backfill retired
(`SUPERSEDED-<n>`, an older duplicate left by a DELAYED retry) is none of those, so it is
invisible to every reader and kept as history.

The ledger and the payment agent keep their own copy of this predicate: the ledger must not
import transactions code.
"""

PRIMARY = "PRIMARY"
COVER = "COVER"
RETURN = "RETURN"
SUPERSEDED_PREFIX = "SUPERSEDED-"

POSITION_LEGS = (PRIMARY, COVER, RETURN)
EXECUTION_LEGS = (PRIMARY, COVER)

PRIMARY_LEG_FILTER = {"leg": {"$in": [PRIMARY, None]}}
