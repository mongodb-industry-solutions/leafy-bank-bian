"""Banking-day calendar (ACH phase 1, item 2).

The expected holiday dates are written out by hand for 2026 to 2028, so the rule code in
`shared.banking_calendar` is checked against dates it did not produce.
"""

import ast
from datetime import date, timedelta
from pathlib import Path

import pytest

from shared import banking_calendar as cal

_TRANSACTIONS = Path(__file__).resolve().parent.parent

# Observed dates. Saturday holidays (Jul 4 2026, Jun 19 and Dec 25 2027, Jan 1 and Nov 11 2028)
# are not observed on a Friday, so they are absent. Sunday holiday (Jul 4 2027) is observed Monday.
EXPECTED = {
    2026: {
        date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 5, 25),
        date(2026, 6, 19), date(2026, 9, 7), date(2026, 10, 12), date(2026, 11, 11),
        date(2026, 11, 26), date(2026, 12, 25),
    },
    2027: {
        date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15), date(2027, 5, 31),
        date(2027, 7, 5), date(2027, 9, 6), date(2027, 10, 11), date(2027, 11, 11),
        date(2027, 11, 25),
    },
    2028: {
        date(2028, 1, 17), date(2028, 2, 21), date(2028, 5, 29), date(2028, 6, 19),
        date(2028, 7, 4), date(2028, 9, 4), date(2028, 10, 9), date(2028, 11, 23),
        date(2028, 12, 25),
    },
}


@pytest.mark.parametrize("year", sorted(EXPECTED))
def test_holidays_match_the_published_dates(year):
    assert cal.holidays_for(year) == EXPECTED[year]


def test_a_saturday_holiday_is_not_observed_on_the_friday():
    assert date(2026, 7, 3).weekday() == 4          # the Friday before Sat Jul 4 2026
    assert cal.is_banking_day(date(2026, 7, 3))
    assert cal.is_banking_day(date(2027, 12, 24))   # Christmas 2027 is a Saturday
    assert cal.is_banking_day(date(2027, 12, 31))   # Jan 1 2028 is a Saturday


def test_a_sunday_holiday_is_observed_on_the_monday():
    assert date(2027, 7, 4).weekday() == 6
    assert not cal.is_banking_day(date(2027, 7, 5))


def test_weekends_and_holidays_are_not_banking_days():
    assert not cal.is_banking_day(date(2026, 12, 12))   # Saturday
    assert not cal.is_banking_day(date(2026, 12, 13))   # Sunday
    assert not cal.is_banking_day(date(2026, 12, 25))   # Christmas
    assert cal.is_banking_day(date(2026, 12, 10))


# --- next / previous -------------------------------------------------------------------

def test_next_banking_day_from_a_friday_is_monday():
    assert cal.next_banking_day(date(2026, 12, 11)) == date(2026, 12, 14)


def test_next_banking_day_skips_a_monday_holiday():
    # Fri Jan 15 2027 -> Mon Jan 18 is MLK Day -> Tue Jan 19
    assert cal.next_banking_day(date(2027, 1, 15)) == date(2027, 1, 19)


def test_next_banking_day_from_a_holiday_rolls_forward():
    assert cal.next_banking_day(date(2026, 11, 26)) == date(2026, 11, 27)


def test_previous_banking_day_from_a_monday_is_friday():
    assert cal.previous_banking_day(date(2026, 12, 14)) == date(2026, 12, 11)


def test_previous_banking_day_skips_a_monday_holiday():
    # Tue Jan 19 2027 <- Mon Jan 18 is MLK Day <- Fri Jan 15
    assert cal.previous_banking_day(date(2027, 1, 19)) == date(2027, 1, 15)


# --- add_banking_days ------------------------------------------------------------------

def test_two_banking_days_from_a_thursday_is_monday():
    assert cal.add_banking_days(date(2026, 12, 10), 2) == date(2026, 12, 14)


def test_adding_banking_days_crosses_a_holiday_weekend():
    # Thu Nov 26 2026 is Thanksgiving. From Wed Nov 25: +1 = Fri Nov 27, +2 = Mon Nov 30.
    assert cal.add_banking_days(date(2026, 11, 25), 1) == date(2026, 11, 27)
    assert cal.add_banking_days(date(2026, 11, 25), 2) == date(2026, 11, 30)


def test_zero_banking_days_keeps_a_banking_day_and_moves_a_closed_one():
    assert cal.add_banking_days(date(2026, 12, 10), 0) == date(2026, 12, 10)
    assert cal.add_banking_days(date(2026, 12, 12), 0) == date(2026, 12, 14)


def test_negative_banking_days_are_refused():
    with pytest.raises(ValueError):
        cal.add_banking_days(date(2026, 12, 10), -1)


# --- properties ------------------------------------------------------------------------

def test_next_banking_day_is_the_first_open_day_after_every_date_of_a_year():
    d = date(2027, 1, 1)
    while d.year == 2027:
        nxt = cal.next_banking_day(d)
        assert nxt > d and cal.is_banking_day(nxt)
        between = [d + timedelta(days=i) for i in range(1, (nxt - d).days)]
        assert not any(cal.is_banking_day(x) for x in between)
        d += timedelta(days=1)


def test_the_calendar_does_no_io():
    tree = ast.parse((_TRANSACTIONS / "shared/banking_calendar.py").read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    allowed = {"__future__", "datetime"}
    assert imported <= allowed, f"the calendar must stay pure; it imports {imported - allowed}"
