from datetime import date, datetime, timedelta, timezone
import sqlite3
from threading import Barrier, get_ident
import unittest
from unittest.mock import Mock, patch

import pandas as pd
import requests

from psx_stock_tool.database import initialize_database
from psx_stock_tool.ingestion import cache_api_prices, normalize_price_data
from psx_stock_tool.market_calendar import MarketCalendar, _parse_holidays
from psx_stock_tool.price_sync import FetchRange, _lens_batches, fetch_price_ranges, plan_price_fetches
from psx_stock_tool.providers import PSXLensClient, PriceDownload, PriceRouter


START = date(2025, 1, 2)
FRIDAY = date(2025, 1, 3)
MONDAY = date(2025, 1, 6)
END = date(2025, 1, 7)
PKT = timezone(timedelta(hours=5))


def prices(*days, close=10):
    return pd.DataFrame([
        {"date": day, "open": close, "high": close, "low": close, "close": close, "volume": 10}
        for day in days
    ])


class RoutingTests(unittest.TestCase):
    def test_prefers_faster_measured_host_without_using_fallback(self):
        router = PriceRouter(("initial", "alternate"))
        clock = [1.0]

        def chart(host, symbol, start, end):
            clock[0] += 5.0 if host == "initial" else 0.1
            return prices(start)

        with (
            patch("psx_stock_tool.providers.monotonic", side_effect=lambda: clock[0]),
            patch("psx_stock_tool.providers._yahoo_prices", side_effect=chart) as primary,
            patch("psx_stock_tool.providers.psxdata.stocks") as fallback,
        ):
            for _ in range(3):
                result = router.fetch("SYS", (FRIDAY,))
                self.assertIn("yahoo_finance", result.frames)
                self.assertIsNone(result.error)
            self.assertEqual([call.args[0] for call in primary.call_args_list],
                             ["initial", "alternate", "alternate"])
            fallback.assert_not_called()

    def test_fallback_fills_only_missing_days_without_replacing_primary_data(self):
        router = PriceRouter(("fast",))
        with (
            patch("psx_stock_tool.providers._yahoo_prices", return_value=prices(START, FRIDAY)),
            patch("psx_stock_tool.providers.psxdata.stocks", return_value=prices(FRIDAY, MONDAY, close=11)) as fallback,
        ):
            result = router.fetch("SYS", (FRIDAY, MONDAY, END))
        fallback.assert_called_once_with("SYS", start=MONDAY, end=END, cache=False)
        self.assertEqual(result.frames["yahoo_finance"]["date"].tolist(), [FRIDAY.isoformat()])
        self.assertEqual(result.frames["psxdata_api"]["date"].tolist(), [MONDAY.isoformat()])
        self.assertEqual(result.checked, {END})
        self.assertIsNone(result.error)

    def test_rate_limit_stops_requests_to_both_mirrors(self):
        router = PriceRouter(("first", "second"))
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "120"
        with (
            patch("psx_stock_tool.providers._yahoo_prices",
                  side_effect=requests.HTTPError(response=response)) as primary,
            patch("psx_stock_tool.providers.psxdata.stocks", return_value=prices(FRIDAY)) as fallback,
        ):
            router.fetch("SYS", (FRIDAY,))
            router.fetch("OGDC", (FRIDAY,))
        self.assertEqual(primary.call_count, 1)
        self.assertEqual(fallback.call_count, 2)

    def test_partial_download_keeps_good_data_if_fallback_fails(self):
        with (
            patch("psx_stock_tool.providers._yahoo_prices", return_value=prices(FRIDAY)),
            patch("psx_stock_tool.providers.psxdata.stocks", side_effect=RuntimeError("offline")),
        ):
            result = PriceRouter(("fast",)).fetch("SYS", (FRIDAY, MONDAY))
        self.assertEqual(result.frames["yahoo_finance"]["date"].tolist(), [FRIDAY.isoformat()])
        self.assertIn("offline", str(result.error))
        self.assertFalse(result.checked)


