"""ACH settlement windows, the same-day limit, and return and NOC deadlines.
Pure: stdlib plus the banking-day calendar, no I/O, no clock reads. Every function takes `now`.

ACH-only configuration (decision 6, 2026-12-10); wire's cutoffs are separate and not merged. The
payment_agent keeps a mirror of this table with a parity test.

⚠️ SIMULATED. Deadlines and settlement times are the FedACH processing schedule as given in the
Dec 3 requirements; the Leafy cutoffs are a demo assumption, the FedACH deadline minus a
configured offset, kept earlier so an internal miss is distinguishable from a true miss. A cutoff
minute is still in time (wire's `phase()` treats it the same way).

Times are ET wall-clock. Callers convert with `business_clock.to_et`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import NamedTuple

from shared import banking_calendar

OPEN = "OPEN"
PAST_LEAFY_CUTOFF = "PAST_LEAFY_CUTOFF"
PAST_DEADLINE = "PAST_DEADLINE"


class Window(NamedTuple):
    id: str
    label: str
    deadline: time          # FedACH deadline, ET
    settlement: time        # settlement time, ET
    same_day: bool


SAME_DAY_1 = Window("SAME_DAY_1", "Same-day 1", time(10, 30), time(13, 0), True)
SAME_DAY_2 = Window("SAME_DAY_2", "Same-day 2", time(14, 45), time(17, 0), True)
SAME_DAY_3 = Window("SAME_DAY_3", "Same-day 3", time(16, 45), time(18, 0), True)
NEXT_DAY = Window("NEXT_DAY", "Next-day", time(20, 0), time(8, 30), False)

# The requirements list two later next-day deadlines with no Leafy cutoff. Recorded as data for
# a later phase; the table models the 20:00 deadline only.
NEXT_DAY_LATE_DEADLINES = (time(22, 45), time(2, 15))


@dataclass(frozen=True)
class AchWindowConfig:
    windows: tuple[Window, ...] = (SAME_DAY_1, SAME_DAY_2, SAME_DAY_3, NEXT_DAY)
    cutoff_offset_minutes: int = 30
    # (first date the limit applies, limit in cents), ascending. $1,000,000 today, $10,000,000
    # from 2027-09-17 (Nacha). A later change is a config edit.
    same_day_limits: tuple[tuple[date, int], ...] = (
        (date(1970, 1, 1), 100_000_000),
        (date(2027, 9, 17), 1_000_000_000),
    )

    def window(self, window_id: str) -> Window:
        return next(w for w in self.windows if w.id == window_id)

    def same_day_windows(self) -> tuple[Window, ...]:
        return tuple(w for w in self.windows if w.same_day)

    def next_day_window(self) -> Window:
        return next(w for w in self.windows if not w.same_day)

    def leafy_cutoff(self, window: Window) -> time:
        """The FedACH deadline minus the configured offset."""
        moment = datetime.combine(date(2000, 1, 1), window.deadline) - timedelta(
            minutes=self.cutoff_offset_minutes)
        return moment.time()

    def same_day_limit_cents(self, on: date) -> int:
        limit = self.same_day_limits[0][1]
        for start, cents in self.same_day_limits:
            if on >= start:
                limit = cents
        return limit


DEFAULT_CONFIG = AchWindowConfig()

# Return reason codes with the long window: unauthorized consumer debits, returnable for up to 60
# calendar days with the consumer's signed statement. Everything else, R29 (corporate) included,
# is two banking days.
LONG_RETURN_CODES = frozenset({"R05", "R07", "R10", "R11"})
LONG_RETURN_DAYS = 60
SHORT_RETURN_BANKING_DAYS = 2
# The requirements say a same-day entry's deadline is "one day sooner". Kept in one place; whether
# that is one banking day or one calendar day is an open question for Doina.
SAME_DAY_RETURN_REDUCTION = 1
NOC_PASS_TO_ORIGINATOR_BANKING_DAYS = 2
NOC_ORIGINATOR_UPDATE_BANKING_DAYS = 6


def select_window(requested_effective_date: date, amount_cents: int,
                  now_et: datetime, config: AchWindowConfig = DEFAULT_CONFIG) -> dict:
    """Choose the window an entry goes in.

    An entry dated today or earlier is eligible for Same Day ACH (Doina, Dec 3); the customer
    does not need to ask. It goes same-day when today is a banking day, the amount is within the
    limit, and a same-day Leafy cutoff is still ahead. An entry over the limit is NOT rejected:
    it goes next-day and carries `overLimit`, and nothing splits it. A future-dated entry is
    simply next-day on its date.

    Returns `window` (id), `sameDay`, `overLimit`, `settlementDate`, `settlementTime`,
    `leafyCutoff`, `fedachDeadline`, and `reasons` (why an eligible entry became next-day).
    """
    today = now_et.date()
    limit = config.same_day_limit_cents(today)
    eligible = requested_effective_date <= today
    over_limit = eligible and amount_cents > limit
    reasons: list[str] = []
    chosen: Window | None = None

    if eligible:
        if not banking_calendar.is_banking_day(today):
            reasons.append("NOT_A_BANKING_DAY")
        if over_limit:
            reasons.append("OVER_LIMIT")
        if not reasons:
            chosen = _first_open_same_day(config, now_et)
            if chosen is None:
                reasons.append("PAST_LAST_SAME_DAY_CUTOFF")

    if chosen is not None:
        settlement_date = today
    else:
        chosen = config.next_day_window()
        settlement_date = _next_day_settlement_date(requested_effective_date, now_et, config)
    return {
        "window": chosen.id, "sameDay": chosen.same_day, "overLimit": over_limit,
        "settlementDate": settlement_date, "settlementTime": chosen.settlement,
        "leafyCutoff": config.leafy_cutoff(chosen), "fedachDeadline": chosen.deadline,
        "reasons": reasons,
    }


def window_position(window: Window, now_et: datetime,
                    config: AchWindowConfig = DEFAULT_CONFIG) -> dict:
    """Where `now_et` falls against a window, for the cutoff agent (ACH-AI-1). Minutes are
    whole-minute differences and negative once the moment has passed."""
    now_minutes = now_et.hour * 60 + now_et.minute
    to_cutoff = _minutes(config.leafy_cutoff(window)) - now_minutes
    to_deadline = _minutes(window.deadline) - now_minutes
    status = OPEN if to_cutoff >= 0 else PAST_LEAFY_CUTOFF if to_deadline >= 0 else PAST_DEADLINE
    return {"window": window.id, "minutesToLeafyCutoff": to_cutoff,
            "minutesToDeadline": to_deadline, "status": status}


def return_deadline(settlement_date: date, reason_code: str, same_day: bool) -> date:
    """The last day the RDFI may return an entry: two banking days after settlement, or 60
    calendar days for R05, R07, R10 and R11. A same-day entry's deadline is one day sooner."""
    if reason_code in LONG_RETURN_CODES:
        days = LONG_RETURN_DAYS - (SAME_DAY_RETURN_REDUCTION if same_day else 0)
        return settlement_date + timedelta(days=days)
    banking_days = SHORT_RETURN_BANKING_DAYS - (SAME_DAY_RETURN_REDUCTION if same_day else 0)
    return banking_calendar.add_banking_days(settlement_date, banking_days)


