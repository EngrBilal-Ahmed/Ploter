"""Incrementally synchronize PSX candles into the plotter's SQLite cache."""

import argparse
from contextlib import closing
from datetime import date
from pathlib import Path
import sqlite3
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from psx_stock_tool.config import AppConfig
from psx_stock_tool.database import initialize_database
from psx_stock_tool.ingestion import IngestionSummary
from psx_stock_tool.price_sync import DEFAULT_HISTORY_START, DEFAULT_WORKERS, fetch_price_ranges, plan_price_fetches
from psx_stock_tool.providers import market_today


def sync_psxdata(
    database_file="stock_data.db", symbols=None, *, start_date=None, end_date=None,
    refresh_days=0, workers=DEFAULT_WORKERS,
):
    """Sync cached/explicit symbols; raise on failure so callers can stop analysis."""
    end_date = market_today() if end_date is None else end_date
    if start_date is not None and start_date > end_date:
        raise ValueError("start_date must not be after end_date")
    summary = IngestionSummary()
    errors = []
    with closing(sqlite3.connect(database_file, timeout=30)) as connection:
        initialize_database(connection)
        if symbols is None:
            dates = dict(connection.execute("SELECT symbol, MIN(date) FROM stock_prices GROUP BY symbol"))
        else:
            selected = dict.fromkeys(symbol.strip().upper() for symbol in symbols)
            dates = {symbol: connection.execute(
                "SELECT MIN(date) FROM stock_prices WHERE symbol = ?", (symbol,),
            ).fetchone()[0] for symbol in selected}
        if not dates or "" in dates:
            raise ValueError("No symbols to synchronize; import CSV data or supply --symbols")
        starts = {
            symbol: start_date or (date.fromisoformat(day) if day else DEFAULT_HISTORY_START)
            for symbol, day in dates.items()
        }
        plans = plan_price_fetches(connection, starts, end_date, refresh_days)
        for plan, result, error in fetch_price_ranges(connection, plans, workers=workers, progress=print):
            summary.add(result)
            print(f"{plan.symbol}: {result}")
            if error is not None:
                errors.append(f"{plan.symbol}: {error}")
    if errors:
        raise RuntimeError("; ".join(dict.fromkeys(errors)))
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default=AppConfig().database_file, help="SQLite cache path")
    parser.add_argument("--symbols", nargs="+", help="Symbols (default: all cached symbols)")
    parser.add_argument("--start", type=date.fromisoformat, help="First date to check (YYYY-MM-DD)")
    parser.add_argument("--end", type=date.fromisoformat, help="Last date (default: today)")
    parser.add_argument("--refresh-days", type=int, default=0, help="Re-fetch recent calendar days (default: 0)")
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS, help="Parallel range downloads (1-16)")
    args = parser.parse_args(argv)
    try:
        summary = sync_psxdata(
            args.database, args.symbols, start_date=args.start, end_date=args.end,
            refresh_days=args.refresh_days, workers=args.workers,
        )
    except Exception as error:
        parser.exit(1, f"PSX synchronization failed: {error}\n")
    print(summary)


if __name__ == "__main__":
    main()
