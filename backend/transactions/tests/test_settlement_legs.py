"""Settlement and execution legs (wire foundation, step 2).

`settlementPositions` holds one PRIMARY row per payment, keyed `(paymentId, leg)`; a retry
rewrites it instead of adding a second. `paymentExecutions` records name their `leg` and
`uetr`. Nothing writes a COVER or RETURN row yet, so the readers are exercised with seeded ones.
"""

from datetime import datetime, timezone
from types import SimpleNamespace

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from contexts.payment_rail import execute
from contexts.payment_rail.domain import execution_documents as ed
from contexts.payment_settlement import settle
from data import backfill_settlement_position_leg as backfill
from shared import settlement_legs as legs
from tests.test_payments_service import FakeCollection

_NOW = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)
_LATER = datetime(2026, 12, 9, 9, 5, tzinfo=timezone.utc)


def _position(outcome="MATCHED", status="SETTLED", **extra):
    oid = ObjectId()
    return {
        "_id": oid, "settlementPositionId": f"SP-{str(oid)[-6:]}", "paymentId": "PAY-1",
        "rail": "WIRE", "model": "CORRESPONDENT", "outcome": outcome, "settlementStatus": status,
        "createdAt": _NOW, **extra,
    }


# --- the writer ---------------------------------------------------------------------

def test_the_first_settlement_run_inserts_a_primary_position():
    positions = FakeCollection()

    settle._store_primary_position(positions, _position(), "CORRESPONDENT", "MATCHED")

    [row] = positions.docs
    assert row["leg"] == legs.PRIMARY
    assert row["runCount"] == 1


def test_a_retry_rewrites_the_one_position_and_counts_the_run():
    positions = FakeCollection()
    first = _position(outcome="DELAYED", status="PENDING")
    settle._store_primary_position(positions, first, "CORRESPONDENT", "DELAYED")
    positions.docs[0]["expectedWindow"] = {"by": _LATER}      # a later flow's field

    retried = _position(outcome="MATCHED", status="SETTLED")
    returned = settle._store_primary_position(positions, retried, "CORRESPONDENT", "MATCHED")

    [row] = positions.docs
    assert returned == first["settlementPositionId"]
    assert row["_id"] == first["_id"]
    assert row["createdAt"] == first["createdAt"]
    assert row["outcome"] == "MATCHED" and row["settlementStatus"] == "SETTLED"
    assert row["runCount"] == 2
    assert row["expectedWindow"] == {"by": _LATER}


def test_a_legacy_position_without_a_leg_is_the_one_a_retry_rewrites():
    positions = FakeCollection([_position(outcome="DELAYED", status="PENDING")])

    settle._store_primary_position(positions, _position(), "CORRESPONDENT", "MATCHED")

    [row] = positions.docs
    assert row["leg"] == legs.PRIMARY and row["outcome"] == "MATCHED"


def test_a_cover_position_does_not_block_or_absorb_the_primary_insert():
    cover = _position(leg=legs.COVER)
    positions = FakeCollection([cover])

    settle._store_primary_position(positions, _position(), "CORRESPONDENT", "MATCHED")

    assert sorted(d["leg"] for d in positions.docs) == [legs.COVER, legs.PRIMARY]


def test_a_racing_insert_falls_back_to_rewriting_the_winner():
    winner = {**_position(), "leg": legs.PRIMARY, "runCount": 1}

    class Racy(FakeCollection):
        def insert_one(self, doc, *a, **kw):
            self.docs.append(winner)                 # the other writer got there first
            raise DuplicateKeyError("dup (paymentId, leg)")

    positions = Racy()
    settle._store_primary_position(positions, _position(outcome="DELAYED", status="PENDING"),
                                   "CORRESPONDENT", "DELAYED")

    [row] = positions.docs
    assert row["runCount"] == 2 and row["outcome"] == "DELAYED"


def test_the_expected_window_goes_to_the_primary_position():
    primary = {**_position(), "leg": legs.PRIMARY}
    cover = {**_position(leg=legs.COVER), "settlementStatus": "SETTLED"}
    db = {"settlementPositions": FakeCollection([cover, primary])}

    settle._stamp_expected_window(db, "PAY-1", _NOW)

    stamped = {d["leg"]: "expectedWindow" in d for d in db["settlementPositions"].docs}
    assert stamped == {legs.COVER: False, legs.PRIMARY: True}


# --- the backfill -------------------------------------------------------------------

