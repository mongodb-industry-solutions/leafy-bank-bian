"""ACH settlement windows, same-day limit, return and NOC deadlines (phase 2, item 2.7).

Dates used: Thursday 2026-12-10, Friday 2026-12-11, Monday 2026-12-14. Monday 2027-01-18 is the
MLK holiday. All times are ET wall-clock.
"""

from dataclasses import replace
from datetime import date, datetime, time

import pytest

from contexts.payment_orchestration.domain import ach_windows as w

THURSDAY = date(2026, 12, 10)
FRIDAY = date(2026, 12, 11)
MONDAY = date(2026, 12, 14)
TUESDAY = date(2026, 12, 15)
SIX_FIGURES = 100_000_000                                           # $1,000,000.00 in cents


def at(d: date, hour: int, minute: int = 0, second: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hour, minute, second)


def pick(effective, cents, now, config=w.DEFAULT_CONFIG):
    return w.select_window(effective, cents, now, config)


# --- the configuration table -------------------------------------------------------------

def test_the_leafy_cutoffs_are_the_deadline_minus_thirty_minutes():
    cfg = w.DEFAULT_CONFIG
    assert [(x.id, x.deadline, x.settlement, cfg.leafy_cutoff(x)) for x in cfg.windows] == [
        ("SAME_DAY_1", time(10, 30), time(13, 0), time(10, 0)),
        ("SAME_DAY_2", time(14, 45), time(17, 0), time(14, 15)),
        ("SAME_DAY_3", time(16, 45), time(18, 0), time(16, 15)),
        ("NEXT_DAY", time(20, 0), time(8, 30), time(19, 30)),
    ]


def test_the_cutoff_offset_is_configuration():
    cfg = replace(w.DEFAULT_CONFIG, cutoff_offset_minutes=15)
    assert cfg.leafy_cutoff(w.SAME_DAY_2) == time(14, 30)


def test_the_same_day_limit_steps_up_on_17_september_2027():
    cfg = w.DEFAULT_CONFIG
    assert cfg.same_day_limit_cents(date(2026, 12, 10)) == 100_000_000
    assert cfg.same_day_limit_cents(date(2027, 9, 16)) == 100_000_000
    assert cfg.same_day_limit_cents(date(2027, 9, 17)) == 1_000_000_000


# --- window position ------------------------------------------------------------------------

@pytest.mark.parametrize("now, status, to_cutoff, to_deadline", [
    (at(THURSDAY, 13, 50), w.OPEN, 25, 55),
    (at(THURSDAY, 14, 15), w.OPEN, 0, 30),                      # the cutoff minute is in time
    (at(THURSDAY, 14, 15, 59), w.OPEN, 0, 30),
    (at(THURSDAY, 14, 16), w.PAST_LEAFY_CUTOFF, -1, 29),
    (at(THURSDAY, 14, 45), w.PAST_LEAFY_CUTOFF, -30, 0),        # the deadline minute is open
    (at(THURSDAY, 14, 46), w.PAST_DEADLINE, -31, -1),
])
def test_window_position_for_the_cutoff_agent(now, status, to_cutoff, to_deadline):
    assert w.window_position(w.SAME_DAY_2, now) == {
        "window": "SAME_DAY_2", "minutesToLeafyCutoff": to_cutoff,
        "minutesToDeadline": to_deadline, "status": status}


# --- window selection -------------------------------------------------------------------------

@pytest.mark.parametrize("now, expected", [
    (at(THURSDAY, 8, 0), "SAME_DAY_1"),
    (at(THURSDAY, 10, 0, 59), "SAME_DAY_1"),
    (at(THURSDAY, 10, 1), "SAME_DAY_2"),
    (at(THURSDAY, 14, 15), "SAME_DAY_2"),
    (at(THURSDAY, 14, 16), "SAME_DAY_3"),
    (at(THURSDAY, 16, 15), "SAME_DAY_3"),
])
def test_a_same_day_entry_takes_the_first_window_whose_leafy_cutoff_is_ahead(now, expected):
    result = pick(THURSDAY, 500_000, now)
    assert (result["window"], result["sameDay"], result["reasons"]) == (expected, True, [])
    assert result["settlementDate"] == THURSDAY


def test_scenario_a_c1_a_payroll_file_at_1350_goes_out_in_same_day_window_2():
    """$186,400 payroll file at 13:50 ET: the 14:15 Leafy cutoff is still ahead and the 14:45
    FedACH deadline is open; it settles at 17:00."""
    result = pick(THURSDAY, 18_640_000, at(THURSDAY, 13, 50))
    assert result["window"] == "SAME_DAY_2"
    assert result["leafyCutoff"] == time(14, 15) and result["fedachDeadline"] == time(14, 45)
    assert (result["settlementDate"], result["settlementTime"]) == (THURSDAY, time(17, 0))


def test_scenario_a_c1_once_the_leafy_cutoff_passes_the_file_is_in_window_3():
    result = pick(THURSDAY, 18_640_000, at(THURSDAY, 14, 20))
    assert result["window"] == "SAME_DAY_3"


def test_scenario_a_c2_an_over_limit_credit_goes_next_day_and_is_not_split():
    result = pick(THURSDAY, 125_000_000, at(THURSDAY, 9, 0))
    assert result["window"] == "NEXT_DAY" and result["sameDay"] is False
    assert result["overLimit"] is True and result["reasons"] == ["OVER_LIMIT"]
    assert result["settlementDate"] == FRIDAY and result["settlementTime"] == time(8, 30)
    assert set(result) >= {"window", "overLimit"}                    # one decision, no parts


