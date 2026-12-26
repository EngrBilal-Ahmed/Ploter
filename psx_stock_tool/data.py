from collections import Counter
from contextlib import closing
from datetime import timedelta
import sqlite3

import pandas as pd

from .database import initialize_database, load_app_setting, save_app_setting
from .price_sync import fetch_price_ranges, plan_price_fetches
from .providers import market_today


def load_stock_list(database_file):
    """Return the stock-list text saved by the GUI, if there is one."""
    return load_app_setting(database_file, "stock_list")


def save_stock_list(stock_list, database_file):
    """Save the raw GUI stock-list text without changing its pasted format."""
    save_app_setting(database_file, "stock_list", stock_list)


def clean_price_data(df, stock_name):
    """Return valid, chronologically ordered OHLC data from the provider."""
    if df.empty:
        return df

    df = df.copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    ohlc_columns = ["open", "high", "low", "close"]
    df[ohlc_columns] = df[ohlc_columns].apply(pd.to_numeric, errors="coerce")
    if "volume" not in df:
        df["volume"] = pd.NA
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce")

    valid_ohlc = (
        (df["high"] >= df["low"])
        & df["open"].between(df["low"], df["high"])
        & df["close"].between(df["low"], df["high"])
    )
    invalid_rows = len(df) - valid_ohlc.sum()
    if invalid_rows:
        print(f"{stock_name}: skipped {invalid_rows} invalid OHLC row(s).")

    return df.loc[valid_ohlc].dropna(subset=["date", *ohlc_columns]).sort_values("date")


def calculate_intraday_ranges(frame):
    """Keep the original high/low range calculation shared by both plotters."""
    frame = frame.copy()
    frame["daily_range"] = frame["high"] - frame["low"]
    frame["gain_per_rupee"] = frame["daily_range"] / frame["low"].where(frame["low"].ne(0))
    frame["intraday_range_percent"] = frame["gain_per_rupee"] * 100
    return frame


def get_stock_frames(stock_names, config, *, on_stock_processed=None):
    """Fetch selected stocks together and optionally report each completed price check."""
    symbols = list(dict.fromkeys(symbol.strip().upper() for symbol in stock_names))
    if "" in symbols or config.total_days < 0:
        raise ValueError("Stock symbols must not be blank and history days must not be negative.")
    end_date = market_today()
    start_date = end_date - timedelta(days=config.total_days)

    with closing(sqlite3.connect(config.database_file, timeout=30)) as connection:
        initialize_database(connection)
        plans = plan_price_fetches(connection, dict.fromkeys(symbols, start_date), end_date, config.refresh_days)
        remaining_days = Counter()
        if on_stock_processed is not None:
            for plan in plans:
                remaining_days[plan.symbol] += len(plan.days)
            for symbol in symbols:
                if not remaining_days[symbol]:
                    on_stock_processed(symbol)
        failures = {}
        for plan, _, error in fetch_price_ranges(connection, plans):
            if error is not None:
                failures.setdefault(plan.symbol, []).append(str(error))
            if on_stock_processed is not None:
                # The router may split a planned range into multiple download batches.
                remaining_days[plan.symbol] -= len(plan.days)
                if not remaining_days[plan.symbol]:
                    on_stock_processed(plan.symbol)
        frames = {
            symbol: pd.read_sql_query(
                """
                SELECT date, open, high, low, close, volume
                FROM stock_prices WHERE symbol = ? AND date BETWEEN ? AND ? ORDER BY date
                """,
                connection,
                params=(symbol, start_date.isoformat(), end_date.isoformat()),
                parse_dates=["date"],
            )
            for symbol in symbols
        }
    return frames, {symbol: "; ".join(dict.fromkeys(errors)) for symbol, errors in failures.items()}


def get_stock_data(stock_name, config, *, raise_on_download_error=False):
    """Read cached data and fill unchecked gaps or explicitly refreshed sessions."""
    stock_name = stock_name.strip().upper()
    frames, failures = get_stock_frames([stock_name], config)
    if stock_name in failures:
        details = f"{stock_name}: {failures[stock_name]}"
        if raise_on_download_error:
            raise RuntimeError(details)
        print(f"{details}; using cached data.")
    return frames[stock_name]
