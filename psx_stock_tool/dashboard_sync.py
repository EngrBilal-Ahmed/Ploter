"""Eligible-only, user-triggered synchronization for the surveillance dashboard."""

from contextlib import closing
from dataclasses import dataclass, field
import sqlite3
import threading

from .database import initialize_database
from .eligibility import DEFAULT_ELIGIBLE_FILE, load_eligible_stocks
from .ingestion import IngestionSummary
from .price_sync import DEFAULT_HISTORY_START, DEFAULT_WORKERS, fetch_price_ranges, plan_price_fetches
from .providers import market_today


_SYNC_LOCK = threading.Lock()


@dataclass
class DashboardSyncResult:
    prices: IngestionSummary = field(default_factory=IngestionSummary)
    requested: int = 0
    unchanged: int = 0
    failures: dict[str, str] = field(default_factory=dict)


def sync_eligible_prices(
    database_file="stock_data.db", eligible_file=DEFAULT_ELIGIBLE_FILE, *,
    history_start=DEFAULT_HISTORY_START, end_date=None, refresh_days=0, progress=None,
    workers=DEFAULT_WORKERS,
):
    """Fetch only eligible symbols; keep successful range checks and report failures."""
    end_date = market_today() if end_date is None else end_date
    if history_start > end_date or refresh_days < 0:
        raise ValueError("Invalid history range or negative refresh days")
    stocks = load_eligible_stocks(eligible_file)
    if not _SYNC_LOCK.acquire(blocking=False):
        raise RuntimeError("A dashboard synchronization is already running")
    result = DashboardSyncResult()
    try:
        with closing(sqlite3.connect(database_file, timeout=30)) as connection:
            initialize_database(connection)
            plans = plan_price_fetches(
                connection, dict.fromkeys(stocks, history_start), end_date, refresh_days,
            )
            result.requested = len({plan.symbol for plan in plans})
            result.unchanged = len(stocks) - result.requested
            for plan, summary, error in fetch_price_ranges(
                connection, plans, workers=workers, progress=progress,
            ):
                result.prices.add(summary)
                if error is not None:
                    prior = result.failures.get(plan.symbol)
                    result.failures[plan.symbol] = f"{prior}; {error}" if prior else str(error)
    finally:
        _SYNC_LOCK.release()
    return result
