"""ACH window worker (opt-in): the periodic driver for the window job, reject notices and settlement.

Off by default (`ACH_WINDOW_WORKER_ENABLED=1` to start it). The Dec 3 requirements drive the demo
with a clock the presenter fast-forwards, so a worker on real Eastern time would send entries at
real cutoffs and fight that. The operator routes (`/PaymentRail/Ach/*`) are the primary driver;
this loop is for an unattended environment.

Each cycle, in order:
1. every (window, settlement date) with queued entries whose Leafy cutoff has passed is run;
2. every acknowledged file whose reject notices are due is asked for them (safe to repeat);
3. every PENDING position whose settlement time has passed is settled MATCHED, a DELAYED one only
   once its `adviceDueAt` has passed;
4. every SETTLED position still flagged `paymentsPending` is re-run, so one failed payment is retried;
5. the same two passes for the INBOUND positions (Leafy as RDFI): a PENDING one whose settlement time
   has passed is settled MATCHED, which posts the entries it queued, and a SETTLED one with
   `paymentsPending` is re-run.

The loop always sleeps one interval, so an empty cycle cannot busy-loop (the 2026-07-08 lesson).
"""

from __future__ import annotations

import logging
import os
import time
from datetime import date, datetime, timezone
from typing import Optional

from contexts.payment_orchestration.domain import ach_windows
from contexts.payment_rail.application import ach_inbound_settlement, ach_origination, ach_rejects
from contexts.payment_rail.domain import ach_config, ach_file_documents as files
from contexts.payment_settlement import ach_position, ach_settlement
from shared import banking_calendar, business_clock

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 60


def _aware(at: datetime) -> datetime:
    """pymongo returns naive UTC datetimes unless the client is tz-aware."""
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def enabled() -> bool:
    return os.getenv("ACH_WINDOW_WORKER_ENABLED", "0").lower() in ("1", "true")


def window_due(window_id: str, settlement_date: date, now_et: datetime,
               config: ach_windows.AchWindowConfig = ach_windows.DEFAULT_CONFIG) -> bool:
    """True once Leafy's cutoff for the window has passed. A same-day window cuts off on its
    settlement date; the next-day window cuts off on the banking day before it settles."""
    window = config.window(window_id)
    file_day = settlement_date if window.same_day else banking_calendar.previous_banking_day(settlement_date)
    cutoff = datetime.combine(file_day, config.leafy_cutoff(window), tzinfo=now_et.tzinfo)
    return now_et >= cutoff


def settlement_due(position: dict, now_et: datetime,
                   config: ach_windows.AchWindowConfig = ach_windows.DEFAULT_CONFIG) -> bool:
    if position.get("settlementStatus") != "PENDING":
        return False
    if position.get("outcome") == "DELAYED":
        due = position.get("adviceDueAt")
        return due is not None and now_et >= business_clock.to_et(_aware(due))
    window = config.window(position["window"])
    at = datetime.combine(date.fromisoformat(position["valueDate"]), window.settlement,
                          tzinfo=now_et.tzinfo)
    return now_et >= at


def run_cycle(service, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    now_et = business_clock.to_et(now)
    ran, noticed, settled, inbound = [], [], [], []

    queued = {(p["achDetails"]["window"], p["achDetails"]["settlementDate"])
              for p in service.payments.find(
                  {"rail": "ACH", "status": "APPROVED", "achDetails.window": {"$ne": None}})}
    for window_id, settlement_date in sorted(queued):
        if window_due(window_id, date.fromisoformat(settlement_date), now_et):
            summary = ach_origination.run_window(
                service, window=window_id, settlement_date=date.fromisoformat(settlement_date), now=now)
            ran.append(summary)

    for file_doc in service.db[files.ACH_FILES].find(
            {"direction": files.OUTBOUND, "status": files.ACKNOWLEDGED}):
        acknowledged = file_doc.get("acknowledgedAt")
        delay = ach_config.DEFAULT_CONFIG.reject_notice_delay_seconds
        if acknowledged is not None and (now - _aware(acknowledged)).total_seconds() < delay:
            continue
        if _position_pending(service, file_doc["achFileId"]):
            noticed.append(ach_rejects.deliver_reject_notices(service, file_doc["achFileId"], now=now))

    for position in service.db["settlementPositions"].find(
            {"rail": "ACH", "flow": {"$ne": ach_position.INBOUND}, "settlementStatus": "PENDING"}):
        if settlement_due(position, now_et):
            settled.append(ach_settlement.run_settlement(
                service, window=position["window"],
                settlement_date=date.fromisoformat(position["valueDate"]),
                direction=position["direction"], now=now))

    # A position settled whose payments did not all settle (one failed, or the process died):
    # re-running settles the remainder. Legacy positions have no flag and are never selected.
    for position in service.db["settlementPositions"].find(
            {"rail": "ACH", "flow": {"$ne": ach_position.INBOUND}, "settlementStatus": "SETTLED",
             "paymentsPending": True}):
        settled.append(ach_settlement.run_settlement(
            service, window=position["window"],
            settlement_date=date.fromisoformat(position["valueDate"]),
            direction=position["direction"], now=now))

    # Inbound side. A DELAYED position is settled once its `adviceDueAt` passes, as above.
    for position in service.db["settlementPositions"].find(
            {"rail": "ACH", "flow": ach_position.INBOUND,
             "$or": [{"settlementStatus": "PENDING"},
                     {"settlementStatus": "SETTLED", "paymentsPending": True}]}):
        if position["settlementStatus"] == "PENDING" and not settlement_due(position, now_et):
            continue
        inbound.append(_settle_inbound(service, position, now))
    return {"windows": ran, "rejectNotices": noticed, "settlements": settled,
            "inboundSettlements": inbound}


def _settle_inbound(service, position: dict, now: datetime) -> dict:
    return ach_inbound_settlement.run_settlement(
        service, window=position["window"], settlement_date=date.fromisoformat(position["valueDate"]),
        direction=position["direction"], now=now)


def _position_pending(service, ach_file_id: str) -> bool:
    return service.db["settlementPositions"].find_one(
        {"rail": "ACH", "achFileIds": ach_file_id, "settlementStatus": "PENDING"}) is not None


def run(service, interval: int = DEFAULT_INTERVAL_SECONDS) -> None:
    logger.info("ach_window_worker starting — interval=%ds", interval)
    while True:
        try:
            result = run_cycle(service)
            if any(result.values()):
                logger.info("ach_window_worker: %d window(s), %d notice run(s), %d settlement(s), "
                            "%d inbound settlement(s)", len(result["windows"]),
                            len(result["rejectNotices"]), len(result["settlements"]),
                            len(result["inboundSettlements"]))
        except Exception:
            logger.exception("ach_window_worker error")
        time.sleep(interval)
