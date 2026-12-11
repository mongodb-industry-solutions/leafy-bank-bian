"""ACH phase 6.6: the RDFI decision table (`ach_rdfi_decision.decide`), one test per row.

Pure: entries, receivers and screening results are built by hand, with the field names the parser
and `resolve_receiver` produce.
"""

from datetime import date, datetime, timezone

import pytest

from contexts.payment_rail.application import ach_rdfi_decision as rdfi

NOW = datetime(2026, 12, 15, 14, 30, tzinfo=timezone.utc)
SETTLES = date(2026, 12, 15)                       # a Tuesday; the next banking day is the 16th
LEAFY = "87654321"


def entry(**over):
    return {"receivingDfiId": LEAFY, "traceNumber": "111222330000001", "transactionCode": "22",
            "amountCents": 125_000, "dfiAccountNumber": "716974731", **over}


def receiver(*, status="ACTIVE", available=1_000.0, account_type="CHECKING", customer_type="INDIVIDUAL",
             restrictions=None):
    return {"account": {"accountId": "ACC-1", "status": status, "restrictions": restrictions or [],
                        "balance": {"available": available}},
            "customer": {"type": customer_type}, "accountType": account_type}


def decide(entry_=None, receiver_=None, *, sec="PPD", screening=(), pending=(), same_day=True, **over):
    return rdfi.decide(
        entry=entry_ or entry(), sec_code=sec, receiver=receiver_, screening=list(screening),
        settlement_date=SETTLES, same_day=same_day, pending_credits=list(pending), now=NOW, **over)


def names(result):
    return [(c["name"], c["result"]) for c in result["checks"]]


# --- one test per row ------------------------------------------------------------------------

def test_row_1_a_wrong_rdfi_is_held_with_no_return_code():
    result = decide(entry(receivingDfiId="12345678"), receiver())
    assert (result["outcome"], result["cause"]) == ("HOLD", "WRONG_RDFI")
    assert result["proposedReturnCode"] is None and result["returnDeadline"] is None


def test_row_2_an_entry_with_leafys_own_trace_prefix_is_an_on_us_hold():
    result = decide(entry(traceNumber=f"{LEAFY}0000009"), receiver())
    assert (result["outcome"], result["cause"]) == ("HOLD", "ON_US_ENTRY")


@pytest.mark.parametrize("code, sec", [("23", "PPD"), ("24", "PPD"), ("28", "CCD"), ("29", "CCD"),
                                       ("33", "PPD"), ("34", "PPD"), ("38", "CCD"), ("39", "CCD"),
                                       ("22", "WEB"), ("27", "CTX"), ("21", "PPD")])
def test_row_3_a_prenote_a_non_posting_code_or_another_sec_is_unsupported(code, sec):
    result = decide(entry(transactionCode=code), receiver(), sec=sec)
    assert (result["outcome"], result["cause"]) == ("HOLD", "UNSUPPORTED_ENTRY")


def test_row_4_no_account_is_unable_to_apply_with_a_proposed_r03():
    result = decide(entry(), None)
    assert (result["outcome"], result["cause"]) == ("HOLD", "NO_ACCOUNT")
    assert result["proposedReturnCode"] == "R03" and result["returnDeadline"] == "2026-12-16"
    assert names(result) == [("ach_account_resolved", "FAIL")]


def test_row_5_a_closed_account_proposes_r02():
    result = decide(entry(), receiver(status="CLOSED"))
    assert (result["outcome"], result["cause"]) == ("RETURN_PROPOSED", "ACCOUNT_CLOSED")
    assert result["proposedReturnCode"] == "R02"


@pytest.mark.parametrize("status", ["DORMANT", "FROZEN"])
def test_row_6_a_dormant_or_frozen_account_is_held_with_a_proposed_r16(status):
    result = decide(entry(), receiver(status=status))
    assert (result["outcome"], result["cause"]) == ("HOLD", "ACCOUNT_RESTRICTED")
    assert result["proposedReturnCode"] == "R16"


