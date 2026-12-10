"""Unit tests for the stage-1 rail initiation envelopes (`initiation_envelope.py`).

Pure — no database, no fakes. The gate this file exists for: for every rail in the
spec's enum, exactly ONE envelope is populated and the other two are all-null. That
invariant is what lets consumers discriminate on `rail` alone (R4).

The five rails are the spec's `rail` enum verbatim. CARD and RTP have no envelope of
their own, so they must produce three null ones — a regression there would silently
put wire fields on a card payment.
"""

import json
import pathlib

import pytest
from bson import ObjectId

from contexts.payment_order_initiation.domain import initiation_envelope as env

OID = ObjectId("661a4e0583b3a4567890abcd")
RAILS = ["INTERNAL", "WIRE", "ACH", "CARD", "RTP"]
ENVELOPE_FOR_RAIL = {"WIRE": "wireDetails", "ACH": "achDetails", "INTERNAL": "internalDetails"}

_SPEC = pathlib.Path(__file__).resolve().parents[4] / "doinas-research" / "propose_payments.json"


def _all_null(block):
    return all(v is None for v in block.values())


# --- the gate -----------------------------------------------------------------

@pytest.mark.parametrize("rail", RAILS)
def test_exactly_one_envelope_populated(rail):
    out = env.build_envelopes(
        rail=rail,
        payment_oid=OID,
        debtor_bank_country="US",
        creditor_bank_country="US",
    )
    assert set(out) == {"wireDetails", "achDetails", "internalDetails"}

    populated = ENVELOPE_FOR_RAIL.get(rail)
    for name, block in out.items():
        if name == populated:
            assert not _all_null(block), f"{name} should be populated for rail={rail}"
        else:
            assert _all_null(block), f"{name} must be all-null for rail={rail}"


@pytest.mark.parametrize("rail", ["CARD", "RTP"])
def test_rails_without_an_envelope_get_three_null_ones(rail):
    out = env.build_envelopes(rail=rail, payment_oid=OID)
    assert all(_all_null(b) for b in out.values())


# `achDetails` fields the code writes that the spec does not declare yet (ACH phase 3). They
# move into the spec in the single bump after ACH is deployed (decision 7, plan-ach-lifecycle).
_ACH_FIELDS_NOT_IN_SPEC = {
    "transactionCode", "companyId", "companyName", "entryDescription", "sameDay",
    "effectiveEntryDate", "receiver", "addenda", "traceNumber", "authorizationRef",
}


@pytest.mark.parametrize("rail", RAILS)
def test_envelope_keys_match_the_spec(rail):
    """Every key the builder emits must exist in the spec, and none may be missing —
    the enum-drift prevention rule applied to object shape (defect 2026-04-28)."""
    spec = json.loads(_SPEC.read_text())
    props = spec["collections"]["payments"]["validator"]["$and"][0]["$jsonSchema"]["properties"]
    out = env.build_envelopes(rail=rail, payment_oid=OID)
    for name, block in out.items():
        expected = set(props[name]["properties"])
        if name == "achDetails":
            expected |= _ACH_FIELDS_NOT_IN_SPEC
        assert set(block) == expected, f"{name} shape drifted from spec"


# --- wire ---------------------------------------------------------------------

def test_wire_constants_and_derived_ref():
    w = env.build_envelopes(rail="WIRE", payment_oid=OID)["wireDetails"]
    assert w["messageDefinitionIdentifier"] == "pain.001.001.09"
    assert w["paymentMethod"] == "TRF"
    assert w["paymentInformationId"] == "PMTINF-7890abcd"


@pytest.mark.parametrize(
    "debtor_country,creditor_country,expected",
    [("US", "US", "DOMESTIC"), ("US", "GB", "INTERNATIONAL"), ("US", None, None), (None, None, None)],
)
def test_wire_type_derivation(debtor_country, creditor_country, expected):
    assert env.derive_wire_type(debtor_country, creditor_country) == expected


def test_supplied_wire_type_wins_over_derivation():
    w = env.build_wire_details(
        payment_oid=OID,
        debtor_bank_country="US",
        creditor_bank_country="US",
        supplied={"wireType": "INTERNATIONAL"},
    )
    assert w["wireType"] == "INTERNATIONAL"