def test_the_limit_is_inclusive_by_the_cent():
    assert pick(THURSDAY, SIX_FIGURES, at(THURSDAY, 9))["window"] == "SAME_DAY_1"
    over = pick(THURSDAY, SIX_FIGURES + 1, at(THURSDAY, 9))
    assert (over["window"], over["overLimit"]) == ("NEXT_DAY", True)


def test_the_2027_limit_applies_from_17_september():
    two_million = 200_000_000
    before = pick(date(2027, 9, 16), two_million, at(date(2027, 9, 16), 9))
    after = pick(date(2027, 9, 17), two_million, at(date(2027, 9, 17), 9))
    assert before["overLimit"] is True and before["window"] == "NEXT_DAY"
    assert after["overLimit"] is False and after["window"] == "SAME_DAY_1"


def test_a_same_day_entry_past_the_last_cutoff_falls_to_next_day():
    result = pick(THURSDAY, 1_000, at(THURSDAY, 16, 16))
    assert (result["window"], result["reasons"]) == ("NEXT_DAY", ["PAST_LAST_SAME_DAY_CUTOFF"])
    assert result["overLimit"] is False and result["settlementDate"] == FRIDAY


def test_an_entry_dated_today_is_same_day_eligible_without_any_request():
    result = pick(THURSDAY, 1_000, at(THURSDAY, 9))
    assert (result["window"], result["sameDay"], result["reasons"]) == ("SAME_DAY_1", True, [])


def test_a_future_dated_entry_is_next_day_on_its_date_and_not_over_limit():
    wednesday = date(2026, 12, 16)
    result = pick(wednesday, 125_000_000, at(THURSDAY, 9))
    assert (result["window"], result["settlementDate"]) == ("NEXT_DAY", wednesday)
    assert result["reasons"] == [] and result["overLimit"] is False


def test_a_past_dated_entry_is_same_day_eligible_today():
    result = pick(date(2026, 12, 8), 1_000, at(THURSDAY, 9))
    assert (result["window"], result["settlementDate"]) == ("SAME_DAY_1", THURSDAY)


def test_a_friday_after_same_day_3_rolls_to_monday_0830():
    result = pick(FRIDAY, 1_000, at(FRIDAY, 17, 0))
    assert result["window"] == "NEXT_DAY"
    assert (result["settlementDate"], result["settlementTime"]) == (MONDAY, time(8, 30))


def test_a_friday_after_the_next_day_cutoff_rolls_to_tuesday():
    result = pick(FRIDAY, 1_000, at(FRIDAY, 19, 31))
    assert result["settlementDate"] == TUESDAY


def test_a_saturday_submission_settles_monday():
    result = pick(date(2026, 12, 12), 1_000, at(date(2026, 12, 12), 10))
    assert result["reasons"] == ["NOT_A_BANKING_DAY"]
    assert result["settlementDate"] == MONDAY


def test_a_holiday_monday_has_no_same_day_and_settles_tuesday():
    mlk = date(2027, 1, 18)
    result = pick(mlk, 1_000, at(mlk, 9))
    assert result["reasons"] == ["NOT_A_BANKING_DAY"]
    assert result["settlementDate"] == date(2027, 1, 19)


def test_the_friday_before_a_holiday_monday_settles_the_tuesday_after():
    friday = date(2027, 1, 15)
    assert pick(friday, 1_000, at(friday, 17))["settlementDate"] == date(2027, 1, 19)


# --- return deadlines ------------------------------------------------------------------------

@pytest.mark.parametrize("settled, code, same_day, expected", [
    (THURSDAY, "R03", False, MONDAY),                               # Fri, Mon
    (date(2026, 12, 18), "R01", False, date(2026, 12, 22)),         # Mon 21, Tue 22
    (date(2026, 12, 23), "R02", False, date(2026, 12, 28)),         # across the Christmas holiday
    (THURSDAY, "R29", False, MONDAY),                               # corporate: short window
    (THURSDAY, "R10", False, date(2027, 2, 8)),                     # 60 calendar days
    (THURSDAY, "R05", False, date(2027, 2, 8)),
    (THURSDAY, "R07", False, date(2027, 2, 8)),
    (THURSDAY, "R11", False, date(2027, 2, 8)),
    (THURSDAY, "R03", True, FRIDAY),                                # one day sooner
    (THURSDAY, "R10", True, date(2027, 2, 7)),
])
def test_return_deadlines(settled, code, same_day, expected):
    assert w.return_deadline(settled, code, same_day) == expected


# --- NOC dates ----------------------------------------------------------------------------------

def test_noc_passes_to_the_originator_in_two_banking_days_and_is_updated_in_six():
    assert w.noc_deadlines(THURSDAY) == {
        "passToOriginatorBy": MONDAY, "originatorUpdateBy": date(2026, 12, 18)}


def test_the_originator_update_date_is_the_later_of_six_days_and_the_next_entry():
    assert w.noc_deadlines(THURSDAY, date(2026, 12, 30))["originatorUpdateBy"] == (
        date(2026, 12, 30))
    assert w.noc_deadlines(THURSDAY, date(2026, 12, 15))["originatorUpdateBy"] == (
        date(2026, 12, 18))