def test_row_6_a_blocking_restriction_on_the_entrys_side_holds_it():
    debit_block = [{"type": "DEBIT_BLOCK", "reason": "court order", "expiresAt": "2027-01-01"}]
    assert decide(entry(transactionCode="27"), receiver(restrictions=debit_block))["cause"] == \
        "ACCOUNT_RESTRICTED"
    assert decide(entry(transactionCode="22"), receiver(restrictions=debit_block))["outcome"] == "QUEUE"
    credit_block = [{"type": "CREDIT_BLOCK"}]
    held = decide(entry(transactionCode="22"), receiver(restrictions=credit_block))
    assert held["cause"] == "ACCOUNT_RESTRICTED"
    assert held["evidence"]["restrictions"][0]["type"] == "CREDIT_BLOCK"


@pytest.mark.parametrize("kind", ["FULL_BLOCK", "LEGAL_HOLD"])
def test_row_6_a_full_block_or_legal_hold_blocks_both_sides(kind):
    for code in ("22", "27"):
        assert decide(entry(transactionCode=code),
                      receiver(restrictions=[{"type": kind}]))["cause"] == "ACCOUNT_RESTRICTED"


def test_row_6_an_expired_restriction_does_not_block():
    lapsed = [{"type": "FULL_BLOCK", "expiresAt": "2026-12-14"}]
    assert decide(entry(), receiver(restrictions=lapsed))["outcome"] == "QUEUE"
    live = [{"type": "FULL_BLOCK", "expiresAt": "2026-12-16"}]
    assert decide(entry(), receiver(restrictions=live))["cause"] == "ACCOUNT_RESTRICTED"


def test_row_7_a_sanctions_hit_on_the_company_or_the_individual_is_a_fraud_review():
    for company, person in (("VOSTOK HEAVY INDUSTRIES", "JANE DOE"),
                            ("ABC MFG INC", "PYONGYANG TRADING COLLECTIVE")):
        screening = rdfi.screen_originator(company, person)
        result = decide(entry(), receiver(), screening=screening)
        assert (result["outcome"], result["cause"]) == ("HOLD", "FRAUD_REVIEW")
        assert result["proposedReturnCode"] == "R16"
        assert result["evidence"]["screening"]["status"] == "HIT"


def test_row_7_a_clean_originator_passes_the_screen():
    result = decide(entry(), receiver(), screening=rdfi.screen_originator("ABC MFG INC", "GRACE HOPPER"))
    assert result["outcome"] == "QUEUE"
    assert ("ach_originator_screened", "PASS") in names(result)


def test_row_8_a_checking_code_on_a_savings_account_applies_with_a_c05_noc():
    result = decide(entry(transactionCode="22"), receiver(account_type="SAVINGS"))
    assert result["outcome"] == "APPLY_WITH_NOC" and result["cause"] is None
    assert result["nocPending"] == {"changeCode": "C05", "originalTransactionCode": "22",
                                    "correctedTransactionCode": "32"}
    assert ("ach_txn_code_matches_account", "WARN") in names(result)


def test_row_8_a_savings_debit_on_a_checking_account_corrects_to_27():
    result = decide(entry(transactionCode="37"), receiver(account_type="CHECKING", available=5_000.0))
    assert result["outcome"] == "APPLY_WITH_NOC"
    assert result["nocPending"]["correctedTransactionCode"] == "27"


def test_row_8_a_noc_does_not_skip_the_funds_check():
    """The table reads row 8 as a flag: a mismatched debit that cannot be covered is still held."""
    result = decide(entry(transactionCode="27", amountCents=500_000), receiver(
        account_type="SAVINGS", available=100.0))
    assert (result["outcome"], result["cause"]) == ("HOLD", "INSUFFICIENT_FUNDS")
    assert result["nocPending"] is None


def test_row_9_a_debit_over_the_available_balance_holds_with_a_proposed_r01():
    result = decide(entry(transactionCode="27", amountCents=980_000), receiver(available=6_300.0))
    assert (result["outcome"], result["cause"]) == ("HOLD", "INSUFFICIENT_FUNDS")
    assert result["proposedReturnCode"] == "R01"
    assert ("ach_funds_available", "FAIL") in names(result)


def test_row_9_a_debit_exactly_covered_is_queued():
    result = decide(entry(transactionCode="27", amountCents=630_000), receiver(available=6_300.0))
    assert result["outcome"] == "QUEUE" and ("ach_funds_available", "PASS") in names(result)