class PSXLensTests(unittest.TestCase):
    def test_bulk_query_keeps_only_requested_symbols_and_valid_raw_candles(self):
        response = Mock()
        response.json.return_value = {
            "adjusted": False,
            "missing": ["XYZ"],
            "data": {
                "ABC": {"symbol": "ABC", "data": [
                    {"date": FRIDAY.isoformat(), "open": 9, "high": 12, "low": 8, "close": 10,
                     "adjusted_close": 2, "volume": 9223372036854775807},
                    {"date": MONDAY.isoformat(), "open": 9, "high": 12, "low": 8, "close": 10,
                     "adjusted_close": 2, "volume": 50},
                    {"date": END.isoformat(), "open": 9, "high": 12, "low": 8, "close": 15,
                     "adjusted_close": 2, "volume": 100},
                ]},
                "UNREQUESTED": {"symbol": "UNREQUESTED", "data": []},
            },
        }
        with patch("psx_stock_tool.providers._session") as session:
            session.return_value.get.return_value = response
            results = PSXLensClient().fetch({"ABC": (FRIDAY, END), "XYZ": (FRIDAY, END)})
        self.assertEqual(session.return_value.get.call_args.kwargs["params"], {
            "symbols": "ABC,XYZ", "date_from": "2025-01-03", "date_to": "2025-01-07", "limit": 5,
        })
        self.assertEqual(set(results), {"ABC", "XYZ"})
        self.assertFalse(results["XYZ"].frames)
        self.assertFalse(results["XYZ"].checked)
        frame = results["ABC"].frames["psx_lens"]
        self.assertEqual(frame["date"].tolist(), [FRIDAY.isoformat()])
        self.assertEqual(frame["close"].tolist(), [10])
        self.assertEqual(frame["volume"].tolist(), [9223372036854775807])

    def test_rate_limit_respects_retry_after_without_blocking_other_providers(self):
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "120"
        lens = PSXLensClient()
        with (
            patch("psx_stock_tool.providers._session") as session,
            patch("psx_stock_tool.providers.monotonic", side_effect=[10, 10, 100]),
        ):
            session.return_value.get.return_value = response
            self.assertIn("429", str(lens.fetch({"ABC": (FRIDAY,)})["ABC"].error))
            self.assertIn("temporarily unavailable", str(lens.fetch({"XYZ": (FRIDAY,)})["XYZ"].error))
        session.return_value.get.assert_called_once()

    def test_batch_sizes_respect_symbol_and_row_caps_without_mixing_date_windows(self):
        plans = [FetchRange(f"PSX{i}", (FRIDAY, MONDAY), frozenset()) for i in range(26)]
        plans.append(FetchRange("OTHER", (MONDAY, END), frozenset()))
        cutoff = START + timedelta(days=500)
        long_days = (START, START + timedelta(days=499), cutoff)
        plans.append(FetchRange("LONG", long_days, frozenset({cutoff})))
        batches = list(_lens_batches(plans))
        self.assertEqual([len(batch) for batch in batches], [25, 1, 1, 1, 1])
        self.assertEqual(batches[2][0].days, (MONDAY, END))
        self.assertEqual(batches[3][0].days, long_days[:2])
        self.assertEqual(batches[4][0], FetchRange("LONG", (cutoff,), frozenset({cutoff})))


