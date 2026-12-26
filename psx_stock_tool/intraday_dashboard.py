"""NiceGUI dashboard preserving the original NumPy plotter's daily-range view."""

from queue import Empty, SimpleQueue
import re
import sqlite3
from xml.etree.ElementTree import ParseError

from nicegui import run, ui
from requests import RequestException

from .config import AppConfig, PRICE_GRAPH_OPTIONS
from .data import get_stock_frames, load_stock_list, save_stock_list
from .eligibility import DEFAULT_ELIGIBLE_FILE, load_local_reg_stocks, load_reg_stock_snapshot, refresh_reg_stocks
from .gui import DEFAULT_STOCKS, parse_stock_symbols
from .intraday import (
    FLIP_SESSIONS, FREQUENT_CIRCUIT_MIN, FREQUENT_CIRCUIT_SHARE, GIVEBACK_STEPS,
    INTRADAY_CIRCUITS, MAX_AVERAGE_TO_MEDIAN, PATTERN_SESSIONS, RANGE_SPIKE_MIN_SESSIONS,
    ROUND_TRIP_SESSIONS, RUNUP_STEPS, UPPER_FADE_MIN,
    intraday_chart_options, load_intraday_history, load_intraday_overview, screen_intraday_overview,
)
from .stock_classifications import load_stock_classifications, refresh_stock_classifications


_DEFAULT_MIN_VOLUME = 10_000
_VOLUME_INPUT = re.compile(r"([0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)\s*([kKmM]?)")
_VOLUME_MULTIPLIERS = {"": 1, "k": 1_000, "m": 1_000_000}


_SCREENS = {
    "upper_run": ("Consecutive upper closes", "At least two consecutive closes at the estimated upper circuit."),
    "lower_run": ("Consecutive lower closes", "At least two consecutive closes at the estimated lower circuit."),
    "circuit_flip": (
        "Upper/lower circuit flips", f"A close at one limit followed by the opposite limit within {FLIP_SESSIONS} sessions.",
    ),
    "frequent_circuit": (
        "Frequent circuit closes",
        f"At least {FREQUENT_CIRCUIT_MIN} closes at either limit and at least {FREQUENT_CIRCUIT_SHARE:.0%} of recent sessions.",
    ),
    "flat_circuit": (
        "Near-flat limit candles",
        f"All four OHLC prices within Rs {INTRADAY_CIRCUITS.tolerance:g} of the same estimated limit on a session.",
    ),
    "upper_fade": (
        "Repeated failed upper touches",
        f"At least {UPPER_FADE_MIN} upper-limit touches that closed at or below the reference price.",
    ),
    "runup_giveback": (
        "Run-up and sharp giveback",
        f"A rise of at least {RUNUP_STEPS:g} circuit steps followed by a fall of at least {GIVEBACK_STEPS:g} steps, "
        f"each within {ROUND_TRIP_SESSIONS} sessions. Step sizes use the prices at the start and peak, respectively.",
    ),
    "range_spike": (
        "Spike-driven averages",
        f"Average range exceeds {MAX_AVERAGE_TO_MEDIAN:g} times the median across the plotted history "
        f"with {RANGE_SPIKE_MIN_SESSIONS}+ valid daily ranges.",
    ),
}


def _columns(names):
    return [
        {"name": key, "field": key, "label": label, "sortable": True, "align": "left"}
        for key, label in names
    ]


