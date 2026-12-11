"""ACH phase 5.4: an inbound file is stored once, with its parsed JSON."""

from datetime import datetime, timezone

import pytest

from contexts.payment_rail.adapters.simulated_fedach import SimulatedFedAch
from contexts.payment_rail.application import ach_inbound_files as inbound
from contexts.payment_rail.domain import ach_file_documents as files
from tests.test_payments_service import DEBTOR, db, service  # noqa: F401
from tests.test_simulated_fedach_returns import NOW, _noc, _return

NOW_UTC = datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc)
operator = SimulatedFedAch()


def _text(*items):
    return operator.return_file(list(items), now_et=NOW)


def test_a_return_file_is_stored_received_with_raw_and_parsed_json(service, db):
    result = inbound.store_inbound_file(service, _text(_return()), now=NOW_UTC)

    doc = result["file"]
    assert result["duplicate"] is False and result["problems"] == []
    assert doc["direction"] == "INBOUND" and doc["status"] == files.RECEIVED
    assert doc["window"] is None and doc["settlementDate"] is None
    assert doc["contents"] == {"returns": 1, "nocs": 0, "entries": 0}
    raw = db["canonicalJsonStorage"].find_one({"achFileId": doc["achFileId"]})
    assert raw["purpose"] == files.ACH_FILE_PURPOSE and raw["direction"] == "INBOUND"
    assert raw["rawText"] == _text(_return()) and raw["parsed"]["batches"]
    assert doc["rawFileRef"] == raw["paymentMessageId"]


def test_the_same_bytes_delivered_twice_are_stored_once(service, db):
    first = inbound.store_inbound_file(service, _text(_return()), now=NOW_UTC)
    second = inbound.store_inbound_file(service, _text(_return()), now=NOW_UTC)

    assert second["duplicate"] is True and second["file"]["achFileId"] == first["file"]["achFileId"]
    assert len(db["achFiles"].docs) == 1 and len(db["canonicalJsonStorage"].docs) == 1
    # still RECEIVED (never finished): handed back parsed so the caller can apply what is left
    assert second["resume"] is True and second["parsed"]["fileControl"] == first["parsed"]["fileControl"]

    db["achFiles"].docs[0]["status"] = "PROCESSED"
    third = inbound.store_inbound_file(service, _text(_return()), now=NOW_UTC)
    assert third["duplicate"] is True and third["resume"] is False and third["parsed"] is None


def test_a_noc_file_is_counted_as_nocs(service):
    result = inbound.store_inbound_file(service, operator.noc_file([_noc()], now_et=NOW))
    assert result["file"]["contents"] == {"returns": 0, "nocs": 1, "entries": 0}


def test_a_file_that_does_not_tie_out_is_stored_rejected_with_an_exception(service, db):
    lines = _text(_return(), _return(trace="876543210000002")).splitlines()
    control = next(i for i, l in enumerate(lines) if l.startswith("9") and l != "9" * 94)
    lines[control] = lines[control][:21] + "0000000001" + lines[control][31:]   # entry hash
    result = inbound.store_inbound_file(service, "\n".join(lines) + "\n", now=NOW_UTC)

    doc = result["file"]
    assert doc["status"] == files.REJECTED and result["problems"]
    exc = db["exceptions"].find_one({"category": "ACH_FILE_REJECTED"})
    assert exc["paymentId"] == doc["achFileId"]
    assert exc["subjectRef"] == {"kind": "ACH_FILE", "achFileId": doc["achFileId"]}


@pytest.mark.parametrize("text", ["", "not a nacha file\n", "5" * 94 + "\n"])
def test_text_that_is_not_a_nacha_file_is_refused_and_stores_nothing(service, db, text):
    with pytest.raises(inbound.InboundFileError):
        inbound.store_inbound_file(service, text, now=NOW_UTC)
    assert db["achFiles"].docs == [] and db["canonicalJsonStorage"].docs == []


def test_non_ascii_text_is_refused(service):
    with pytest.raises(inbound.InboundFileError, match="ASCII"):
        inbound.store_inbound_file(service, "é" * 94)
