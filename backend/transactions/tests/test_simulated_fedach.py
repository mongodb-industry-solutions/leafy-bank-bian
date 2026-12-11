import pathlib

from contexts.payment_rail.adapters import simulated_fedach as fed
from contexts.payment_rail.domain import ach_batching as b
from contexts.payment_rail.domain.nacha_writer import write
from contexts.payment_rail.ports.ach_gateway import NullAchGateway
from tests.test_ach_batching import NOW_ET, _entries, _payment

gateway = fed.SimulatedFedAch()


def _text(*payments):
    return write(b.build_file(_entries(*payments), now_et=NOW_ET, first_sequence=1)["file"])["text"]


def test_a_well_formed_file_is_acknowledged():
    ack = gateway.transmit(_text(_payment(1)), ach_file_id="ACHF-1")
    assert ack.accepted and ack.file_ref == "FEDACH-ACHF-1" and ack.simulated


def test_a_file_whose_control_totals_do_not_tie_is_rejected():
    text = _text(_payment(1), _payment(2))
    lines = text.splitlines()
    lines[2] = lines[2][:29] + "0000999999" + lines[2][39:]        # change an entry amount
    ack = gateway.transmit("\n".join(lines) + "\n", ach_file_id="ACHF-1")
    assert not ack.accepted and "validation" in ack.reason


def test_the_demo_can_ask_for_a_file_reject():
    ack = gateway.transmit(_text(_payment(1)), ach_file_id="ACHF-1", reject_reason="Test reject")
    assert (ack.accepted, ack.reason) == (False, "Test reject")


def test_an_entry_to_a_routing_number_fedach_does_not_list_gets_a_reject_notice():
    text = _text(_payment(1), _payment(2, routing="440011222"))   # in Leafy's directory only
    notices = gateway.reject_notices(text)
    assert [n.reason_code for n in notices] == [fed.ROUTING_NOT_FOUND]
    assert notices[0].trace_number.endswith("0000002") or notices[0].trace_number.endswith("0000001")
    assert len(notices) == 1


def test_no_notice_when_every_routing_number_is_known():
    assert gateway.reject_notices(_text(_payment(1), _payment(2, routing="223344556"))) == []


def _advice(outcome, **kw):
    return gateway.settlement_advice(window="SAME_DAY_2", direction="CREDIT",
                                     settlement_date="2026-12-10", expected_cents=1_000_000,
                                     rejected_cents=325_000, outcome=outcome, **kw)


def test_matched_settles_the_expected_amount_less_rejected_entries():
    assert _advice(fed.MATCHED).actual_cents == 675_000


def test_unmatched_settles_short_by_the_stated_amount():
    assert _advice(fed.UNMATCHED, short_by_cents=1_000).actual_cents == 674_000


def test_exception_settles_nothing_and_delayed_sends_no_advice():
    assert _advice(fed.EXCEPTION).actual_cents == 0
    assert _advice(fed.DELAYED) is None


def test_the_simulator_is_deterministic():
    text = _text(_payment(1), _payment(2, routing="440011222"))
    assert gateway.reject_notices(text) == gateway.reject_notices(text)
    assert _advice(fed.MATCHED) == _advice(fed.MATCHED)


def test_the_null_gateway_refuses_and_says_why():
    ack = NullAchGateway().transmit("x", ach_file_id="A")
    assert not ack.accepted and "No ACH operator gateway" in ack.reason


def test_the_adapter_does_no_io():
    source = pathlib.Path(fed.__file__).read_text()
    for banned in ("pymongo", "open(", "datetime.now", "requests", "import os"):
        assert banned not in source