class CalendarTests(unittest.TestCase):
    def test_reads_gregorian_dates_from_psx_table(self):
        fixture = """
        <table>
            <tr><th>S. No</th><th>Name of Holiday</th><th>Date</th><th>No. of Days</th></tr>
            <tr><td>1</td><td>Labour Day</td><td>Friday, 1<sup>st</sup> May, 2026</td><td>1</td></tr>
            <tr><td>2</td><td>Eid</td><td>(10th &amp; 11th Zil-Haj, 1447 AH)
                26<sup>th</sup> &amp; 27<sup>th</sup> May 2026</td><td>2</td></tr>
            <tr><td>3</td><td>Holiday range</td><td>24th to 26th December, 2026</td><td>3</td></tr>
        </table>
        """
        self.assertEqual(_parse_holidays(fixture), {
            date(2026, 5, 1), date(2026, 5, 26), date(2026, 5, 27),
            date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26),
        })

    def test_reuses_known_holidays_and_keeps_stale_calendar_during_outage(self):
        calendar = MarketCalendar()
        clock = [1]
        holidays = frozenset({MONDAY})
        with (
            patch("psx_stock_tool.market_calendar.monotonic", side_effect=lambda: clock[0]),
            patch("psx_stock_tool.market_calendar._parse_holidays", return_value=holidays),
            patch("psx_stock_tool.market_calendar.requests.get",
                  side_effect=[Mock(), requests.Timeout("offline")]) as get,
        ):
            self.assertEqual(calendar.holidays(), holidays)
            self.assertEqual(calendar.holidays(), holidays)
            get.assert_called_once()
            clock[0] += 6 * 60 * 60
            with self.assertLogs("psx_stock_tool.market_calendar", level="WARNING"):
                self.assertEqual(calendar.holidays(), holidays)
            self.assertEqual(calendar.holidays(), holidays)
            self.assertEqual(get.call_count, 2)

    def test_caches_unpublished_status_then_rechecks_and_caches_publication(self):
        calendar = MarketCalendar()
        clock = [1]

        def response(latest):
            return Mock(**{"json.return_value": {"data": [{
                "dataset": "prices", "latest_session": latest.isoformat(), "expected_session": END.isoformat(),
            }]}})

        with (
            patch("psx_stock_tool.market_calendar.monotonic", side_effect=lambda: clock[0]),
            patch("psx_stock_tool.market_calendar.requests.get",
                  side_effect=[response(MONDAY), response(END)]) as get,
        ):
            self.assertFalse(calendar.daily_prices_published(END))
            self.assertFalse(calendar.daily_prices_published(END))
            get.assert_called_once()
            clock[0] += 120
            self.assertTrue(calendar.daily_prices_published(END))
            clock[0] += 3600
            self.assertTrue(calendar.daily_prices_published(END))
            self.assertEqual(get.call_count, 2)


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        initialize_database(self.db)
        with self.db:
            cache_api_prices(self.db, prices(START, FRIDAY, MONDAY, END), "MARKET", START, END)
            cache_api_prices(self.db, prices(START, MONDAY), "ABC", START, END)

    def test_missing_sessions_are_split_at_cached_days_and_recent_checks_are_skipped(self):
        starts = {"ABC": START}
        self.assertEqual(
            [plan.days for plan in plan_price_fetches(self.db, starts, END)],
            [(FRIDAY,), (END,)],
        )
        with self.db:
            self.db.execute(
                "INSERT INTO price_sync_checks VALUES ('ABC', ?, ?)",
                (FRIDAY.isoformat(), datetime.now(timezone.utc).isoformat()),
            )
        self.assertEqual(
            [plan.days for plan in plan_price_fetches(self.db, starts, END)], [(END,)],
        )
        with self.db:
            self.db.execute(
                "UPDATE price_sync_checks SET checked_at = ?",
                ((datetime.now(timezone.utc) - timedelta(days=8)).isoformat(),),
            )
        self.assertEqual(
            [plan.days for plan in plan_price_fetches(self.db, starts, END)],
            [(FRIDAY,), (END,)],
        )
        self.assertEqual(
            [plan.days for plan in plan_price_fetches(self.db, starts, END, refresh_days=2)],
            [(FRIDAY, MONDAY, END)],
        )

    def test_workers_overlap_and_a_cached_row_added_after_planning_is_not_replaced(self):
        plans = plan_price_fetches(self.db, {"ABC": START}, END)
        with self.db:
            cache_api_prices(self.db, prices(FRIDAY, close=11), "ABC", START, END)
        barrier = Barrier(2, timeout=5)
        writer = get_ident()

        def fetch(symbol, days):
            self.assertNotEqual(get_ident(), writer)
            barrier.wait()
            return PriceDownload({"yahoo_finance": normalize_price_data(prices(*days, close=12), symbol)})

        with patch("psx_stock_tool.price_sync.PRICE_ROUTER.fetch", side_effect=fetch):
            results = list(fetch_price_ranges(self.db, plans, workers=2))
        self.assertEqual(sum(summary.inserted for _, summary, _ in results), 1)
        self.assertEqual(self.db.execute(
            "SELECT date, close, ldcp FROM stock_prices WHERE symbol='ABC' ORDER BY date",
        ).fetchall(), [(START.isoformat(), 10, None), (FRIDAY.isoformat(), 11, 10),
                       (MONDAY.isoformat(), 10, 11), (END.isoformat(), 12, 10)])

    def test_empty_current_session_is_retryable(self):
        plan = plan_price_fetches(self.db, {"ABC": END}, END)
        with (
            patch("psx_stock_tool.price_sync.market_today", return_value=END),
            patch("psx_stock_tool.price_sync.PRICE_ROUTER.fetch", return_value=PriceDownload(checked={END})),
        ):
            list(fetch_price_ranges(self.db, plan))
        self.assertEqual(plan_price_fetches(self.db, {"ABC": END}, END), plan)

    def test_preopen_monday_keeps_historical_gap_but_does_not_schedule_today(self):
        with (
            patch("psx_stock_tool.price_sync.market_now", return_value=datetime(2025, 1, 6, 0, 40, tzinfo=PKT)),
            patch("psx_stock_tool.price_sync.MARKET_CALENDAR") as calendar,
        ):
            plans = plan_price_fetches(self.db, {"ABC": START}, MONDAY, refresh_days=1)
            self.assertEqual([plan.days for plan in plans], [(FRIDAY,)])
            calendar.daily_prices_published.assert_not_called()
            calendar.holidays.assert_not_called()

    def test_same_day_is_only_planned_after_cutoff_and_confirmed_publication(self):
        with patch("psx_stock_tool.price_sync.MARKET_CALENDAR") as calendar:
            calendar.holidays.return_value = frozenset()
            calendar.daily_prices_published.side_effect = [False, True]
            plans = {"ABC": END, "OTHER": END}
            with patch("psx_stock_tool.price_sync.market_now", return_value=datetime(2025, 1, 7, 16, 59, tzinfo=PKT)):
                self.assertFalse(plan_price_fetches(self.db, plans, END, refresh_days=1))
                calendar.daily_prices_published.assert_not_called()
            with patch("psx_stock_tool.price_sync.market_now", return_value=datetime(2025, 1, 7, 17, tzinfo=PKT)):
                self.assertFalse(plan_price_fetches(self.db, plans, END))
                calendar.daily_prices_published.assert_called_once_with(END)
                self.assertEqual([plan.days for plan in plan_price_fetches(self.db, plans, END)], [(END,), (END,)])
            self.assertEqual(calendar.daily_prices_published.call_count, 2)

    def test_weekends_and_published_holidays_are_not_downloaded_even_on_refresh(self):
        # Today's holiday is authoritative even if another symbol has a cache row for it.
        with (
            patch("psx_stock_tool.price_sync.market_now", return_value=datetime(2025, 1, 6, 18, tzinfo=PKT)),
            patch("psx_stock_tool.price_sync.MARKET_CALENDAR") as calendar,
            patch("psx_stock_tool.price_sync.PRICE_ROUTER.fetch") as download,
        ):
            calendar.holidays.return_value = frozenset({MONDAY})
            plans = plan_price_fetches(self.db, {"ABC": date(2025, 1, 4)}, MONDAY, refresh_days=3)
            self.assertFalse(list(fetch_price_ranges(self.db, plans)))
            calendar.daily_prices_published.assert_not_called()
            download.assert_not_called()

    def test_published_historical_holiday_is_excluded_but_adjacent_gaps_remain(self):
        holiday = date(2025, 1, 1)
        with patch("psx_stock_tool.price_sync.MARKET_CALENDAR.holidays", return_value=frozenset({holiday})):
            self.assertEqual(
                [plan.days for plan in plan_price_fetches(self.db, {"XYZ": holiday}, FRIDAY)],
                [(START, FRIDAY)],
            )

    def test_bulk_batches_run_in_parallel_and_fall_back_only_for_missing_candles(self):
        with self.db:
            cache_api_prices(self.db, prices(START, MONDAY), "XYZ", START, END)
        plans = plan_price_fetches(self.db, {"ABC": START, "XYZ": START}, END)
        writer = get_ident()
        barrier = Barrier(2, timeout=5)

        def bulk(days_by_symbol):
            self.assertNotEqual(get_ident(), writer)
            barrier.wait()
            return {
                symbol: PriceDownload({"psx_lens": normalize_price_data(prices(*days, close=12), symbol)})
                if symbol == "ABC" or days[0] == FRIDAY else PriceDownload()
                for symbol, days in days_by_symbol.items()
            }

        lens = Mock(spec=PSXLensClient, fetch=Mock(side_effect=bulk))
        router = PriceRouter(hosts=(), lens=lens)
        with (
            patch("psx_stock_tool.price_sync.PRICE_ROUTER", router),
            patch("psx_stock_tool.providers.psxdata.stocks", return_value=prices(END, close=13)) as fallback,
        ):
            results = list(fetch_price_ranges(self.db, plans, workers=3))
        self.assertEqual(sum(summary.inserted for _, summary, _ in results), 4)
        self.assertCountEqual(
            [call.args[0] for call in lens.fetch.call_args_list],
            [{"ABC": (FRIDAY,), "XYZ": (FRIDAY,)}, {"ABC": (END,), "XYZ": (END,)}],
        )
        fallback.assert_called_once_with("XYZ", start=END, end=END, cache=False)
        self.assertEqual(self.db.execute(
            "SELECT date, source, ldcp FROM stock_prices WHERE symbol='XYZ' ORDER BY date",
        ).fetchall(), [(START.isoformat(), "psxdata_api", None), (FRIDAY.isoformat(), "psx_lens", 10),
                       (MONDAY.isoformat(), "psxdata_api", 12), (END.isoformat(), "psxdata_api", 10)])


if __name__ == "__main__":
    unittest.main()
