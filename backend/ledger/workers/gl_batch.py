"""GL batch worker — Stage ③: subLedgerEntries → journalEntries.

Scheduled loop: every GL_BATCH_INTERVAL_SECONDS seconds, groups pending
subLedgerEntries by groupId, writes one balanced journalEntry per group, and
flips postingStatus=POSTED on ledgerEvents + subLedgerEntries.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv

from database.connection import MongoDBConnection
from services.journal_service import run_batch
from services.reconciliation_service import reconcile_all_accounts, reconcile_settled_payments
from services.statement_matching import match_statements, raise_orphans
from shared.coa_cache import ChartOfAccounts

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL = 600


def _reconcile(connection: MongoDBConnection, db_name: str) -> bool:
    """Return True if all accounts reconcile, False if any break detected.

    Fails open on exception (returns True) so a transient DB error does not
    permanently block the batch loop.
    """
    period_code = datetime.now(timezone.utc).strftime("%Y-%m")
    try:
        results = reconcile_all_accounts(connection, db_name, period_code=period_code)
        failed = [r for r in results if not r.is_reconciled]
        if failed:
            logger.warning(
                "reconciliation BREAK: %d/%d account(s) FAILED for %s — batch will be skipped",
                len(failed), len(results), period_code,
            )
            return False
        logger.info(
            "reconciliation OK: %d account(s) checked for %s",
            len(results), period_code,
        )
        return True
    except Exception:
        logger.exception("reconciliation error — batch proceeds (fail-open)")
        return True


def run_one_cycle(connection: MongoDBConnection, db_name: str, coa: ChartOfAccounts) -> dict:
    """Execute one batch cycle and return a result dict.

    Returns: {"skipped": bool, "written": int, "reason": str | None}
    """
    # Reconciliation plan A2 — match the correspondent's statement lines first, so the
    # post-batch pass sees this cycle's actual amounts. Never blocks the batch.
    try:
        match_statements(connection, db_name)
        raise_orphans(connection, db_name)  # plan A3 — after matching, never before
    except Exception:
        logger.exception("statement matching failed — batch continues")
    if not _reconcile(connection, db_name):
        return {"skipped": True, "written": 0, "reason": "pre-batch reconciliation break"}
    written = run_batch(connection, db_name, coa=coa)
    logger.info("gl_batch manual trigger: posted %d journal(s)", written)
    # Stage 8 (doc 22 B5) — post-batch reconciliation pass. Now that journals are posted, the
    # three-way tie-out can complete for any SETTLED/POSTED payment whose settlement journal
    # just landed. Runs outside the journal's ACID transaction by design: a failed reconcile
    # must never roll back a posted journal (same reasoning as posting_writeback_service).
    try:
        recon = reconcile_settled_payments(connection, db_name)
        if recon["eligible"]:
            logger.info(
                "post-batch reconciliation: %s", recon,
            )
    except Exception:
        logger.exception("post-batch reconciliation pass failed — journals remain posted")
    try:
        from services.ach_reconciliation import reconcile_ach_files, reconcile_ach_windows
        reconcile_ach_windows(connection, db_name)
        reconcile_ach_files(connection, db_name)
    except Exception:
        logger.exception("ACH window/file reconciliation failed — retried next cycle")
    return {"skipped": False, "written": written, "reason": None}


def run(connection: MongoDBConnection, db_name: str, coa: ChartOfAccounts,
        interval: int = DEFAULT_INTERVAL, status: dict | None = None) -> None:
    """Run the batch loop. If `status` is provided, publish the authoritative
    schedule (lastRunAt / nextRunAt) into it after each cycle so the pipeline
    monitor can render an exact countdown — this loop owns the real sleep clock,
    so its next-run time is ground truth (unlike lastBatchAt, which only moves
    when a journal is actually written and goes stale during idle cycles).
    """
    logger.info("gl_batch starting — interval=%ds on %s", interval, db_name)
    if status is not None:
        # Seed a target so the monitor has something before the first cycle ends.
        status["intervalSeconds"] = interval
        status["nextRunAt"] = (
            datetime.now(timezone.utc) + timedelta(seconds=interval)
        ).isoformat()
    while True:
        try:
            run_one_cycle(connection, db_name, coa)
        except Exception:
            logger.exception("gl_batch error")
        if status is not None:
            finished = datetime.now(timezone.utc)
            status["lastRunAt"] = finished.isoformat()
            status["nextRunAt"] = (finished + timedelta(seconds=interval)).isoformat()
        time.sleep(interval)


def main() -> None:
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

    uri = os.getenv("MONGODB_URI")
    if not uri:
        raise SystemExit("MONGODB_URI is not set")
    db_name = os.getenv("LEAFYBANK_DB_NAME", "leafy_bank_bian")
    interval = int(os.getenv("GL_BATCH_INTERVAL_SECONDS", str(DEFAULT_INTERVAL)))

    connection = MongoDBConnection(uri)
    coa = ChartOfAccounts.from_db(connection, db_name)
    logger.info("CoA loaded: %d accounts", len(coa))

    run(connection, db_name, coa, interval)


if __name__ == "__main__":
    main()