async def build_intraday_dashboard(database_file, eligible_file=DEFAULT_ELIGIBLE_FILE):
    active = {
        "eligible": [], "classifications": None, "indices": {}, "sectors": {},
        "rows": [], "symbol": None, "frame": None, "history_days": None,
        "busy": False, "min_average_volume": _DEFAULT_MIN_VOLUME,
    }
    ui.colors(primary="#2563eb", secondary="#0f766e", accent="#f97316")
    ui.add_head_html(
        "<style>body{background:#f1f5f9}"
        ".q-card{border:1px solid #e2e8f0;box-shadow:none}"
        "@supports(field-sizing:content){.intraday-stock-list textarea{"
        "field-sizing:content;height:auto!important}}</style>"
    )

    with ui.column().classes("w-full min-w-0 p-2 md:p-3 gap-4"):
        with ui.row().classes("items-center gap-3"):
            ui.icon("query_stats", size="36px").classes("text-primary")
            ui.label("PSX Intraday Range Dashboard").classes("text-3xl font-bold text-slate-800")
        # ui.label(
        #     "Switch between the original OHLC lines and circuit candlesticks, with daily range and aligned volume. "
        #     "Daily candles are not live ticks or minute-by-minute trades."
        # ).classes("text-slate-600")
        # ui.label(f"Shared SQLite cache: {database_file}").classes("text-xs text-slate-500")

        with ui.card().classes("w-full rounded-xl p-5 gap-3"):
            # ui.label("Stocks and graph settings").classes("text-lg font-semibold")
            with ui.element("div").classes("grid w-full grid-cols-1 items-start gap-4 sm:grid-cols-2"):
                with ui.column().classes("min-w-0 gap-2"):
                    stock_input = ui.textarea(
                        "Stock list", placeholder="Paste comma-separated symbols or cells from Excel",
                    ).props("outlined rows=1 autogrow").classes("intraday-stock-list w-full")
                    apply_stocks = ui.button("Apply stock list", icon="checklist").props("outline")
                selected = ui.select(
                    [], value=[], multiple=True, with_input=True, label="Stocks to compare",
                ).props("outlined use-chips").classes("w-full min-w-0")
            with ui.row().classes("w-full items-center gap-4"):
                all_eligible = ui.checkbox("All eligible stocks")
                index_filter = ui.select(
                    [], label="Index", with_input=True, clearable=True,
                ).classes("w-full sm:w-48")
                sector_filter = ui.select(
                    [], label="Sector", with_input=True, clearable=True,
                ).classes("w-full sm:w-80")
                refresh_metadata = ui.button("Refresh sectors & indices", icon="refresh").props("outline")
                refresh_eligibility = ui.button("Refresh eligible stocks", icon="refresh").props("outline")
            scope_summary = ui.label("Loading stock lists...").classes("text-sm text-slate-600")
            eligibility_status = ui.label("Loading eligible REG stocks...").classes("text-sm text-slate-600")
            metadata_status = ui.label("Loading cached sectors and indices...").classes("text-sm text-slate-600")
            with ui.row().classes("items-start gap-5"):
                history_days = ui.number("History (calendar days)", value=120, min=1, step=1, format="%.0f", ).classes(
                    "w-48")
                refresh_days = ui.number("Refresh recent days", value=0, min=0, step=1, format="%.0f", ).classes("w-48")
                with ui.column().classes("gap-1"):
                    ui.label("Price chart").classes("text-sm text-slate-600")
                    price_view = ui.radio({"line": "Line", "candlestick": "Candlesticks"}, value="candlestick", ).props(
                        "inline")
                with ui.column().classes("gap-1") as line_settings:
                    ui.label("Price lines").classes("text-sm text-slate-600")
                    with ui.row().classes("gap-2"):
                        price_lines = {
                            key: ui.checkbox(label, value=key in "LH")
                            for key, label in (("O", "Open"), ("H", "High"), ("L", "Low"), ("C", "Close"))
                        }
                with ui.row().classes("items-end gap-3"):
                    cached_button = ui.button("Plot cached charts", icon="show_chart")
                    fetch_button = ui.button("Fetch / update selected", icon="sync").props("outline")
            # ui.label(
            #     "Cached charts end at each stock's latest stored session, not necessarily today. "
            #     "Fetch uses Numpy.py's missing-history and recent-refresh workflow through today. "
            #     "No automatic API requests."
            # ).classes("text-sm text-slate-500")

        line_settings.set_visibility(price_view.value == "line")

        status = ui.label("Choose stocks, then click Plot cached charts.").classes("text-slate-700")
        fetch_progress = ui.linear_progress(show_value=False).props('aria-label="Stock update progress"').classes("w-full")
        fetch_progress.set_visibility(False)
        errors = ui.textarea("Fetch errors / empty responses").props("readonly").classes("w-full")
        errors.set_visibility(False)
        with ui.card().classes("w-full rounded-xl gap-1"):
            ui.label("Comparison filters").classes("font-semibold")
            minimum_volume = ui.input(
                "Minimum average volume (shares)", value=f"{_DEFAULT_MIN_VOLUME:,}", placeholder="No minimum",
            ).props("outlined dense clearable maxlength=26").classes("w-full sm:w-72").without_auto_validation()
            ui.label(
                f"Shows stocks above this average across up to {PATTERN_SESSIONS} cached sessions. "
                "Clear the field to include stocks below the threshold or without volume data."
            ).classes("text-sm text-slate-600")
            ui.label("Exclude stocks with these patterns:").classes("text-sm text-slate-600")
            with ui.element("div").classes("grid w-full grid-cols-1 gap-x-4 sm:grid-cols-2 lg:grid-cols-3"):
                screen_controls = {
                    key: ui.checkbox(label).tooltip(explanation)
                    for key, (label, explanation) in _SCREENS.items()
                }
            ui.label(
                f"Price patterns use up to the last {PATTERN_SESSIONS} cached sessions in the plotted history. "
                "Estimated circuit closes do not confirm order-book locks."
            ).classes("text-sm text-slate-600")
            ui.label(
                "Sort by Median range % (highest first) to compare typical movement."
            ).classes("text-sm text-slate-600")
            filter_summary = ui.label("Load cached history to screen stocks.").classes("text-sm text-slate-600")
        watch = ui.table(
            columns=[
                *_columns([
                    ("symbol", "Symbol"), ("sector", "Sector"),
                    ("date", "Last stored session"), ("sessions", "Sessions"),
                    ("close", "Close (Rs.)"), ("intraday_range_percent", "Last range %"),
                    ("max_range", "Max range %"), ("average_range", "Average range %"),
                    ("median_range", "Median range %"), ("volume", "Last volume"),
                    ("average_volume", f"Avg volume ({PATTERN_SESSIONS} sessions)"),
                ]),
                {
                    "name": "screen_labels", "field": "screen_labels", "label": "Screen flags", "align": "left",
                    "style": "white-space: normal; min-width: 10rem; max-width: 16rem",
                },
                *_columns([("indices", "Indices")]),
            ], rows=[], row_key="symbol", selection="single", pagination=10, ).classes("w-full")
        with ui.row().classes("w-full items-end gap-4"):
            selection = ui.select([], label="Stock to chart", with_input=True).classes("w-64")
            reset_zoom = ui.button("Reset linked zoom", icon="zoom_out_map").props("outline")
        detail = ui.label("No stock plotted.").classes("text-lg font-semibold")
        ui.label(
            "Scroll over any panel to zoom; drag to pan, or use the bottom slider. "
            "Price, intraday range and volume always share the same date range and hover guide.").classes(
            "text-sm text-slate-600")
        with ui.card().classes("w-full p-0"):
            chart = ui.echart({}).classes("w-full").style("height: 900px")
        ui.label(
            "Intraday range (%) = (High - Low) / Low x 100, as in Numpy.py. "
            "A zero low has no defined percentage. Missing volume stays blank, not zero. "
            "The range does not establish trade order, achievable profit, or a buy/sell signal."
        ).classes("text-sm text-amber-800")

    controls = [
        stock_input, apply_stocks, refresh_metadata, refresh_eligibility, history_days, refresh_days,
        cached_button, fetch_button, selection, price_view, *price_lines.values(),
        minimum_volume, *screen_controls.values(),
    ]

    def selected_symbols():
        if all_eligible.value:
            return active["eligible"]
        if index_filter.value:
            return active["indices"].get(index_filter.value, [])
        if sector_filter.value:
            return active["sectors"].get(sector_filter.value, [])
        return selected.value or []

    def update_scope():
        available = not active["busy"]
        all_eligible.set_enabled(available and bool(active["eligible"]))
        index_filter.set_enabled(available and bool(active["indices"]))
        sector_filter.set_enabled(available and bool(active["sectors"]))
        selected.set_enabled(available and not (all_eligible.value or index_filter.value or sector_filter.value))
        scope_summary.set_text(f"{len(selected_symbols())} stock(s) selected for the next plot.")

    def scope_changed(control):
        if control.value:
            for other in (all_eligible, index_filter, sector_filter):
                if other is not control:
                    other.set_value(False if other is all_eligible else None)
        update_scope()

    def set_busy(busy):
        active["busy"] = busy
        for control in controls:
            control.set_enabled(not busy)
        update_scope()

    def normalize_stock_list():
        symbols = parse_stock_symbols(stock_input.value or "")
        stock_input.set_value(", ".join(symbols))
        return symbols

    def flatten_stock_list(event):
        text = event.value or ""
        if any(delimiter in text for delimiter in ("\r", "\n", "\t")):
            symbols = normalize_stock_list()
            if symbols and text.endswith(("\r", "\n", "\t")):
                stock_input.set_value(stock_input.value + ", ")
            stock_input.update()  # Input events disable automatic value loopback.

    def read_config():
        symbols = list(selected_symbols())
        if not symbols:
            raise ValueError("Select at least one stock.")
        history, refresh = history_days.value, refresh_days.value
        if history is None or not float(history).is_integer() or history < 1:
            raise ValueError("History must be a whole number of at least 1.")
        if refresh is None or not float(refresh).is_integer() or refresh < 0:
            raise ValueError("Refresh days must be a whole number of at least 0.")
        return AppConfig(
            stock_names=symbols, total_days=int(history), refresh_days=int(refresh),
            price_graphs="".join(key for key, checkbox in price_lines.items() if checkbox.value),
            database_file=database_file,
        )

    def rounded_rows(rows):
        return [
            {key: round(value, 2) if isinstance(value, float) else value for key, value in row.items()}
            for row in rows
        ]

    def highlight_charted_symbol():
        watch.selected = [row for row in watch.rows if row["symbol"] == active["symbol"]]
        watch.update()

    def matching_rows(rows):
        return screen_intraday_overview(
            rows, (key for key, checkbox in screen_controls.items() if checkbox.value),
            min_average_volume=active["min_average_volume"],
        )

    def update_watch(rows):
        snapshot = active["classifications"]
        classifications = snapshot.stocks if snapshot else {}
        display_rows = []
        for row in rows:
            stock = classifications.get(row["symbol"])
            display_rows.append({
                **row, "sector": stock.sector if stock else "",
                "indices": ", ".join(stock.indices) if stock else "",
                "screen_labels": ", ".join(
                    label for key, (label, _) in _SCREENS.items() if key in row["screen_flags"]
                ),
            })
        watch.rows = rounded_rows(display_rows)
        highlight_charted_symbol()
        if active["history_days"] is not None:
            filter_summary.set_text(f"Showing {len(rows)} of {len(active['rows'])} loaded stock(s).")

    def comparison_filters_changed():
        if active["busy"]:
            return
        rows = matching_rows(active["rows"])
        options = sorted(row["symbol"] for row in rows)
        if active["symbol"] not in options:
            active.update(symbol=None, frame=None)
        selection.set_options(options, value=active["symbol"])
        update_watch(rows)
        if active["symbol"] is None:
            show_symbol()

    def minimum_volume_changed(event):
        text = (event.value or "").strip()
        threshold = None
        if text:
            match = _VOLUME_INPUT.fullmatch(text)
            if not match:
                minimum_volume.error = "Enter a value such as 10000, 10K, or 1M. The previous filter is still active."
                return
            digits, suffix = match.groups()
            threshold = int(digits.replace(",", "")) * _VOLUME_MULTIPLIERS[suffix.lower()]
        minimum_volume.error = None
        active["min_average_volume"] = threshold
        comparison_filters_changed()

    def update_classification_scopes():
        snapshot = active["classifications"]
        classifications = snapshot.stocks if snapshot else {}
        indices, sectors = {}, {}
        matched = 0
        for symbol in active["eligible"]:
            stock = classifications.get(symbol)
            if stock is None:
                continue
            matched += 1
            if stock.sector:
                sectors.setdefault(stock.sector, []).append(symbol)
            for index in stock.indices:
                indices.setdefault(index, []).append(symbol)
        active.update(indices=indices, sectors=sectors)
        cleared = False
        for control, groups in ((index_filter, indices), (sector_filter, sectors)):
            previous = control.value
            value = previous if previous in groups else None
            control.set_options(sorted(groups), value=value)
            cleared = cleared or (previous is not None and value is None)
        update_scope()
        update_watch(matching_rows(active["rows"]))
        if snapshot is None:
            metadata_status.set_text("Click Refresh sectors & indices to load PSX classifications.")
        else:
            metadata_status.set_text(
                f"PSX classifications refreshed {snapshot.updated_at:%Y-%m-%d %H:%M UTC}. "
                f"Matched {matched} of {len(active['eligible'])} eligible stocks."
                + (" The previous filter is no longer available and was cleared." if cleared else "")
            )

    def show_reg_snapshot(snapshot):
        active["eligible"] = sorted(snapshot.stocks)
        eligibility_status.set_text(
            f"PSX REG list refreshed {snapshot.updated_at:%Y-%m-%d %H:%M UTC}. "
            f"{len(active['eligible'])} eligible REG listing(s)."
        )

    async def load_eligibility():
        cache_error = ""
        try:
            snapshot = await run.io_bound(load_reg_stock_snapshot, database_file)
        except (sqlite3.Error, ValueError) as error:
            cache_error = f"Could not load cached PSX REG stocks: {error} "
        else:
            if snapshot is not None:
                show_reg_snapshot(snapshot)
                return
        try:
            active["eligible"] = sorted(await run.io_bound(load_local_reg_stocks, eligible_file))
        except (OSError, ParseError, ValueError) as error:
            eligibility_status.set_text(f"{cache_error}Could not load the local REG stock list: {error}")
        else:
            eligibility_status.set_text(
                f"{cache_error}Using {len(active['eligible'])} local REG stock(s). "
                "Click Refresh eligible stocks for the latest list."
            )

    def show_symbol(*, preserve_zoom=False):
        symbol, frame = active["symbol"], active["frame"]
        previous_zoom = chart.options.get("dataZoom", [])
        zoom_values = {
            key: previous_zoom[0][key] for key in ("start", "end")
        } if preserve_zoom and previous_zoom else {}
        chart.options.clear()
        line_settings.set_visibility(price_view.value == "line")
        if frame is None:
            if active["history_days"] is None:
                detail.set_text("No stock plotted.")
            elif active["rows"] and symbol is None:
                detail.set_text(
                    "Choose a stock to chart from the comparison." if selection.options
                    else "No stocks match the active filters. Clear the volume minimum, "
                         "uncheck a pattern, or load a longer history."
                )
            else:
                detail.set_text("No cached history for the selected stocks. Fetch data or change the stock selection.")
        else:
            graphs = [
                PRICE_GRAPH_OPTIONS[key]
                for key, checkbox in price_lines.items() if checkbox.value
            ]
            chart.options.update(intraday_chart_options(frame, graphs, price_view=price_view.value))
            for zoom in chart.options["dataZoom"]:
                zoom.update(zoom_values)
            latest = frame.iloc[-1]
            detail.set_text(
                f"{symbol} | {frame.iloc[0]['date']:%Y-%m-%d} to {latest['date']:%Y-%m-%d} | "
                f"{len(frame)} sessions | Close Rs. {latest['close']:.2f} | cached daily data"
            )
        chart.update()

    async def read_chart(symbol, days):
        frames = await run.io_bound(
            load_intraday_history, database_file, [symbol], days,
        )
        return frames.get(symbol)

    async def read_cache(config):
        rows = await run.io_bound(
            load_intraday_overview, database_file, config.stock_names, config.total_days,
        )
        available = {row["symbol"] for row in rows}
        shown = matching_rows(rows)
        options = sorted(row["symbol"] for row in shown)
        symbol = selection.value if selection.value in options else next(iter(options), None)
        frame = await read_chart(symbol, config.total_days) if symbol else None
        active.update(
            rows=rows, symbol=symbol, frame=frame,
            history_days=config.total_days,
        )
        selection.set_options(options, value=symbol)
        update_watch(shown)
        show_symbol()
        missing = [symbol for symbol in config.stock_names if symbol not in available]
        if len(missing) > 12:
            missing_message = f" No stored data for {len(missing)} stock(s)."
        else:
            missing_message = f" No stored data: {', '.join(missing)}." if missing else ""
        return (
            f"Loaded cached history for {len(rows)} stock(s).{missing_message}"
            " Check the last stored session dates before trading."
        )

    async def chart_selected_stock(symbol):
        if active["busy"] or symbol != selection.value:
            return
        set_busy(True)
        try:
            frame = await read_chart(symbol, active["history_days"])
            active.update(symbol=symbol, frame=frame)
            show_symbol()
        except (sqlite3.Error, ValueError, OverflowError) as error:
            ui.notify(f"Could not load {symbol}: {error}", type="negative")
        finally:
            selection.set_value(active["symbol"])
            highlight_charted_symbol()
            set_busy(False)

    def chart_selection_changed():
        if not active["busy"] and selection.value is not None and selection.value != active["symbol"]:
            return chart_selected_stock(selection.value)

    async def load_selected():
        if active["busy"]:
            return
        try:
            config = read_config()
        except (TypeError, ValueError) as error:
            ui.notify(str(error), type="negative")
            return
        set_busy(True)
        errors.set_visibility(False)
        status.set_text("Reading SQLite; no API requests...")
        try:
            status.set_text(await read_cache(config))
        except (sqlite3.Error, ValueError, OverflowError) as error:
            status.set_text(f"Could not load cached history: {error}")
            ui.notify(str(error), type="negative")
        finally:
            set_busy(False)

    async def fetch_selected():
        if active["busy"]:
            return
        try:
            config = read_config()
        except (TypeError, ValueError) as error:
            ui.notify(str(error), type="negative")
            return
        set_busy(True)
        errors.set_visibility(False)
        total = len(config.stock_names)
        completed = 0
        messages = SimpleQueue()

        def update_progress():
            nonlocal completed
            last_symbol = None
            while True:
                try:
                    last_symbol = messages.get_nowait()
                except Empty:
                    break
                completed += 1
            if last_symbol is not None:
                fetch_progress.set_value(completed / total)
                status.set_text(f"Fetching / updating: {completed} / {total} stocks processed (last: {last_symbol}).")

        fetch_progress.set_value(0)
        fetch_progress.set_visibility(True)
        status.set_text(f"Checking cached history: 0 / {total} stocks processed.")
        timer = ui.timer(0.2, update_progress)
        try:
            result = await run.io_bound(
                get_stock_frames, config.stock_names, config, on_stock_processed=messages.put,
            )
            if result is None:
                return
            frames, errors_by_symbol = result
            update_progress()
            fetch_progress.set_value(1)
            status.set_text(f"{total} / {total} stocks processed. Reloading charts...")
            failures = [f"{symbol}: {error}" for symbol, error in errors_by_symbol.items()]
            failures.extend(
                f"{symbol}: no candles in the requested period; older cache may be shown."
                for symbol, frame in frames.items() if frame.empty and symbol not in errors_by_symbol
            )
            if failures:
                errors.set_value("\n".join(failures))
                errors.set_visibility(True)
                ui.notify("Some data could not be fetched; see errors and cached session dates.", type="warning")
            message = await read_cache(config)
            status.set_text(
                (f"Fetch finished with {len(failures)} error(s) / empty result(s). "
                 if failures else "Fetch finished. ") + message
            )
        except (sqlite3.Error, ValueError, OverflowError, RuntimeError) as error:
            status.set_text(f"Could not complete the fetch/update: {error}")
            ui.notify(str(error), type="negative")
        finally:
            timer.cancel()
            fetch_progress.set_visibility(False)
            set_busy(False)

    async def apply_stock_list():
        if active["busy"]:
            return
        set_busy(True)
        try:
            symbols = normalize_stock_list()
            await run.io_bound(save_stock_list, stock_input.value or "", database_file)
            selected.set_options(symbols, value=symbols.copy())
            ui.notify("Stock list saved. Click Plot cached charts to update the view.", type="positive")
        except sqlite3.Error as error:
            ui.notify(f"Could not apply stock list: {error}", type="negative")
        finally:
            set_busy(False)

    async def refresh_classifications():
        if active["busy"]:
            return
        set_busy(True)
        metadata_status.set_text("Refreshing sector and index memberships from PSX...")
        try:
            active["classifications"] = await run.io_bound(refresh_stock_classifications, database_file)
            update_classification_scopes()
        except (RequestException, ValueError, sqlite3.Error) as error:
            metadata_status.set_text(
                f"Could not refresh sectors and indices: {error}"
                + (" Keeping cached classifications." if active["classifications"] else "")
            )
        finally:
            set_busy(False)

    async def refresh_eligible():
        if active["busy"]:
            return
        set_busy(True)
        eligibility_status.set_text("Downloading the eligible REG stock list from PSX...")
        try:
            show_reg_snapshot(await run.io_bound(refresh_reg_stocks, database_file))
            update_classification_scopes()
        except (RequestException, ParseError, ValueError, sqlite3.Error) as error:
            eligibility_status.set_text(
                f"Could not refresh eligible stocks: {error}"
                + (" Keeping the current REG stock list." if active["eligible"] else "")
            )
        finally:
            set_busy(False)

    stock_input.on_value_change(flatten_stock_list)
    stock_input.on("blur", normalize_stock_list)
    selected.on_value_change(update_scope)
    all_eligible.on_value_change(lambda: scope_changed(all_eligible))
    index_filter.on_value_change(lambda: scope_changed(index_filter))
    sector_filter.on_value_change(lambda: scope_changed(sector_filter))
    selection.on_value_change(chart_selection_changed)
    price_view.on_value_change(lambda: show_symbol(preserve_zoom=True))
    minimum_volume.on_value_change(minimum_volume_changed)
    for checkbox in screen_controls.values():
        checkbox.on_value_change(comparison_filters_changed)

    def remember_zoom(event):
        payload = (event.args.get("batch") or [event.args])[0]
        for zoom in chart.options.get("dataZoom", []):
            zoom.update({key: payload[key] for key in ("start", "end") if key in payload})

    chart.on("chart:datazoom", remember_zoom, args=["start", "end", "batch"])
    watch.on(
        "selection",
        lambda event: selection.set_value(event.args["rows"][0]["symbol"])
        if not active["busy"] and event.args.get("rows") and event.args.get("added") else None,
    )
    for checkbox in price_lines.values():
        checkbox.on_value_change(show_symbol)
    reset_zoom.on_click(lambda: chart.run_chart_method(
        "dispatchAction", {"type": "dataZoom", "start": 0, "end": 100},
    ))
    apply_stocks.on_click(apply_stock_list)
    refresh_metadata.on_click(refresh_classifications)
    refresh_eligibility.on_click(refresh_eligible)
    cached_button.on_click(load_selected)
    fetch_button.on_click(fetch_selected)

    set_busy(True)
    await ui.context.client.connected()
    try:
        try:
            saved = await run.io_bound(load_stock_list, database_file)
        except sqlite3.Error as error:
            status.set_text(f"Could not load your saved stock list: {error}")
        else:
            stocks = parse_stock_symbols(saved if saved is not None else DEFAULT_STOCKS)
            stock_input.set_value(", ".join(stocks))
            selected.set_options(stocks, value=stocks.copy())
        await load_eligibility()
        try:
            active["classifications"] = await run.io_bound(load_stock_classifications, database_file)
        except (sqlite3.Error, ValueError) as error:
            metadata_status.set_text(f"Could not load cached sectors and indices: {error}")
        else:
            update_classification_scopes()
    finally:
        set_busy(False)


def main(database_file, *, eligible_file=DEFAULT_ELIGIBLE_FILE, port=8082, show=True):
    async def page():
        await build_intraday_dashboard(database_file, eligible_file)

    ui.run(page, title="PSX Intraday Range Dashboard", host="0.0.0.0",
           port=port, reload=False, show=show)
