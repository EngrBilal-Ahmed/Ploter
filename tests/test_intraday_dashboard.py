from contextlib import closing
from datetime import date, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET

import pandas as pd
from requests import RequestException

from psx_stock_tool.config import AppConfig
from psx_stock_tool.data import (
    calculate_intraday_ranges, get_stock_data, get_stock_frames, load_stock_list, save_stock_list,
)
from psx_stock_tool.database import initialize_database, save_app_setting
from psx_stock_tool.eligibility import load_reg_stock_snapshot, refresh_reg_stocks
from psx_stock_tool.ingestion import cache_api_prices
from psx_stock_tool.price_sync import FetchRange
from psx_stock_tool.providers import PriceRouter
from psx_stock_tool.intraday import (
    intraday_chart_options, load_intraday_history, load_intraday_overview, screen_intraday_overview,
)
from psx_stock_tool.stock_classifications import (
    StockClassification, load_stock_classifications, refresh_stock_classifications,
)
from psx_stock_tool.surveillance import SignalConfig, analyze_prices


ROOT = Path(__file__).resolve().parents[1]


def prices():
    return pd.DataFrame({
        "date": pd.to_datetime(["2025-01-02", "2025-01-03", "2025-01-06"]),
        "open": [10.0, 11.0, 12.0], "high": [12.0, 13.0, 14.0],
        "low": [10.0, 10.0, 10.0], "close": [11.0, 10.0, 13.0],
        "volume": [20_000, None, 30_000],
    })


def price_path(closes, *, volume=100):
    opens = [closes[0], *closes[:-1]]
    return pd.DataFrame({
        "date": pd.bdate_range("2025-01-02", periods=len(closes)),
        "open": opens, "high": list(map(max, opens, closes)), "low": list(map(min, opens, closes)),
        "close": closes, "volume": volume,
    })


def write_eligibility(directory, symbols):
    eligible_file = Path(directory) / "eligible.xml"
    eligible_file.write_text(
        "<stocks>" + "".join(f"<stock><symbol_code>{symbol}</symbol_code></stock>" for symbol in symbols)
        + "</stocks>", encoding="utf-8",
    )
    return eligible_file


def reg_response(*securities):
    root = ET.Element("eligible_data")
    listings = ET.SubElement(root, "data")
    for symbol, name in securities:
        listing = ET.SubElement(listings, "data")
        ET.SubElement(listing, "symbol_code").text = symbol
        ET.SubElement(listing, "symbol_name").text = name
    return Mock(content=ET.tostring(root, encoding="utf-8"))


def screener_response(*stocks):
    cells = "".join(
        f'<tr><td><a href="/company/{symbol}">{symbol}</a><div>NC</div></td>'
        f"<td>{sector}</td><td>{indices}</td></tr>"
        for symbol, sector, indices in stocks
    )
    return Mock(content=f"""
        <select name="sector"><option value="0807">COMMERCIAL BANKS</option>
        <option value="0804">CEMENT</option></select>
        <table id="screenerTable">
            <thead><tr><th>SYMBOL</th><th>SECTOR</th><th>LISTED IN</th></tr></thead>
            <tbody>{cells}</tbody>
        </table>
    """.encode("utf-8"))


class IntradayDataTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database = str(Path(self.directory.name) / "prices.db")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            initialize_database(connection)
            cache_api_prices(
                connection, prices(), "ABC", date(2025, 1, 1), date(2025, 1, 31),
            )

    def test_formula_matches_original_without_mutating_prices(self):
        frame = prices()
        result = calculate_intraday_ranges(frame)
        self.assertEqual(result["daily_range"].tolist(), [2, 3, 4])
        self.assertEqual(result["intraday_range_percent"].tolist(), [20, 30, 40])
        self.assertEqual(result["gain_per_rupee"].tolist(), [0.2, 0.3, 0.4])
        self.assertNotIn("daily_range", frame)
        frame.loc[0, "low"] = 0
        self.assertTrue(pd.isna(calculate_intraday_ranges(frame).iloc[0]["intraday_range_percent"]))

    def test_cache_window_ends_at_last_stored_date_and_never_fetches(self):
        with patch("psx_stock_tool.providers.psxdata.stocks") as fetch:
            frames = load_intraday_history(self.database, ["ABC", "MISSING"], 4)
            fetch.assert_not_called()
        self.assertEqual(list(frames), ["ABC"])
        self.assertEqual(
            frames["ABC"]["date"].dt.strftime("%Y-%m-%d").tolist(),
            ["2025-01-03", "2025-01-06"],
        )
        self.assertTrue(pd.isna(frames["ABC"].iloc[0]["volume"]))
        for days in (0, -1, 1.5):
            with self.assertRaises(ValueError):
                load_intraday_history(self.database, ["ABC"], days)

    def test_bulk_overview_matches_each_stocks_calendar_window(self):
        future = prices().tail(1).copy()
        future["date"] = pd.to_datetime(["2025-01-07"])
        with closing(sqlite3.connect(self.database)) as connection, connection:
            for symbol in ("ABC", "FUTURE"):
                cache_api_prices(connection, future, symbol, date(2025, 1, 7), date(2025, 1, 7))
            cache_api_prices(
                connection, prices().iloc[:1], "DEF", date(2025, 1, 1), date(2025, 1, 31),
            )
            connection.execute(
                "UPDATE stock_prices SET low = 0 WHERE symbol = 'ABC' AND date = '2025-01-03'"
            )
        with (
            patch("psx_stock_tool.intraday.market_today", return_value=date(2025, 1, 6)),
            patch("psx_stock_tool.providers.psxdata.stocks") as fetch,
        ):
            symbols = ["DEF", "MISSING", "ABC", "FUTURE", "ABC"]
            rows = load_intraday_overview(self.database, symbols, 5)
            frames = load_intraday_history(self.database, symbols, 5)
            fetch.assert_not_called()
        self.assertEqual([row["symbol"] for row in rows], ["DEF", "ABC"])
        for row in rows:
            frame = frames[row["symbol"]]
            latest = frame.iloc[-1]
            self.assertEqual(row["sessions"], len(frame))
            self.assertEqual(row["date"], latest["date"].strftime("%Y-%m-%d"))
            for key in ("close", "volume", "intraday_range_percent"):
                self.assertEqual(row[key], latest[key])
            ranges = frame["intraday_range_percent"]
            self.assertAlmostEqual(row["max_range"], ranges.max())
            self.assertAlmostEqual(row["average_range"], ranges.mean())
            self.assertAlmostEqual(row["median_range"], ranges.median())
            self.assertEqual(row["range_sessions"], ranges.count())
        json.dumps(rows, allow_nan=False)

    def test_recent_patterns_flag_distinct_price_behavior_without_price_or_volume_cutoffs(self):
        flat = price_path([5, 6])
        flat.loc[1, ["open", "low"]] = 6
        fades = price_path([5, 5, 5])
        fades.loc[1:, "high"] = 6
        cases = {
            "UP": (price_path([5, 6, 7]), {"upper_run"}),
            "DOWN": (price_path([9, 8, 7]), {"lower_run"}),
            "FLIP": (price_path([6, 7, 7, 6]), {"circuit_flip"}),
            "NOFLIP": (price_path([6, 7, 7, 7, 7, 6]), set()),
            "FLAT": (flat, {"flat_circuit"}),
            "FREQUENT": (price_path([5, 6, 6, 7, 7, 8, 8, 9]), {"frequent_circuit"}),
            "FADES": (fades, {"upper_fade"}),
            "ROUNDTRIP": (price_path([5, 5.7, 6.4, 7.1, 6.3, 5.5]), {"runup_giveback"}),
            "ROUNDTRIP_HIGH": (price_path([50, 53, 56, 61, 56, 51]), {"runup_giveback"}),
            "SMALL_REVERSAL": (price_path([50, 52, 53, 51]), set()),
            "LOCKS": (
                price_path([5, 6, 7, 6, 5], volume=100_000_000),
                {"upper_run", "lower_run", "circuit_flip", "frequent_circuit", "runup_giveback"},
            ),
            "NOREF": (price_path([6]), set()),
            "QUIET": (price_path([5, 5.2, 5, 5.1], volume=10), set()),
        }
        with closing(sqlite3.connect(self.database)) as connection, connection:
            for symbol, (frame, _) in cases.items():
                cache_api_prices(connection, frame, symbol, date(2025, 1, 1), date(2025, 1, 31))
        rows = load_intraday_overview(self.database, cases, 120)
        self.assertEqual({row["symbol"]: set(row["screen_flags"]) for row in rows}, {
            symbol: expected for symbol, (_, expected) in cases.items()
        })
        self.assertEqual(
            [row["symbol"] for row in screen_intraday_overview(rows, {"lower_run", "circuit_flip"})],
            ["UP", "NOFLIP", "FLAT", "FREQUENT", "FADES", "ROUNDTRIP", "ROUNDTRIP_HIGH",
             "SMALL_REVERSAL", "NOREF", "QUIET"],
        )

    def test_average_volume_uses_latest_20_sessions_and_counts_zero_not_missing(self):
        frame = price_path([20.0] * 23, volume=[500_000] * 3 + [None, 0] + [20_000] * 17 + [40_000])
        with closing(sqlite3.connect(self.database)) as connection, connection:
            for symbol, candles in (("RECENT", frame), ("UNKNOWN", frame.assign(volume=None))):
                cache_api_prices(connection, candles, symbol, date(2025, 1, 1), date(2025, 2, 28))

        rows = load_intraday_overview(self.database, ["RECENT", "UNKNOWN"], 120)
        self.assertEqual([row["average_volume"] for row in rows], [20_000, None])
        self.assertEqual(screen_intraday_overview(rows, (), min_average_volume=20_000), [])
        self.assertEqual(screen_intraday_overview(rows, (), min_average_volume=19_999), rows[:1])
        self.assertEqual(screen_intraday_overview(rows, ()), rows)
        latest, = load_intraday_overview(self.database, ["RECENT"], 1)
        self.assertEqual(latest["average_volume"], 40_000)

    def test_stock_progress_counts_cached_failed_and_split_work_only_once(self):
        first = date(2025, 1, 2)
        second = first + timedelta(days=1)
        last = second + timedelta(days=3)
        abc_first = FetchRange("ABC", (first, second), frozenset())
        abc_last = FetchRange("ABC", (last,), frozenset())
        def_plan = FetchRange("DEF", (first,), frozenset())
        completed = []

        def fetch_ranges(connection, plans):
            self.assertEqual(completed, ["CACHED"])
            yield FetchRange("ABC", (first,), frozenset()), None, None
            self.assertEqual(completed, ["CACHED"])
            yield def_plan, None, RuntimeError("offline")
            self.assertEqual(completed, ["CACHED", "DEF"])
            yield abc_last, None, None
            self.assertEqual(completed, ["CACHED", "DEF"])
            yield FetchRange("ABC", (second,), frozenset()), None, None

        with (
            patch("psx_stock_tool.data.plan_price_fetches", return_value=[abc_first, abc_last, def_plan]),
            patch("psx_stock_tool.data.fetch_price_ranges", side_effect=fetch_ranges),
        ):
            _, failures = get_stock_frames(
                ["ABC", "DEF", "CACHED", "ABC"], AppConfig(database_file=self.database),
                on_stock_processed=completed.append,
            )
        self.assertEqual(completed, ["CACHED", "DEF", "ABC"])
        self.assertEqual(failures, {"DEF": "offline"})

    def test_pattern_window_uses_prior_reference_but_excludes_old_events(self):
        boundary = price_path([5, 6, 7])
        boundary.loc[2, ["open", "low"]] = 7
        old = price_path([5, 6, 7] + [7] * 20)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            for symbol, frame in (("EDGE", boundary), ("OLD", old)):
                cache_api_prices(connection, frame, symbol, date(2025, 1, 1), date(2025, 2, 28))
            connection.execute("UPDATE stock_prices SET ldcp = NULL WHERE symbol = 'EDGE' AND date = '2025-01-06'")
        edge, old = load_intraday_overview(self.database, ["EDGE", "OLD"], 120)
        self.assertEqual(edge["screen_flags"], ["flat_circuit", "upper_run"])
        self.assertNotIn("upper_run", old["screen_flags"])
        one_day, = load_intraday_overview(self.database, ["EDGE"], 1)
        self.assertEqual(one_day["screen_flags"], ["flat_circuit"])

    def test_sequence_filters_do_not_bridge_missing_weekdays_or_rebased_prices(self):
        missing = price_path([5, 6, 7])
        missing.loc[2, "date"] = pd.Timestamp("2025-01-07")
        reset = price_path([5, 6, 8])
        with closing(sqlite3.connect(self.database)) as connection, connection:
            for symbol, frame in (("GAP", missing), ("RESET", reset)):
                cache_api_prices(connection, frame, symbol, date(2025, 1, 1), date(2025, 1, 31))
            connection.execute("UPDATE stock_prices SET ldcp = 7 WHERE symbol = 'RESET' AND date = '2025-01-06'")
        rows = load_intraday_overview(self.database, ["GAP", "RESET"], 120)
        self.assertEqual([row["screen_flags"] for row in rows], [[], []])

    def test_shared_axes_and_zoom_preserve_each_plot_and_json_safety(self):
        frame = calculate_intraday_ranges(prices())
        frame.loc[0, "intraday_range_percent"] = float("nan")
        options = intraday_chart_options(frame, [("low", "Low"), ("high", "High")])
        json.dumps(options, allow_nan=False)
        days = ["2025-01-02", "2025-01-03", "2025-01-06"]
        for index, axis in enumerate(options["xAxis"]):
            self.assertEqual(axis["data"], days)
            self.assertEqual(axis["gridIndex"], index)
            self.assertEqual(options["grid"][index]["left"], 80)
            self.assertEqual(options["grid"][index]["right"], 40)
        self.assertEqual(options["axisPointer"]["link"], [{"xAxisIndex": "all"}])
        self.assertTrue(options["tooltip"]["confine"])
        self.assertEqual([zoom["type"] for zoom in options["dataZoom"]], ["inside", "slider"])
        for zoom in options["dataZoom"]:
            self.assertEqual(zoom["xAxisIndex"], [0, 1, 2])
            self.assertEqual((zoom["start"], zoom["end"]), (0, 100))
        low, high, ranges, volume = options["series"]
        self.assertEqual((low["name"], high["name"]), ("Low", "High"))
        self.assertEqual(high["markPoint"]["data"][1]["coord"], ["2025-01-06", 14])
        self.assertEqual(ranges["data"], [None, 30, 40])
        self.assertEqual((ranges["xAxisIndex"], ranges["yAxisIndex"]), (1, 1))
        self.assertEqual((volume["xAxisIndex"], volume["yAxisIndex"]), (2, 2))
        self.assertEqual(volume["data"][0]["itemStyle"]["color"], "#16a34a")
        self.assertEqual(volume["data"][1]["itemStyle"]["color"], "#dc2626")
        self.assertIsNone(volume["data"][1]["value"])
        self.assertEqual(
            [series["name"] for series in intraday_chart_options(frame, [])["series"]],
            ["Intraday range (%)", "Volume"],
        )

    def test_candles_and_every_circuit_overlay_match_pump_dashboard(self):
        from psx_stock_tool.dashboard import chart_options

        frame = prices()
        frame["ldcp"] = 10.0
        frame["high"] = [11.0, 10.5, 11.0]
        frame["low"] = [9.5, 9.0, 10.0]
        frame["open"] = 10.0
        frame["close"] = [10.5, 9.0, 11.0]
        frame = calculate_intraday_ranges(analyze_prices(frame))
        options = intraday_chart_options(frame, [], price_view="candlestick")
        json.dumps(options, allow_nan=False)
        pump_prices = chart_options(frame)[0]
        self.assertEqual(options["legend"]["data"], pump_prices["legend"]["data"])
        for actual, expected in zip(options["series"][:5], pump_prices["series"]):
            self.assertEqual(actual["xAxisIndex"], 0)
            self.assertEqual(actual["yAxisIndex"], 0)
            self.assertEqual(
                {key: value for key, value in actual.items()
                 if key not in ("xAxisIndex", "yAxisIndex")},
                expected,
            )
        candles, upper, lower, upper_touch, lower_touch = options["series"][:5]
        self.assertEqual(candles["data"][0], [10, 10.5, 9.5, 11])
        self.assertEqual(candles["itemStyle"]["color"], "#16a34a")
        self.assertEqual(candles["itemStyle"]["color0"], "#dc2626")
        self.assertEqual(upper["lineStyle"]["type"], "dashed")
        self.assertEqual(lower["lineStyle"]["type"], "dashed")
        self.assertEqual(upper_touch["data"], [["2025-01-02", 11], ["2025-01-06", 11]])
        self.assertEqual(lower_touch["data"], [["2025-01-03", 9]])
        self.assertEqual((upper_touch["symbol"], lower_touch["symbol"]), ("circle", "circle"))
        self.assertEqual(upper_touch["itemStyle"]["color"], "#f59e0b")
        self.assertEqual(lower_touch["itemStyle"]["color"], "#7c3aed")
        for zoom in options["dataZoom"]:
            self.assertEqual(zoom["xAxisIndex"], [0, 1, 2])
        self.assertEqual([item["name"] for item in options["series"][5:]],
                         ["Intraday range (%)", "Volume"])
        with self.assertRaisesRegex(ValueError, "Price view"):
            intraday_chart_options(frame, [], price_view="unknown")

    def test_circuit_reference_uses_preceding_hidden_session_and_custom_rules(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "UPDATE stock_prices SET ldcp = NULL WHERE symbol = 'ABC' AND date = '2025-01-06'"
            )
        full = load_intraday_history(self.database, ["ABC"], 120)["ABC"]
        shown = load_intraday_history(self.database, ["ABC"], 1)["ABC"]
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown.iloc[0]["date"], pd.Timestamp("2025-01-06"))
        self.assertEqual(shown.iloc[0]["upper_limit"], full.iloc[-1]["upper_limit"])
        self.assertEqual(shown.iloc[0]["lower_limit"], full.iloc[-1]["lower_limit"])
        self.assertEqual(shown.iloc[0]["upper_limit"], 11)
        self.assertTrue(pd.isna(full.iloc[0]["upper_limit"]))
        options = intraday_chart_options(full, [], price_view="candlestick")
        self.assertIsNone(options["series"][1]["data"][0])
        json.dumps(options, allow_nan=False)
        custom = load_intraday_history(
            self.database, ["ABC"], 1, SignalConfig(limit_pct=20, min_move=2),
        )["ABC"]
        self.assertEqual(custom.iloc[0]["upper_limit"], 12)
        self.assertEqual(custom.iloc[0]["lower_limit"], 8)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "UPDATE stock_prices SET ldcp = 100 WHERE symbol = 'ABC' AND date = '2025-01-06'"
            )
        supplied = load_intraday_history(self.database, ["ABC"], 1)["ABC"]
        self.assertEqual(supplied.iloc[0]["upper_limit"], 110)

    def test_strict_fetch_raises_and_default_keeps_legacy_cache_fallback(self):
        today = date(2025, 1, 10)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            current = prices().iloc[:1].copy()
            current["date"] = pd.to_datetime([today])
            cache_api_prices(connection, current, "ABC", today, today)
        config = AppConfig(database_file=self.database, total_days=1, refresh_days=1)
        with (
            patch("psx_stock_tool.data.market_today", return_value=today),
            patch("psx_stock_tool.price_sync.MARKET_CALENDAR.holidays", return_value=frozenset()),
            patch("psx_stock_tool.price_sync.PRICE_ROUTER", PriceRouter(hosts=())),
            patch("psx_stock_tool.providers.psxdata.stocks", side_effect=RuntimeError("offline")),
        ):
            with self.assertRaisesRegex(RuntimeError, "offline"):
                get_stock_data("ABC", config, raise_on_download_error=True)
            self.assertFalse(get_stock_data("ABC", config).empty)

    def test_independent_launcher_help(self):
        result = subprocess.run(
            [sys.executable, str(ROOT / "IntradayDashboard.py"), "--help"],
            cwd=self.directory.name, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for option in ("--database", "--eligible-file", "--port", "--no-browser"):
            self.assertIn(option, result.stdout)

    def test_classification_cache_replaces_valid_snapshot_only(self):
        self.assertIsNone(load_stock_classifications(self.database))
        with patch(
            "psx_stock_tool.stock_classifications.requests.get",
            return_value=screener_response(("ABC", "0807", "kse100, ALLSHR,KSE100"), ("DEF", "0804", "")),
        ) as fetch:
            snapshot = refresh_stock_classifications(self.database)
        self.assertEqual(fetch.call_args.args[0], "https://dps.psx.com.pk/screener")
        self.assertEqual(snapshot.stocks, {
            "ABC": StockClassification("COMMERCIAL BANKS", ("ALLSHR", "KSE100")),
            "DEF": StockClassification("CEMENT", ()),
        })
        self.assertEqual(load_stock_classifications(self.database), snapshot)
        with patch(
            "psx_stock_tool.stock_classifications.requests.get",
            return_value=screener_response(),
        ):
            with self.assertRaisesRegex(ValueError, "did not return sector and index memberships"):
                refresh_stock_classifications(self.database)
        self.assertEqual(load_stock_classifications(self.database), snapshot)
        with patch(
            "psx_stock_tool.stock_classifications.requests.get",
            return_value=screener_response(("ABC", "0804", "ALLSHR")),
        ):
            updated = refresh_stock_classifications(self.database)
        self.assertEqual(load_stock_classifications(self.database), updated)
        self.assertEqual(updated.stocks, {"ABC": StockClassification("CEMENT", ("ALLSHR",))})

    def test_eligible_refresh_keeps_regular_stock_and_fund_listings(self):
        eligible = {
            "786": "786 Investments Limited",
            "HCAR": "Honda Atlas Cars (Pakistan) Limited",
            "POWER": "Power Cement Limited",
            "ANLNV": "Azgard Nine Non-Voting Ordinary Shares",
            "RIGHTCO": "Right Choice Limited",
            "ACIETF": "Alfalah Consumer Index (ETF)",
            "SUKUKETF": "Example Government Sukuk ETF",
            "DCR": "Dolmen City REIT",
            "HGFA": "HBL Growth Fund",
            "ORM": "Orient Rental Mod",
        }
        response = reg_response(
            *eligible.items(),
            ("HCAR-DEC", "Honda Atlas Cars (Pakistan) Limited"),
            ("HCAR-CJAN", "Honda Atlas Cars (Pakistan) Limited"),
            ("ASICR2", "Asia Insurance Company Limited Right"),
            ("STLR", "Supernet Technologies Limited.(Right)"),
            ("DCRR", "Dolmen City REIT Right"),
            ("ASLCPS", "Aisha Steel Convt (Pref) Right"),
            ("AGLNCPS", "Agritech Non-Voting (Pref) Class A"),
            ("POWERPS", "Power Cement (Pref)"),
            ("AKBLTFC6", "Askari Bank(TFC6)"),
            ("EXSUKUK", "Example Government Sukuk"),
            ("GEMPACRA", "The Pakistan Credit Rating Agency Ltd"),
        )
        with patch("psx_stock_tool.eligibility.requests.get", return_value=response) as fetch:
            snapshot = refresh_reg_stocks(self.database)
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0], "https://dps.psx.com.pk/data/eligible-scrips/REG.xml")
        response.raise_for_status.assert_called_once_with()
        self.assertEqual(snapshot.stocks, eligible)
        self.assertEqual(load_reg_stock_snapshot(self.database), snapshot)

    def test_failed_eligible_refresh_keeps_the_last_valid_snapshot(self):
        with patch("psx_stock_tool.eligibility.requests.get", return_value=reg_response(("HCAR", "Honda Atlas Cars"))):
            snapshot = refresh_reg_stocks(self.database)
        for response, error_type in (
            (Mock(content=b"<html>Not the REG feed</html>"), ValueError),
            (Mock(content=b"<eligible_data>"), ET.ParseError),
            (reg_response(), ValueError),
            (reg_response(("HCAR-DEC", "Honda Atlas Cars")), ValueError),
            (reg_response(("HCAR", "Honda Atlas Cars"), ("POWERPS", "")), ValueError),
        ):
            with self.subTest(content=response.content), patch(
                "psx_stock_tool.eligibility.requests.get", return_value=response,
            ):
                with self.assertRaises(error_type):
                    refresh_reg_stocks(self.database)
                self.assertEqual(load_reg_stock_snapshot(self.database), snapshot)


class IntradayInteractionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # NiceGUI's global reset requires its test-mode storage path under unittest too.
        test_mode = patch("nicegui.helpers.is_pytest", return_value=True)
        test_mode.start()
        self.addCleanup(test_mode.stop)

    async def test_stock_lists_display_inline_and_chart_choices_are_alphabetical(self):
        from nicegui import ui
        from nicegui.testing import user_simulation
        from psx_stock_tool.intraday_dashboard import build_intraday_dashboard

        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "prices.db")
            save_stock_list("def\nabc\tDEF", database)
            with closing(sqlite3.connect(database)) as connection, connection:
                for symbol in ("DEF", "ABC"):
                    cache_api_prices(
                        connection, prices(), symbol, date(2025, 1, 1), date(2025, 1, 31),
                    )

            async def page():
                await build_intraday_dashboard(database)

            async with user_simulation() as user:
                ui.page("/")(page)
                await user.open("/")
                await user.should_see("2 stock(s) selected for the next plot.", retries=100)
                await user.should_see("No stock plotted.")
                user.find("Plot cached charts").click()
                await user.should_see("Loaded cached history for 2 stock(s).", retries=100)
                stock_input = next(iter(user.find("Stock list").elements))
                selection = next(iter(user.find("Stock to chart").elements))
                self.assertEqual(stock_input.value, "DEF, ABC")
                self.assertEqual(stock_input.props["rows"], "1")
                self.assertTrue(stock_input.props["autogrow"])
                self.assertEqual(selection.options, ["ABC", "DEF"])
                self.assertEqual(selection.value, "ABC")
                user.find("Stock to chart").trigger(
                    "update:modelValue", {"value": 1, "label": "DEF"},
                )
                await user.should_see("DEF | 2025-01-02 to 2025-01-06", retries=100)
                user.find("Stock list").trigger(
                    "update:value", "def,\r\nabc\tABC\nMISSING\n",
                )
                self.assertEqual(stock_input.value, "DEF, ABC, MISSING, ")
                user.find("Stock list").trigger("blur")
                self.assertEqual(stock_input.value, "DEF, ABC, MISSING")
                with patch("psx_stock_tool.intraday_dashboard.load_intraday_overview") as load:
                    user.find("Apply stock list").click()
                    await user.should_see("Stock list saved.", retries=100)
                    load.assert_not_called()
                user.find("Plot cached charts").click()
                await user.should_see("No stored data: MISSING.", retries=100)
                self.assertEqual(load_stock_list(database), "DEF, ABC, MISSING")
                self.assertEqual(selection.options, ["ABC", "DEF"])
                self.assertEqual(selection.value, "DEF")
                user.find("Stock list").trigger("update:value", "abc, def,abc")
                user.find("Stock list").trigger("blur")
                self.assertEqual(stock_input.value, "ABC, DEF")

    async def test_cached_chart_stock_switch_settings_and_empty_history(self):
        from nicegui import ui
        from nicegui.testing import user_simulation
        from psx_stock_tool.intraday_dashboard import build_intraday_dashboard

        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "prices.db")
            save_stock_list("ABC\nDEF", database)
            with closing(sqlite3.connect(database)) as connection, connection:
                for symbol in ("ABC", "DEF"):
                    cache_api_prices(
                        connection, prices(), symbol, date(2025, 1, 1), date(2025, 1, 31),
                    )

            async def page():
                await build_intraday_dashboard(database)

            async with user_simulation() as user:
                ui.page("/")(page)
                with patch("psx_stock_tool.providers.psxdata.stocks") as fetch:
                    await user.open("/")
                    await user.should_see("2 stock(s) selected for the next plot.", retries=100)
                    user.find("Line").click()
                    user.find("Plot cached charts").click()
                    await user.should_see("Loaded cached history for 2 stock(s).", retries=100)
                    fetch.assert_not_called()
                await user.should_see("ABC | 2025-01-02 to 2025-01-06")
                chart = next(iter(user.find(ui.echart).elements))
                self.assertEqual(
                    [series["name"] for series in chart.options["series"]],
                    ["High", "Low", "Intraday range (%)", "Volume"],
                )
                original_bars = chart.options["series"][-2:]
                with patch("psx_stock_tool.intraday_dashboard.load_intraday_history") as load:
                    user.find("Candlesticks").click()
                    self.assertEqual(chart.options["series"][0]["type"], "candlestick")
                    self.assertEqual(chart.options["series"][0]["data"][0], [10, 11, 10, 12])
                    self.assertEqual(
                        [item["name"] for item in chart.options["series"][:5]],
                        ["OHLC", "Upper estimate", "Lower estimate", "Upper touch", "Lower touch"],
                    )
                    self.assertEqual(chart.options["series"][-2:], original_bars)
                    user.find(ui.echart).trigger(
                        "chart:datazoom", {"batch": [{"start": 25, "end": 75}]},
                    )
                    user.find("Line").click()
                    load.assert_not_called()
                self.assertEqual(
                    [series["name"] for series in chart.options["series"]],
                    ["High", "Low", "Intraday range (%)", "Volume"],
                )
                self.assertTrue(all(
                    (zoom["start"], zoom["end"]) == (25, 75)
                    for zoom in chart.options["dataZoom"]
                ))
                user.find("Stock to chart").trigger(
                    "update:modelValue", {"value": 1, "label": "DEF"},
                )
                await user.should_see("DEF | 2025-01-02 to 2025-01-06")
                user.find("High").click()
                self.assertEqual(
                    [series["name"] for series in chart.options["series"]],
                    ["Low", "Intraday range (%)", "Volume"],
                )
                user.find("History (calendar days)").clear().type("1")
                user.find("Plot cached charts").click()
                await user.should_see("DEF | 2025-01-06 to 2025-01-06", retries=100)
                self.assertEqual(chart.options["xAxis"][0]["data"], ["2025-01-06"])
                user.find("History (calendar days)").clear().type("1.5")
                user.find("Plot cached charts").click()
                await user.should_see("History must be a whole number of at least 1.", retries=100)
                user.find("History (calendar days)").clear().type("120")
                user.find("Stock list").clear().type("MISSING")
                user.find("Apply stock list").click()
                await user.should_see("Stock list saved.", retries=100)
                user.find("Plot cached charts").click()
                await user.should_see("No stored data: MISSING.", retries=100)
                self.assertEqual(chart.options, {})
                self.assertEqual(load_stock_list(database), "MISSING")
                self.assertTrue(all(not table.rows for table in user.find(ui.table).elements))

    async def test_candlestick_view_keeps_fixed_circuits_without_settings_or_daily_table(self):
        from nicegui import ui
        from nicegui.testing import user_simulation
        from psx_stock_tool.intraday_dashboard import build_intraday_dashboard

        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "prices.db")
            save_stock_list("ABC", database)
            with closing(sqlite3.connect(database)) as connection, connection:
                cache_api_prices(
                    connection, prices(), "ABC", date(2025, 1, 1), date(2025, 1, 31),
                )
                connection.execute(
                    "UPDATE stock_prices SET ldcp = 5 WHERE symbol = 'ABC' AND date = '2025-01-06'"
                )

            async def page():
                await build_intraday_dashboard(database)

            async with user_simulation() as user:
                ui.page("/")(page)
                await user.open("/")
                await user.should_see("1 stock(s) selected for the next plot.", retries=100)
                user.find("Plot cached charts").click()
                await user.should_see("Loaded cached history for 1 stock(s).", retries=100)
                await user.should_not_see("Candlestick circuit settings and limitations")
                await user.should_not_see("Daily session details (newest first)")
                self.assertEqual(len(user.find(ui.table).elements), 1)
                chart = next(iter(user.find(ui.echart).elements))
                candles, upper, lower = chart.options["series"][:3]
                self.assertEqual(candles["type"], "candlestick")
                self.assertEqual(upper["data"], [None, 12.1, 6])
                self.assertEqual(lower["data"], [None, 9.9, 4])

    async def test_fetch_reports_failures_keeps_cache_and_processes_other_stocks(self):
        from nicegui import ui
        from nicegui.testing import user_simulation
        from psx_stock_tool.intraday_dashboard import build_intraday_dashboard

        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "prices.db")
            save_stock_list("ABC, DEF", database)
            with closing(sqlite3.connect(database)) as connection, connection:
                cache_api_prices(
                    connection, prices(), "ABC", date(2025, 1, 1), date(2025, 1, 31),
                )

            async def page():
                await build_intraday_dashboard(database)

            async with user_simulation() as user:
                ui.page("/")(page)
                await user.open("/")
                await user.should_see("2 stock(s) selected for the next plot.", retries=100)
                user.find("Plot cached charts").click()
                await user.should_see("Loaded cached history for 1 stock(s).", retries=100)
                user.find("Refresh recent days").clear().type("7")
                with patch(
                    "psx_stock_tool.intraday_dashboard.get_stock_frames",
                    return_value=({"ABC": pd.DataFrame(), "DEF": pd.DataFrame()}, {"ABC": "offline"}),
                ) as fetch:
                    user.find("Fetch / update selected").click()
                    await user.should_see("Fetch finished with 2 error(s) / empty result(s).", retries=100)
                self.assertEqual(fetch.call_args.args[0], ["ABC", "DEF"])
                self.assertEqual(fetch.call_args.args[1].refresh_days, 7)
                error_box = next(
                    element for element in user.find(ui.textarea).elements
                    if element.props["label"] == "Fetch errors / empty responses"
                )
                self.assertTrue(error_box.visible)
                self.assertIn("ABC: offline", error_box.value)
                self.assertIn("DEF: no candles", error_box.value)
                await user.should_see("ABC | 2025-01-02 to 2025-01-06")
                chart = next(iter(user.find(ui.echart).elements))
                self.assertEqual(len(chart.options["xAxis"][0]["data"]), 3)
                current = prices().tail(1).copy()
                today = date(2025, 1, 10)
                current["date"] = pd.to_datetime([today])
                release_slow_stock = Event()

                def download(symbol, **kwargs):
                    if symbol == "DEF" and not release_slow_stock.wait(timeout=10):
                        raise AssertionError("The dashboard did not show progress before the second stock finished.")
                    return current

                with (
                    patch("psx_stock_tool.data.market_today", return_value=today),
                    patch("psx_stock_tool.price_sync.MARKET_CALENDAR.holidays", return_value=frozenset()),
                    patch("psx_stock_tool.price_sync.PRICE_ROUTER", PriceRouter(hosts=())),
                    patch("psx_stock_tool.providers.psxdata.stocks", side_effect=download) as provider,
                ):
                    user.find("Fetch / update selected").click()
                    try:
                        await user.should_see("1 / 2 stocks processed", retries=100)
                        progress = next(iter(user.find(ui.linear_progress).elements))
                        self.assertTrue(progress.visible)
                        self.assertEqual(progress.value, 0.5)
                    finally:
                        release_slow_stock.set()
                    await user.should_see(
                        "Fetch finished. Loaded cached history for 2 stock(s).", retries=100,
                    )
                self.assertFalse(progress.visible)
                self.assertEqual({call.args[0] for call in provider.call_args_list}, {"ABC", "DEF"})
                self.assertFalse(error_box.visible)
                self.assertEqual(
                    chart.options["xAxis"][0]["data"][-1], today.isoformat(),
                )

    async def test_large_saved_list_opens_before_plotting_all_eligible_stocks(self):
        from nicegui import ui
        from nicegui.testing import user_simulation
        from psx_stock_tool.intraday_dashboard import build_intraday_dashboard

        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "prices.db")
            symbols = [f"STK{i:03d}" for i in range(525)]
            eligible_file = write_eligibility(directory, symbols)
            save_stock_list(", ".join([*symbols[:520], "CUSTOM"]), database)
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.executemany(
                    """
                    INSERT INTO stock_prices
                        (id, symbol, date, open, high, low, close, volume, source, updated_at, fetched_at)
                    VALUES (?, ?, '2025-01-03', 10, 12, 9, 11, 20000, 'csv', 'now', 'now')
                    """, enumerate([*symbols, "CUSTOM"]),
                )

            async def page():
                await build_intraday_dashboard(database, eligible_file)

            async with user_simulation() as user:
                ui.page("/")(page)
                with (
                    patch(
                        "psx_stock_tool.intraday_dashboard.load_intraday_overview", wraps=load_intraday_overview,
                    ) as overview,
                    patch(
                        "psx_stock_tool.intraday_dashboard.load_intraday_history", wraps=load_intraday_history,
                    ) as history,
                    patch("psx_stock_tool.stock_classifications.requests.get") as fetch,
                ):
                    await user.open("/")
                    await user.should_see("521 stock(s) selected for the next plot.", retries=100)
                    chart = next(iter(user.find(ui.echart).elements))
                    self.assertEqual(chart.options, {})
                    user.find("All eligible stocks").click()
                    await user.should_see("525 stock(s) selected for the next plot.")
                    overview.assert_not_called()
                    history.assert_not_called()
                    user.find("Plot cached charts").click()
                    await user.should_see("Loaded cached history for 525 stock(s).", retries=100)
                    self.assertEqual(overview.call_args.args[1], symbols)
                    self.assertEqual(history.call_args.args[1], [symbols[0]])
                    self.assertEqual(history.call_count, 1)
                    selection = next(iter(user.find("Stock to chart").elements))
                    self.assertEqual(selection.options, symbols)
                    self.assertEqual(chart.options["xAxis"][0]["data"], ["2025-01-03"])
                    user.find("Stock to chart").trigger(
                        "update:modelValue", {"value": 524, "label": symbols[-1]},
                    )
                    await user.should_see(f"{symbols[-1]} | 2025-01-03", retries=100)
                    self.assertEqual(history.call_args.args[1], [symbols[-1]])
                    fetch.assert_not_called()

    async def test_scope_filters_and_classification_refresh_are_independent_of_plotting(self):
        from nicegui import ui
        from nicegui.testing import user_simulation
        from psx_stock_tool.intraday_dashboard import build_intraday_dashboard

        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "prices.db")
            eligible_file = write_eligibility(directory, ["ABC", "DEF", "GHI"])
            save_stock_list("OUTSIDE", database)
            with closing(sqlite3.connect(database)) as connection, connection:
                for symbol in ("ABC", "DEF", "GHI", "OUTSIDE"):
                    cache_api_prices(
                        connection, prices(), symbol, date(2025, 1, 1), date(2025, 1, 31),
                    )

            async def page():
                await build_intraday_dashboard(database, eligible_file)

            async with user_simulation() as user:
                ui.page("/")(page)
                await user.open("/")
                await user.should_see("Click Refresh sectors & indices to load PSX classifications.", retries=100)
                index = next(iter(user.find(kind=ui.select, content="Index").elements))
                sector = next(iter(user.find(kind=ui.select, content="Sector").elements))
                self.assertFalse(index.enabled)
                response = screener_response(
                    ("ABC", "0807", "KSE100"), ("DEF", "0804", "KSE100"),
                    ("GHI", "0804", "KSE30"), ("OUTSIDE", "0807", "KSE100"),
                )
                with (
                    patch("psx_stock_tool.stock_classifications.requests.get", return_value=response),
                    patch("psx_stock_tool.intraday_dashboard.load_intraday_overview") as overview,
                    patch("psx_stock_tool.intraday_dashboard.get_stock_frames") as fetch_prices,
                ):
                    user.find("Refresh sectors & indices").click()
                    await user.should_see("Matched 3 of 3 eligible stocks.", retries=100)
                    overview.assert_not_called()
                    fetch_prices.assert_not_called()
                self.assertEqual(index.options, ["KSE100", "KSE30"])
                self.assertEqual(sector.options, ["CEMENT", "COMMERCIAL BANKS"])
                user.find(kind=ui.select, content="Index").trigger(
                    "update:modelValue", {"value": 0, "label": "KSE100"},
                )
                await user.should_see("2 stock(s) selected for the next plot.")
                await user.should_see("No stock plotted.")
                user.find("Plot cached charts").click()
                await user.should_see("Loaded cached history for 2 stock(s).", retries=100)
                watch = next(table for table in user.find(ui.table).elements if table.props["row-key"] == "symbol")
                self.assertEqual(
                    [(row["symbol"], row["sector"], row["indices"]) for row in watch.rows],
                    [("ABC", "COMMERCIAL BANKS", "KSE100"), ("DEF", "CEMENT", "KSE100")],
                )
                user.find(kind=ui.select, content="Sector").trigger(
                    "update:modelValue", {"value": 0, "label": "CEMENT"},
                )
                self.assertIsNone(index.value)
                self.assertEqual([row["symbol"] for row in watch.rows], ["ABC", "DEF"])
                with patch("psx_stock_tool.intraday_dashboard.get_stock_frames", return_value=({}, {})) as fetch:
                    user.find("Fetch / update selected").click()
                    await user.should_see("Fetch finished. Loaded cached history for 2 stock(s).", retries=100)
                    self.assertEqual(fetch.call_args.args[0], ["DEF", "GHI"])
                self.assertEqual([row["symbol"] for row in watch.rows], ["DEF", "GHI"])

                with patch(
                    "psx_stock_tool.stock_classifications.requests.get", side_effect=RequestException("offline"),
                ):
                    user.find("Refresh sectors & indices").click()
                    await user.should_see("Keeping cached classifications.", retries=100)
                self.assertEqual(sector.value, "CEMENT")
                self.assertEqual(load_stock_classifications(database).stocks["DEF"].sector, "CEMENT")
                with patch(
                    "psx_stock_tool.stock_classifications.requests.get",
                    return_value=screener_response(("DEF", "0807", "KSE30"), ("GHI", "0807", "KSE30")),
                ):
                    user.find("Refresh sectors & indices").click()
                    await user.should_see("The previous filter is no longer available and was cleared.", retries=100)
                self.assertIsNone(sector.value)
                self.assertEqual(index.options, ["KSE30"])
                self.assertEqual([row["sector"] for row in watch.rows], ["COMMERCIAL BANKS"] * 2)
                self.assertEqual(load_stock_list(database), "OUTSIDE")
                with patch("psx_stock_tool.stock_classifications.requests.get") as fetch:
                    await user.open("/")
                    await user.should_see("Matched 2 of 3 eligible stocks.", retries=100)
                    index = next(iter(user.find(kind=ui.select, content="Index").elements))
                    self.assertEqual(index.options, ["KSE30"])
                    fetch.assert_not_called()
                await user.should_see("No stock plotted.")

    async def test_refresh_eligible_stocks_updates_scopes_and_restores_cached_list_offline(self):
        from nicegui import ui
        from nicegui.testing import user_simulation
        from psx_stock_tool.intraday_dashboard import build_intraday_dashboard

        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "prices.db")
            eligible_file = Path(directory) / "eligible.xml"
            local_xml = reg_response(
                ("OLD", "Old Company"), ("OLDR", "Old Company Right"),
                ("ACIETF", "Alfalah Consumer Index (ETF)"),
            ).content
            eligible_file.write_bytes(local_xml)
            save_stock_list("PERSONAL", database)
            save_app_setting(database, "psx_intraday_reg_stocks", json.dumps({
                "updated_at": "2025-01-01T00:00:00+00:00", "stocks": {"OLD": "Old Company"},
            }))
            classifications = screener_response(
                ("OLD", "0804", "OLDINDEX"), ("OLDR", "0804", "OLDINDEX"),
                ("NEW", "0807", "NEWINDEX"), ("DCR", "REAL ESTATE INVESTMENT TRUST", "NEWINDEX"),
                ("NEWR", "0807", "OTHERINDEX"),
            )
            with patch("psx_stock_tool.stock_classifications.requests.get", return_value=classifications):
                refresh_stock_classifications(database)

            async def page():
                await build_intraday_dashboard(database, eligible_file)

            async with user_simulation() as user:
                ui.page("/")(page)
                await user.open("/")
                await user.should_see("2 local REG stock(s).", retries=100)
                index = next(iter(user.find(kind=ui.select, content="Index").elements))
                sector = next(iter(user.find(kind=ui.select, content="Sector").elements))
                user.find(kind=ui.select, content="Index").trigger(
                    "update:modelValue", {"value": 0, "label": "OLDINDEX"},
                )
                self.assertEqual(index.value, "OLDINDEX")
                response = reg_response(
                    ("NEW", "New Company"), ("ACIETF", "Alfalah Consumer Index (ETF)"), ("DCR", "Dolmen City REIT"),
                    ("NEWR", "New Company (Right)"), ("NEW-JAN", "New Company"),
                )
                with (
                    patch("psx_stock_tool.eligibility.requests.get", return_value=response) as download,
                    patch("psx_stock_tool.intraday_dashboard.load_intraday_overview") as overview,
                    patch("psx_stock_tool.intraday_dashboard.get_stock_frames") as fetch,
                ):
                    user.find("Refresh eligible stocks").click()
                    await user.should_see("3 eligible REG listing(s).", retries=100)
                    download.assert_called_once()
                    overview.assert_not_called()
                    fetch.assert_not_called()
                self.assertIsNone(index.value)
                self.assertEqual(index.options, ["NEWINDEX"])
                self.assertEqual(sector.options, ["COMMERCIAL BANKS", "REAL ESTATE INVESTMENT TRUST"])
                await user.should_see("The previous filter is no longer available and was cleared.")
                user.find("All eligible stocks").click()
                await user.should_see("3 stock(s) selected for the next plot.")
                with patch("psx_stock_tool.intraday_dashboard.load_intraday_overview", return_value=[]) as overview:
                    user.find("Plot cached charts").click()
                    await user.should_see("No stored data: ACIETF, DCR, NEW.", retries=100)
                    self.assertEqual(overview.call_args.args[1], ["ACIETF", "DCR", "NEW"])

                with patch("psx_stock_tool.eligibility.requests.get", side_effect=RequestException("offline")) as fetch:
                    user.find("Refresh eligible stocks").click()
                    await user.should_see("Keeping the current REG stock list.", retries=100)
                    await user.should_see("3 stock(s) selected for the next plot.")
                    await user.open("/")
                    await user.should_see("3 eligible REG listing(s).", retries=100)
                    await user.should_see("Matched 2 of 3 eligible stocks.", retries=100)
                    fetch.assert_called_once()
                self.assertEqual(eligible_file.read_bytes(), local_xml)
                self.assertEqual(load_stock_list(database), "PERSONAL")

    async def test_comparison_screens_update_loaded_rows_and_chart_choices(self):
        from nicegui import ui
        from nicegui.testing import user_simulation
        from psx_stock_tool.intraday_dashboard import build_intraday_dashboard

        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "prices.db")
            save_stock_list("LOCKS, LOWPRICE, SPIKE, STEADY, MISSING", database)
            steady = pd.DataFrame({
                "date": pd.bdate_range("2025-01-02", periods=12),
                "open": 20.0, "high": 20.4, "low": 20.0, "close": 20.0, "volume": 60_000,
            })
            spike = steady.copy()
            spike.loc[spike.index[-1], ["low", "high"]] = [18.0, 22.0]
            samples = {
                "LOCKS": price_path([5, 6, 7, 6, 5], volume=100_000_000),
                "LOWPRICE": steady.assign(open=5.0, high=5.4, low=5.0, close=5.0, volume=100),
                "SPIKE": spike,
                "STEADY": steady,
            }
            with closing(sqlite3.connect(database)) as connection, connection:
                for symbol, frame in samples.items():
                    cache_api_prices(connection, frame, symbol, date(2025, 1, 1), date(2025, 1, 31))

            async def page():
                await build_intraday_dashboard(database)

            async with user_simulation() as user:
                ui.page("/")(page)
                await user.open("/")
                await user.should_see("5 stock(s) selected for the next plot.", retries=100)
                user.find("Minimum average volume (shares)").clear()
                user.find("Plot cached charts").click()
                await user.should_see("Loaded cached history for 4 stock(s). No stored data: MISSING.", retries=100)
                watch = next(iter(user.find(ui.table).elements))
                selection = next(iter(user.find("Stock to chart").elements))
                chart = next(iter(user.find(ui.echart).elements))

                def assert_results(*symbols):
                    self.assertEqual([row["symbol"] for row in watch.rows], list(symbols))
                    self.assertEqual(selection.options, list(symbols))

                def toggle(label):
                    user.find(kind=ui.checkbox, content=label).click()

                assert_results("LOCKS", "LOWPRICE", "SPIKE", "STEADY")
                self.assertEqual(watch.props["columns"][-1]["name"], "indices")
                self.assertIn("Consecutive lower closes", watch.rows[0]["screen_labels"])
                self.assertEqual(watch.rows[0]["volume"], 100_000_000)
                self.assertEqual(watch.rows[2]["median_range"], watch.rows[3]["median_range"])
                self.assertGreater(watch.rows[2]["average_range"], watch.rows[3]["average_range"])
                self.assertEqual(selection.value, "LOCKS")
                with (
                    patch("psx_stock_tool.intraday_dashboard.load_intraday_overview") as overview,
                    patch("psx_stock_tool.intraday_dashboard.load_intraday_history") as history,
                ):
                    toggle("Consecutive upper closes")
                    assert_results("LOWPRICE", "SPIKE", "STEADY")
                    self.assertIsNone(selection.value)
                    self.assertEqual(chart.options, {})
                    toggle("Consecutive upper closes")
                    assert_results("LOCKS", "LOWPRICE", "SPIKE", "STEADY")
                    toggle("Consecutive lower closes")
                    assert_results("LOWPRICE", "SPIKE", "STEADY")
                    for label in (
                        "Consecutive upper closes", "Upper/lower circuit flips", "Frequent circuit closes",
                        "Near-flat limit candles", "Repeated failed upper touches", "Run-up and sharp giveback",
                        "Spike-driven averages",
                    ):
                        toggle(label)
                    assert_results("LOWPRICE", "STEADY")
                    await user.should_see("Showing 2 of 4 loaded stock(s).")
                    overview.assert_not_called()
                    history.assert_not_called()
                user.find("Stock to chart").trigger("update:modelValue", {"value": 0, "label": "LOWPRICE"})
                await user.should_see("LOWPRICE | 2025-01-02", retries=100)
                toggle("Spike-driven averages")
                assert_results("LOWPRICE", "SPIKE", "STEADY")
                self.assertEqual(selection.value, "LOWPRICE")
                self.assertEqual(chart.options["xAxis"][0]["data"][0], "2025-01-02")

                toggle("Spike-driven averages")
                user.find("History (calendar days)").clear().type("1")
                user.find("Plot cached charts").click()
                await user.should_see("LOWPRICE | 2025-01-17 to 2025-01-17", retries=100)
                assert_results("LOCKS", "LOWPRICE", "SPIKE", "STEADY")

    async def test_minimum_volume_filters_cached_results_and_can_be_cleared(self):
        from nicegui import ui
        from nicegui.testing import user_simulation
        from psx_stock_tool.intraday_dashboard import build_intraday_dashboard

        with TemporaryDirectory() as directory:
            database = str(Path(directory) / "prices.db")
            save_stock_list("ABOVE, EQUAL, LOW, UNKNOWN", database)
            with closing(sqlite3.connect(database)) as connection, connection:
                for symbol, volume in (("ABOVE", 10_001), ("EQUAL", 10_000), ("LOW", 5_000), ("UNKNOWN", None)):
                    cache_api_prices(
                        connection, prices().assign(volume=volume), symbol, date(2025, 1, 1), date(2025, 1, 31),
                    )

            async def page():
                await build_intraday_dashboard(database)

            async with user_simulation() as user:
                ui.page("/")(page)
                await user.open("/")
                await user.should_see("4 stock(s) selected for the next plot.", retries=100)
                user.find("Plot cached charts").click()
                await user.should_see("Showing 1 of 4 loaded stock(s).", retries=100)
                watch = next(iter(user.find(ui.table).elements))
                field = user.find("Minimum average volume (shares)")
                self.assertEqual(next(iter(field.elements)).value, "10,000")
                self.assertEqual([(row["symbol"], row["average_volume"]) for row in watch.rows], [("ABOVE", 10_001)])
                selection = next(iter(user.find("Stock to chart").elements))
                self.assertEqual(selection.options, ["ABOVE"])
                with patch("psx_stock_tool.intraday_dashboard.load_intraday_overview") as overview:
                    field.clear().type("5K")
                    self.assertEqual(selection.options, ["ABOVE", "EQUAL"])
                    field.trigger("update:value", "-1")
                    self.assertIn("previous filter is still active", next(iter(field.elements)).error)
                    self.assertEqual(selection.options, ["ABOVE", "EQUAL"])
                    field.clear()
                    self.assertEqual(selection.options, ["ABOVE", "EQUAL", "LOW", "UNKNOWN"])
                    self.assertIsNone(watch.rows[-1]["average_volume"])
                    overview.assert_not_called()


if __name__ == "__main__":
    unittest.main()