def test_backfill_makes_the_newest_row_primary_and_retires_the_older_ones():
    oldest = _position(createdAt=_NOW)
    middle = _position(createdAt=_LATER)
    newest = _position(createdAt=datetime(2026, 12, 9, 9, 10, tzinfo=timezone.utc))

    updates = dict(backfill.plan([newest, oldest, middle]))

    assert updates[newest["_id"]] == {"leg": "PRIMARY", "runCount": 3}
    assert updates[oldest["_id"]] == {
        "leg": "SUPERSEDED-1", "supersededBy": newest["settlementPositionId"]}
    assert updates[middle["_id"]]["leg"] == "SUPERSEDED-2"


def test_backfill_gives_every_payment_its_own_primary_and_skips_rows_with_no_payment():
    a = _position(paymentId="PAY-A")
    b = _position(paymentId="PAY-B")
    net = {"_id": ObjectId(), "window": "2026-12-09"}

    updates = dict(backfill.plan([a, b, net]))

    assert set(updates) == {a["_id"], b["_id"]}
    assert all(f["leg"] == "PRIMARY" for f in updates.values())


def test_backfill_run_writes_nothing_on_a_dry_run_and_is_idempotent_when_applied():
    positions = FakeCollection([_position(createdAt=_NOW), _position(createdAt=_LATER)])
    legacy = lambda: [d for d in positions.docs if "leg" not in d]   # noqa: E731

    class Reader:
        def find(self, flt):
            if flt.get("leg") == "PRIMARY":
                return [d for d in positions.docs if d.get("leg") == "PRIMARY"]
            return legacy()

        def update_one(self, flt, update):
            return positions.update_one({"_id": flt["_id"]}, update)

    assert backfill.run(Reader(), apply=False) == 2
    assert len(legacy()) == 2

    assert backfill.run(Reader(), apply=True) == 2
    assert sorted(d["leg"] for d in positions.docs) == ["PRIMARY", "SUPERSEDED-1"]
    assert backfill.run(Reader(), apply=True) == 0


def test_backfill_retires_every_legacy_row_when_the_payment_already_has_a_primary():
    primary = _position(leg=legs.PRIMARY, createdAt=_LATER)
    legacy = _position(createdAt=_NOW)

    updates = dict(backfill.plan([legacy], {"PAY-1": primary}))

    assert updates == {legacy["_id"]: {
        "leg": "SUPERSEDED-1", "supersededBy": primary["settlementPositionId"]}}


# --- execution records ------------------------------------------------------------

_PAYMENT = {"paymentId": "PAY-1", "rail": "WIRE", "amount": 250.0, "currency": "USD",
            "uetr": "11111111-1111-4111-8111-111111111111"}


def test_an_execution_attempt_names_its_leg_uetr_and_message_format():
    doc = ed.payment_execution(payment=_PAYMENT, strategy=None, message={},
                               payment_message_id="PM-1", now=_NOW)

    assert doc["leg"] == ed.PRIMARY_LEG
    assert doc["uetr"] == _PAYMENT["uetr"]
    assert doc["messageType"] == "pacs.008"
    assert doc["messageFormat"] == ed.MESSAGE_FORMATS["pacs.008"]


def test_a_status_report_record_carries_the_payment_uetr_on_the_primary_leg():
    doc = ed.status_report_execution(
        payment=_PAYMENT, direction=ed.RECEIVED, message={}, reason_code="RC01",
        reason_text=None, message_id="MSG-1", attempt=1, now=_NOW)

    assert doc["leg"] == ed.PRIMARY_LEG and doc["uetr"] == _PAYMENT["uetr"]
    assert doc["messageFormat"] == ed.MESSAGE_FORMATS["pacs.002"]


def test_a_cover_message_does_not_advance_the_attempt_counter():
    handle = FakeCollection([
        {"paymentId": "PAY-1", "attempt": 1, "messageType": "pacs.008", "leg": "PRIMARY"},
        {"paymentId": "PAY-1", "attempt": 1, "messageType": "pacs.009", "leg": "COVER"},
        {"paymentId": "PAY-1", "attempt": 1, "messageType": "pacs.002", "leg": "PRIMARY"},
        {"paymentId": "PAY-0", "attempt": 1, "messageType": "pacs.008"},
    ])
    ctx = SimpleNamespace(payment_id="PAY-1", collections=SimpleNamespace(payment_executions=handle))

    assert execute._next_attempt(ctx) == 2