def test_row_10_a_credit_is_queued_and_skips_the_funds_check():
    result = decide(entry(), receiver(available=0.0))
    assert result["outcome"] == "QUEUE" and result["cause"] is None and result["nocPending"] is None
    assert names(result) == [
        ("ach_account_resolved", "PASS"), ("ach_account_restrictions", "PASS"),
        ("ach_originator_screened", "PASS"), ("ach_txn_code_matches_account", "PASS"),
        ("ach_sec_matches_customer_type", "PASS"), ("ach_funds_available", "SKIP")]


# --- precedence and ordering --------------------------------------------------------------

def test_a_restricted_account_that_is_also_short_of_funds_reports_the_restriction():
    result = decide(entry(transactionCode="27", amountCents=980_000),
                    receiver(available=100.0, restrictions=[{"type": "DEBIT_BLOCK"}]))
    assert result["cause"] == "ACCOUNT_RESTRICTED"


def test_a_closed_account_wins_over_a_restriction():
    result = decide(entry(), receiver(status="CLOSED", restrictions=[{"type": "FULL_BLOCK"}]))
    assert result["cause"] == "ACCOUNT_CLOSED"


def test_the_entry_rows_win_over_everything_an_account_could_say():
    assert decide(entry(receivingDfiId="12345678", traceNumber=f"{LEAFY}0000009"),
                  receiver(status="CLOSED"))["cause"] == "WRONG_RDFI"
    assert decide(entry(traceNumber=f"{LEAFY}0000009", transactionCode="23"),
                  receiver())["cause"] == "ON_US_ENTRY"


def test_a_sanctions_hit_wins_over_insufficient_funds():
    result = decide(entry(transactionCode="27", amountCents=980_000), receiver(available=1.0),
                    screening=rdfi.screen_originator("VOSTOK HEAVY INDUSTRIES", None))
    assert result["cause"] == "FRAUD_REVIEW"


# --- the SEC code against the customer type (a WARN, never a hold) -------------------------

@pytest.mark.parametrize("sec, customer_type", [("CCD", "INDIVIDUAL"), ("PPD", "CORPORATE")])
def test_an_sec_code_that_does_not_fit_the_customer_type_warns_and_still_queues(sec, customer_type):
    result = decide(entry(), receiver(customer_type=customer_type), sec=sec)
    assert result["outcome"] == "QUEUE"
    assert ("ach_sec_matches_customer_type", "WARN") in names(result)


# --- A-C3, deterministic -------------------------------------------------------------------

def test_a_c3_the_9800_same_day_debit_against_6300_holds_with_the_full_evidence():
    pending = [{"paymentId": "PAY-credit", "amountCents": 400_000, "window": "NEXT_DAY",
                "settlementDate": "2026-12-18"}]
    result = decide(entry(transactionCode="27", amountCents=980_000), receiver(available=6_300.0),
                    pending=pending, same_day=True)
    assert (result["outcome"], result["cause"], result["proposedReturnCode"]) == (
        "HOLD", "INSUFFICIENT_FUNDS", "R01")
    evidence = result["evidence"]
    assert (evidence["availableCents"], evidence["amountCents"], evidence["shortfallCents"]) == (
        630_000, 980_000, 350_000)
    assert evidence["returnDeadline"] == "2026-12-16" == result["returnDeadline"]
    assert evidence["pendingCredits"] == [{**pending[0], "arrivesBeforeDeadline": False}]


def test_a_pending_credit_settling_by_the_deadline_is_marked_as_arriving_in_time():
    pending = [{"paymentId": "P-late", "amountCents": 400_000, "window": "NEXT_DAY",
                "settlementDate": "2026-12-18"},
               {"paymentId": "P-early", "amountCents": 400_000, "window": "SAME_DAY_3",
                "settlementDate": "2026-12-16"}]
    result = decide(entry(transactionCode="27", amountCents=980_000), receiver(available=6_300.0),
                    pending=pending)
    assert [(c["paymentId"], c["arrivesBeforeDeadline"]) for c in result["evidence"]["pendingCredits"]] \
        == [("P-early", True), ("P-late", False)]


def test_a_next_day_debit_has_the_longer_return_deadline():
    result = decide(entry(transactionCode="27", amountCents=980_000), receiver(available=1.0),
                    same_day=False)
    assert result["returnDeadline"] == "2026-12-17"          # two banking days, not one


def test_the_decision_does_not_change_its_inputs():
    account = receiver(available=6_300.0)
    before = repr(account)
    decide(entry(transactionCode="27", amountCents=980_000), account)
    assert repr(account) == before
