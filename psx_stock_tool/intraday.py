"""Cached daily OHLC and high/low-range views for the intraday dashboard."""

from contextlib import closing
from datetime import date, timedelta
import math
import sqlite3
from statistics import median

import pandas as pd

from .charting import circuit_price_series
from .data import calculate_intraday_ranges
from .database import initialize_database
from .providers import market_today
from .surveillance import SignalConfig, analyze_circuits, estimated_circuit_move


INTRADAY_CIRCUITS = SignalConfig()
PATTERN_SESSIONS = 20
FLIP_SESSIONS = 3
FREQUENT_CIRCUIT_MIN = 4
FREQUENT_CIRCUIT_SHARE = 0.25
UPPER_FADE_MIN = 2
ROUND_TRIP_SESSIONS = 5
RUNUP_STEPS = 2
GIVEBACK_STEPS = 1.5
RANGE_SPIKE_MIN_SESSIONS = 10
MAX_AVERAGE_TO_MEDIAN = 1.5


class _Median:
    def __init__(self):
        self.values = []

    def step(self, value):
        if value is not None:
            self.values.append(value)

    def finalize(self):
        return median(self.values) if self.values else None


def _validate_history_days(days):
    if not isinstance(days, int) or days < 1:
        raise ValueError("History days must be a whole number of at least 1")


def _sequence_flags(run):
    flags = set()
    sides = run["circuit_side"].tolist()
    for i, side in enumerate(sides):
        if not side:
            continue
        if i and sides[i - 1] == side:
            flags.add("upper_run" if side > 0 else "lower_run")
        if -side in sides[max(0, i - FLIP_SESSIONS):i]:
            flags.add("circuit_flip")

    closes = run["close"].tolist()
    rise_targets = run["rise_target"].tolist()
    giveback_targets = run["giveback_target"].tolist()
    for i in range(1, len(closes) - 1):
        if (
            closes[i] >= min(rise_targets[max(0, i - ROUND_TRIP_SESSIONS):i])
            and min(closes[i + 1:i + 1 + ROUND_TRIP_SESSIONS]) <= giveback_targets[i]
        ):
            flags.add("runup_giveback")
            break
    return flags


def _recent_price_flags(candles):
    if candles.empty:
        return {}
    frame = analyze_circuits(candles, INTRADAY_CIRCUITS, by_symbol=True)
    frame = frame.loc[frame["in_window"].eq(1)].copy()
    by_symbol = frame.groupby("symbol", sort=False)
    prior_close = by_symbol["close"].shift()
    tolerance = INTRADAY_CIRCUITS.tolerance + 1e-9
    valid_close = frame["close"].gt(0) & frame["close"].lt(math.inf)
    reset = frame["ldcp"].gt(0) & (frame["ldcp"] - prior_close).abs().gt(tolerance)
    continuous = (
        frame["date"].dt.dayofweek.lt(5)
        & by_symbol["date"].shift().eq(frame["date"] - pd.offsets.BDay())
        & ~reset & valid_close & prior_close.gt(0) & prior_close.lt(math.inf)
    )
    frame["run"] = (~continuous).cumsum()
    frame["circuit_side"] = (
        frame["upper_close"].astype(int) - frame["lower_close"].astype(int)
    ).where(valid_close, 0)
    frame["flat_circuit"] = False
    for side, opposite in (("upper", "low"), ("lower", "high")):
        limit = frame[f"{side}_limit"]
        frame["flat_circuit"] |= (
            valid_close & frame[f"{side}_close"]
            & (frame["open"] - limit).abs().le(tolerance)
            & (frame[opposite] - limit).abs().le(tolerance)
        )
    frame["upper_fade"] = valid_close & frame["upper_touch"] & frame["change_pct"].le(0)
    move = estimated_circuit_move(frame["close"], INTRADAY_CIRCUITS)
    frame["rise_target"] = frame["close"] + RUNUP_STEPS * move
    frame["giveback_target"] = frame["close"] - GIVEBACK_STEPS * move

    by_stock = {}
    for symbol, recent in by_symbol:
        flags = set()
        at_circuit = recent["circuit_side"].ne(0).sum()
        if at_circuit >= FREQUENT_CIRCUIT_MIN and at_circuit / len(recent) >= FREQUENT_CIRCUIT_SHARE:
            flags.add("frequent_circuit")
        if recent["flat_circuit"].any():
            flags.add("flat_circuit")
        if recent["upper_fade"].sum() >= UPPER_FADE_MIN:
            flags.add("upper_fade")
        for _, run in recent.groupby("run", sort=False):
            if len(run) > 1:
                flags.update(_sequence_flags(run))
        by_stock[symbol] = flags
    return by_stock