def noc_deadlines(settlement_date: date, next_entry_date: date | None = None) -> dict:
    """NOC timing. Leafy, as ODFI, passes the NOC to the originator within two banking days of
    settlement. The originator then has six banking days, or until the next entry to that
    account, whichever is later."""
    update_by = banking_calendar.add_banking_days(
        settlement_date, NOC_ORIGINATOR_UPDATE_BANKING_DAYS)
    if next_entry_date is not None:
        update_by = max(update_by, next_entry_date)
    return {
        "passToOriginatorBy": banking_calendar.add_banking_days(
            settlement_date, NOC_PASS_TO_ORIGINATOR_BANKING_DAYS),
        "originatorUpdateBy": update_by,
    }


def _first_open_same_day(config: AchWindowConfig, now_et: datetime) -> Window | None:
    for window in config.same_day_windows():
        if window_position(window, now_et, config)["status"] == OPEN:
            return window
    return None


def _next_day_settlement_date(effective_date: date, now_et: datetime,
                              config: AchWindowConfig) -> date:
    """08:30 on the future banking day. Submitted on a banking day before the next-day Leafy
    cutoff, an entry settles the next banking day; after the cutoff, one banking day later. On a
    non-banking day it settles the next banking day. A future effective date settles on that date
    if it is later."""
    today = now_et.date()
    earliest = banking_calendar.next_banking_day(today)
    missed_cutoff = window_position(config.next_day_window(), now_et, config)["status"] != OPEN
    if banking_calendar.is_banking_day(today) and missed_cutoff:
        earliest = banking_calendar.next_banking_day(earliest)
    if effective_date > earliest:
        return (effective_date if banking_calendar.is_banking_day(effective_date)
                else banking_calendar.next_banking_day(effective_date))
    return earliest


def _minutes(t: time) -> int:
    return t.hour * 60 + t.minute
