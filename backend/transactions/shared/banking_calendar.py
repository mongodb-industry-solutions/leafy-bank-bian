"""Banking-day calendar: which dates a US bank is open. Pure: no I/O, no clock reads.

ACH dates are banking days (effective date, next-day settlement, two- and six-banking-day return
and NOC windows), so ACH asks this module instead of each caller skipping weekends itself.

⚠️ SIMULATED. The holidays follow the Federal Reserve's published rule and are computed for any
year, but this is a demo table, not a feed. A Sunday holiday is observed on the Monday. A
Saturday holiday is NOT observed on the Friday: Federal Reserve Banks stay open, so that Friday
remains a banking day.

Wire keeps its own weekend-only `cutoff_policy.next_business_day`; moving wire onto this module is
a separate change.
"""

from __future__ import annotations

from datetime import date, timedelta

_MONDAY = 0
_THURSDAY = 3
_SATURDAY = 5
_SUNDAY = 6

# (month, day) holidays that fall on a fixed date.
_FIXED = (
    (1, 1),    # New Year's Day
    (6, 19),   # Juneteenth
    (7, 4),    # Independence Day
    (11, 11),  # Veterans Day
    (12, 25),  # Christmas Day
)


def is_banking_day(d: date) -> bool:
    return d.weekday() < 5 and d not in holidays_for(d.year)


def next_banking_day(d: date) -> date:
    """The first banking day strictly after `d`."""
    nxt = d + timedelta(days=1)
    while not is_banking_day(nxt):
        nxt += timedelta(days=1)
    return nxt


def previous_banking_day(d: date) -> date:
    """The last banking day strictly before `d`."""
    prev = d - timedelta(days=1)
    while not is_banking_day(prev):
        prev -= timedelta(days=1)
    return prev


def add_banking_days(d: date, n: int) -> date:
    """`d` moved forward `n` banking days. `n == 0` returns `d` when it is a banking day, and
    the next banking day otherwise."""
    if n < 0:
        raise ValueError(f"cannot add {n} banking days; n must be zero or more")
    current = d if is_banking_day(d) else next_banking_day(d)
    for _ in range(n):
        current = next_banking_day(current)
    return current


def holidays_for(year: int) -> frozenset[date]:
    """The dates in `year` on which banks are closed for a holiday, after observance."""
    days = {_observed(date(year, month, day)) for month, day in _FIXED}
    days.discard(None)
    days.add(_nth_weekday(year, 1, _MONDAY, 3))     # Martin Luther King Jr. Day
    days.add(_nth_weekday(year, 2, _MONDAY, 3))     # Presidents' Day
    days.add(_last_weekday(year, 5, _MONDAY))       # Memorial Day
    days.add(_nth_weekday(year, 9, _MONDAY, 1))     # Labor Day
    days.add(_nth_weekday(year, 10, _MONDAY, 2))    # Columbus Day
    days.add(_nth_weekday(year, 11, _THURSDAY, 4))  # Thanksgiving
    return frozenset(days)


def _observed(holiday: date) -> date | None:
    """The day banks close for a fixed-date holiday, or None when no weekday is closed."""
    if holiday.weekday() == _SATURDAY:
        return None
    if holiday.weekday() == _SUNDAY:
        return holiday + timedelta(days=1)
    return holiday


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    first_of_next = date(year + (month == 12), month % 12 + 1, 1)
    last = first_of_next - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)
