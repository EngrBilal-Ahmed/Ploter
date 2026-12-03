from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import pandas as pd
from requests import RequestException

from psx_stock_tool.config import AppConfig
from psx_stock_tool.data import (
    calculate_intraday_ranges, get_stock_data, load_stock_list, save_stock_list,
)
from psx_stock_tool.database import initialize_database
from psx_stock_tool.ingestion import cache_api_prices
from psx_stock_tool.providers import PriceRouter
from psx_stock_tool.intraday import (
    intraday_chart_options, load_intraday_history, load_intraday_overview, session_rows,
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
        "volume": [100, None, 300],
    })


def write_eligibility(directory, symbols):
    eligible_file = Path(directory) / "eligible.xml"
    eligible_file.write_text(
        "<stocks>" + "".join(f"<stock><symbol_code>{symbol}</symbol_code></stock>" for symbol in symbols)
        + "</stocks>", encoding="utf-8",
    )
    return eligible_file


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
            rows = load_intraday_overview(self.database, symbols, 4)
            frames = load_intraday_history(self.database, symbols, 4)
            fetch.assert_not_called()
        self.assertEqual([row["symbol"] for row in rows], ["DEF", "ABC"])
        for row in rows:
            frame = frames[row["symbol"]]
            latest = session_rows(frame.tail(1))[0]
            self.assertEqual(row["sessions"], len(frame))
            for key in ("date", "close", "volume", "intraday_range_percent"):
                self.assertEqual(row[key], latest[key])
            self.assertAlmostEqual(row["max_range"], frame["intraday_range_percent"].max())
            self.assertAlmostEqual(row["average_range"], frame["intraday_range_percent"].mean())
        json.dumps(rows, allow_nan=False)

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
        self.assertIsNone(session_rows(frame)[1]["volume"])
        json.dumps(session_rows(frame), allow_nan=False)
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

    async def test_circuit_settings_recalculate_cached_candles_without_fetching(self):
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

            async def page():
                await build_intraday_dashboard(database)

            async with user_simulation() as user:
                ui.page("/")(page)
                await user.open("/")
                await user.should_see("1 stock(s) selected for the next plot.", retries=100)
                user.find("Plot cached charts").click()
                await user.should_see("Loaded cached history for 1 stock(s).", retries=100)
                settings = next(iter(
                    user.find("Candlestick circuit settings and limitations").elements
                ))
                self.assertTrue(settings.visible)
                user.find("Candlestick circuit settings and limitations").click()
                user.find("Circuit (%)").clear().type("20")
                user.find("Minimum move (Rs)").clear().type("2")
                user.find("History (calendar days)").clear().type("1")
                with patch("psx_stock_tool.providers.psxdata.stocks") as fetch:
                    user.find("Apply circuit settings").click()
                    await user.should_see("ABC | 2025-01-06 to 2025-01-06", retries=100)
                    fetch.assert_not_called()
                chart = next(iter(user.find(ui.echart).elements))
                self.assertEqual(chart.options["series"][0]["type"], "candlestick")
                self.assertEqual(chart.options["series"][1]["data"], [12])
                self.assertEqual(chart.options["series"][2]["data"], [8])
                user.find("Circuit (%)").clear().type("0")
                user.find("Apply circuit settings").click()
                await user.should_see("Invalid circuit or volume settings", retries=100)
                self.assertEqual(chart.options["series"][1]["data"], [12])
                user.find("Line").click()
                self.assertFalse(settings.visible)
                self.assertEqual(chart.options["series"][0]["name"], "High")
                user.find("History (calendar days)").clear().type("120")
                user.find("Plot cached charts").click()
                await user.should_see("ABC | 2025-01-02 to 2025-01-06", retries=100)
                self.assertEqual(len(chart.options["series"][0]["data"]), 3)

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
                with (
                    patch("psx_stock_tool.data.market_today", return_value=today),
                    patch("psx_stock_tool.price_sync.MARKET_CALENDAR.holidays", return_value=frozenset()),
                    patch("psx_stock_tool.price_sync.PRICE_ROUTER", PriceRouter(hosts=())),
                    patch("psx_stock_tool.providers.psxdata.stocks", return_value=current) as provider,
                ):
                    user.find("Fetch / update selected").click()
                    await user.should_see(
                        "Fetch finished. Loaded cached history for 2 stock(s).", retries=100,
                    )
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
                    VALUES (?, ?, '2025-01-03', 10, 12, 9, 11, 100, 'csv', 'now', 'now')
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


if __name__ == "__main__":
    unittest.main()