def test_wire_routing_fields_are_null_at_initiation():
    """`network` and localInstrument.code are stage-4 routing decisions."""
    w = env.build_wire_details(payment_oid=OID, supplied={"paymentTypeInformation": {}})
    assert w["network"] is None
    assert w["paymentTypeInformation"]["localInstrument"]["code"] is None


def test_wire_parties_normalise_to_the_two_field_shape():
    w = env.build_wire_details(
        payment_oid=OID, supplied={"ultimateCreditor": {"name": "Acme Holdings"}}
    )
    assert w["ultimateCreditor"] == {"name": "Acme Holdings", "identification": None}
    assert w["ultimateDebtor"] == {"name": None, "identification": None}


# --- ach ----------------------------------------------------------------------

def test_ach_with_nothing_supplied_defaults_to_a_ppd_credit_with_no_derived_fields():
    ach = env.build_ach_details()
    assert (ach["secCode"], ach["direction"]) == ("PPD", "CREDIT")
    assert ach["transactionCode"] is None and ach["receiver"] is None
    assert ach["traceNumber"] is None and ach["sameDay"] is False


def test_ach_supplied_sec_code_wins():
    assert env.build_ach_details(supplied={"secCode": "CCD"})["secCode"] == "CCD"


@pytest.mark.parametrize("receiver_type, sec", [("CONSUMER", "PPD"), ("BUSINESS", "CCD")])
def test_ach_sec_code_is_derived_from_the_receiver_type(receiver_type, sec):
    ach = env.build_ach_details(supplied={"receiver": {"receiverType": receiver_type}})
    assert ach["secCode"] == sec


@pytest.mark.parametrize("account_type, direction, code", [
    ("CHECKING", "CREDIT", "22"), ("CHECKING", "DEBIT", "27"),
    ("SAVINGS", "CREDIT", "32"), ("SAVINGS", "DEBIT", "37"),
])
def test_ach_transaction_code_is_derived_from_account_type_and_direction(
        account_type, direction, code):
    ach = env.build_ach_details(
        supplied={"direction": direction, "receiver": {"accountType": account_type}})
    assert ach["transactionCode"] == code


def test_ach_effective_date_falls_back_to_the_requested_execution_date():
    assert env.build_ach_details(requested_execution_date="2026-12-11")[
        "effectiveEntryDate"] == "2026-12-11"
    assert env.build_ach_details(
        supplied={"effectiveEntryDate": "2026-12-14"}, requested_execution_date="2026-12-11"
    )["effectiveEntryDate"] == "2026-12-14"


def test_ach_receiver_keeps_only_the_known_fields():
    ach = env.build_ach_details(supplied={"receiver": {
        "routingNumber": "123456780", "accountNumber": "1", "accountType": "CHECKING",
        "receiverType": "CONSUMER", "name": "A", "individualId": None, "other": "x"}})
    assert set(ach["receiver"]) == {"routingNumber", "accountNumber", "accountType",
                                    "receiverType", "name", "individualId"}


def test_ach_trace_number_is_never_taken_from_the_caller():
    assert env.build_ach_details(supplied={"traceNumber": "876543210000001"})["traceNumber"] is None


# --- internal -----------------------------------------------------------------

@pytest.mark.parametrize("is_own_account,expected", [(True, "OWN_ACCOUNT"), (False, "THIRD_PARTY")])
def test_internal_transfer_type_from_shared_customer(is_own_account, expected):
    out = env.build_internal_details(is_own_account=is_own_account)
    assert out["transferType"] == expected


def test_internal_posting_reference_is_never_set_at_initiation():
    """FK into ledgerEvents — written asynchronously by the ledger service."""
    out = env.build_internal_details(is_own_account=True, supplied={"transferType": "THIRD_PARTY"})
    assert out["postingReference"] is None
    assert out["transferType"] == "THIRD_PARTY"


# --- ach request body ---------------------------------------------------------

@pytest.mark.parametrize("body, ok", [
    ({"secCode": "PPD"}, True), ({"secCode": "CCD"}, True),
    ({"secCode": "WEB"}, False), ({"secCode": "TEL"}, False),
    ({"transactionCode": "22"}, False), ({"traceNumber": "876543210000001"}, False),
    ({"receiver": {"routingNumber": "12345678"}}, False),
])
def test_the_ach_request_body_accepts_only_ppd_ccd_and_no_derived_fields(body, ok):
    from api_models import AchDetailsBody
    if ok:
        AchDetailsBody(**body)
    else:
        with pytest.raises(Exception):
            AchDetailsBody(**body)