def load_intraday_overview(database_file, symbols, days):
    """Summarize each stock and screen recent candles without building chart history."""
    _validate_history_days(days)
    with closing(sqlite3.connect(database_file)) as connection, connection:
        initialize_database(connection)
        connection.row_factory = sqlite3.Row
        connection.create_aggregate("median", 1, _Median)
        connection.execute(
            "CREATE TEMP TABLE requested_symbols (position INTEGER PRIMARY KEY, symbol TEXT NOT NULL)"
        )
        connection.executemany(
            "INSERT INTO requested_symbols VALUES (?, ?)", enumerate(dict.fromkeys(symbols)),
        )
        connection.execute(
            """
            CREATE TEMP TABLE overview_windows AS
            WITH latest AS MATERIALIZED (
                SELECT requested.*, (
                    SELECT MAX(date) FROM stock_prices
                    WHERE symbol = requested.symbol AND date <= :today
                ) AS date
                FROM requested_symbols AS requested
            )
            SELECT latest.*, DATE(latest.date, :window_start) AS start_date
            FROM latest WHERE latest.date IS NOT NULL
            """,
            {"today": market_today().isoformat(), "window_start": f"-{days - 1} days"},
        )
        rows = connection.execute(
            """
            WITH ranges AS (
                SELECT w.*, price.date AS session_date, price.close, price.volume,
                       (price.high - price.low) / NULLIF(price.low, 0) * 100.0 AS range_pct
                FROM overview_windows AS w
                JOIN stock_prices AS price ON price.symbol = w.symbol
                    AND price.date BETWEEN w.start_date AND w.date
            )
            SELECT symbol, date, COUNT(*) AS sessions,
                   MAX(close) FILTER (WHERE session_date = date) AS close,
                   MAX(volume) FILTER (WHERE session_date = date) AS volume,
                   MAX(range_pct) FILTER (WHERE session_date = date) AS intraday_range_percent,
                   MAX(range_pct) AS max_range, AVG(range_pct) AS average_range,
                   MEDIAN(range_pct) AS median_range, COUNT(range_pct) AS range_sessions
            FROM ranges
            GROUP BY position
            ORDER BY position
            """
        ).fetchall()
        candles = connection.execute(
            """
            WITH lookbacks AS MATERIALIZED (
                SELECT w.symbol, w.date, MAX(w.start_date, COALESCE((
                    SELECT date FROM stock_prices
                    WHERE symbol = w.symbol AND date <= w.date
                    ORDER BY date DESC LIMIT 1 OFFSET ?
                ), w.start_date)) AS start_date
                FROM overview_windows AS w
            )
            SELECT p.symbol, p.date, p.ldcp, p.open, p.high, p.low, p.close, p.volume,
                   p.date >= lookbacks.start_date AS in_window
            FROM lookbacks
            JOIN stock_prices AS p ON p.symbol = lookbacks.symbol AND p.date BETWEEN COALESCE((
                SELECT date FROM stock_prices WHERE symbol = lookbacks.symbol AND date < lookbacks.start_date
                ORDER BY date DESC LIMIT 1
            ), lookbacks.start_date) AND lookbacks.date
            """,
            (PATTERN_SESSIONS - 1,),
        )
        recent = pd.DataFrame.from_records(candles.fetchall(), columns=[col[0] for col in candles.description])

    price_flags = _recent_price_flags(recent)
    recent_rows = recent.loc[recent["in_window"].eq(1)]
    volumes = pd.to_numeric(recent_rows["volume"], errors="coerce")
    average_volumes = volumes.where(volumes.ge(0)).groupby(recent_rows["symbol"], sort=False).mean()
    results = []
    for record in rows:
        row = {key: _number(value) if isinstance(value, float) else value for key, value in dict(record).items()}
        flags = price_flags.get(row["symbol"], set())
        average, typical = row["average_range"], row["median_range"]
        if (
            row["range_sessions"] >= RANGE_SPIKE_MIN_SESSIONS and average is not None and typical is not None
            and average > MAX_AVERAGE_TO_MEDIAN * typical
        ):
            flags.add("range_spike")
        results.append({
            **row, "screen_flags": sorted(flags),
            "average_volume": _number(average_volumes.get(row["symbol"])),
        })
    return results


def screen_intraday_overview(rows, enabled_flags, *, min_average_volume=None):
    """Apply the selected pattern exclusions and optional strict volume threshold."""
    enabled = set(enabled_flags)
    return [
        row for row in rows
        if enabled.isdisjoint(row["screen_flags"])
        and (
            min_average_volume is None
            or (row["average_volume"] is not None and row["average_volume"] > min_average_volume)
        )
    ]


def load_intraday_history(database_file, symbols, days, circuit_config=INTRADAY_CIRCUITS):
    """Read each symbol's last calendar-day window without downloading prices."""
    _validate_history_days(days)
    frames = {}
    today = market_today().isoformat()
    with closing(sqlite3.connect(database_file)) as connection, connection:
        initialize_database(connection)
        for symbol in symbols:
            latest = connection.execute(
                "SELECT MAX(date) FROM stock_prices WHERE symbol = ? AND date <= ?",
                (symbol, today),
            ).fetchone()[0]
            if latest is None:
                continue
            start = date.fromisoformat(latest) - timedelta(days=days - 1)
            frame = pd.read_sql_query(
                """
                SELECT date, ldcp, open, high, low, close, volume
                FROM stock_prices
                WHERE symbol = ? AND date BETWEEN COALESCE(
                    (SELECT MAX(date) FROM stock_prices WHERE symbol = ? AND date < ?), ?
                ) AND ?
                ORDER BY date
                """,
                connection,
                params=(symbol, symbol, start.isoformat(), start.isoformat(), latest),
                parse_dates=["date"],
            )
            frame = analyze_circuits(frame, circuit_config)
            frames[symbol] = calculate_intraday_ranges(
                frame.loc[frame["date"] >= pd.Timestamp(start)].reset_index(drop=True)
            )
    return frames


def _number(value):
    return float(value) if pd.notna(value) and math.isfinite(value) else None


def intraday_chart_options(frame, price_graphs, *, price_view="line"):
    """Link price, daily range and volume through both shared zoom controls."""
    if price_view not in ("line", "candlestick"):
        raise ValueError("Price view must be line or candlestick")
    days = frame["date"].dt.strftime("%Y-%m-%d").tolist()

    def values(column):
        return [_number(value) for value in frame[column]]

    series = []
    for column, label in (price_graphs if price_view == "line" else []):
        series.append({
            "name": label, "type": "line", "xAxisIndex": 0, "yAxisIndex": 0,
            "data": values(column), "symbol": "circle", "symbolSize": 5,
            "markPoint": {
                "symbol": "circle", "symbolSize": 8,
                "label": {"show": True, "position": "top", "formatter": "{b}: {c}"},
                "data": [
                    {"name": f"{label} {name}",
                     "coord": [frame.loc[index, "date"].strftime("%Y-%m-%d"),
                               _number(frame.loc[index, column])],
                     "value": round(float(frame.loc[index, column]), 2),
                     "label": {"position": "bottom" if name == "min" else "top"}}
                    for name, index in (
                        ("min", frame[column].idxmin()), ("max", frame[column].idxmax())
                    )
                ] if not frame.empty else [],
            },
        })
    if price_view == "candlestick":
        series = [
            {**item, "xAxisIndex": 0, "yAxisIndex": 0}
            for item in circuit_price_series(frame)
        ]
    price_legend = [item["name"] for item in series]
    series.extend([
        {
            "name": "Intraday range (%)", "type": "bar", "xAxisIndex": 1, "yAxisIndex": 1,
            "data": values("intraday_range_percent"), "itemStyle": {"color": "#3b82f6"},
            "label": {
                "show": True, "position": "top", "fontSize": 10,
                ":formatter": "p => p.value == null ? '' : p.value.toFixed(2) + '%'",
            },
            "labelLayout": {"hideOverlap": True},
            "tooltip": {
                ":valueFormatter": "value => value == null ? '-' : value.toFixed(2) + '%'",
            },
        },
        {
            "name": "Volume", "type": "bar", "xAxisIndex": 2, "yAxisIndex": 2,
            "data": [
                {"value": _number(row["volume"]),
                 "itemStyle": {"color": "#16a34a" if row["close"] >= row["open"] else "#dc2626"}}
                for _, row in frame.iterrows()
            ],
        },
    ])
    return {
        "animation": False,
        "title": [
            {"text": "OHLC candlesticks & estimated circuits (Rs.)"
             if price_view == "candlestick" else "OHLC price (Rs.)", "left": 65, "top": 8},
            {"text": "Intraday high/low range (%)", "left": 65, "top": 385},
            {"text": "Daily traded volume", "left": 65, "top": 615},
        ],
        "legend": {"data": price_legend, "top": 35},
        "tooltip": {"trigger": "axis", "confine": True, "axisPointer": {"type": "cross"}},
        "axisPointer": {"link": [{"xAxisIndex": "all"}]},
        "grid": [
            {"left": 80, "right": 40, "top": 80, "height": 260},
            {"left": 80, "right": 40, "top": 430, "height": 140},
            {"left": 80, "right": 40, "top": 660, "bottom": 90},
        ],
        "xAxis": [
            {"type": "category", "gridIndex": index, "data": days, "boundaryGap": True}
            for index in range(3)
        ],
        "yAxis": [
            {"type": "value", "gridIndex": 0, "scale": True},
            {"type": "value", "gridIndex": 1, "min": 0, "axisLabel": {"formatter": "{value}%"}},
            {"type": "value", "gridIndex": 2, "min": 0},
        ],
        "dataZoom": [
            {"type": "inside", "xAxisIndex": [0, 1, 2], "filterMode": "none",
             "start": 0, "end": 100},
            {"type": "slider", "xAxisIndex": [0, 1, 2], "filterMode": "none",
             "start": 0, "end": 100, "bottom": 15, "height": 28},
        ],
        "series": series,
    }
