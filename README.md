# PSX Stock Tool

Small Python project for downloading PSX stock prices, caching them in SQLite, and plotting price/range graphs.

## Run

```powershell
python Numpy.py
```

`Numpy.py` is now only the entry point. The reusable code lives in `psx_stock_tool/`.

There are three independent runnable interfaces; they can run at the same time:

| Command | Default address | Purpose |
|---|---|---|
| `python Numpy.py` | `http://127.0.0.1:8080` | Original stock selector with Matplotlib price/range windows |
| `python PumpDashboard.py` | `http://127.0.0.1:8081` | Eligible-stock circuit and volume surveillance |
| `python IntradayDashboard.py` | `http://127.0.0.1:8082` | Browser-based OHLC, intraday range and volume with linked zoom |

## Use the GUI

Install dependencies first with `python -m pip install -r requirements.txt`, then run
`python Numpy.py`. The NiceGUI application opens in your default web browser on this computer and listens on port 8080 for devices on your local network. Paste PSX symbols into the stock-list box. The list accepts
commas, tabs, line breaks, and cells pasted directly from Excel. Click **Create
stock checkboxes**, choose the required symbols, then click **Plot selected stocks**.

On another device connected to the same network, open `http://<this-computer-ip>:8080`
in a browser. Allow Python through Windows Firewall on private networks if Windows
prompts you.

The GUI also lets you set chart history, recent download refresh days, and the
Open/High/Low/Close lines to display.

The stock-list text is saved automatically in `stock_data.db` when you create the
checkboxes or leave the stock-list field. It is restored the next time the app opens.

## Create a Windows EXE

NiceGUI is configured to open the local interface in the user's browser. From the
project folder, install PyInstaller and build the executable:

```powershell
python -m pip install pyinstaller
nicegui-pack --onefile --name PSXStockPlotter Numpy.py
```

The finished file is `dist\PSXStockPlotter.exe`.

## Use In Another Script

```python
from psx_stock_tool import AppConfig, get_stock_data, plot_stocks

config = AppConfig(stock_names=["GLAXO", "SYS"], total_days=90)
df = get_stock_data("GLAXO", config)
plot_stocks(config)
```

## Historical CSV import

The CSV importer, API sync, and plotter share the SQLite `stock_prices` table,
organized by `(symbol, date)` for ordered range reads. Use Python 3.10+ with
SQLite 3.35+ and the dependencies in `requirements.txt`.
Run these commands from the project folder so they use the GUI's `stock_data.db`.

```powershell
python scripts\import_historical_csv.py --file "D:\PythonProjects\2017_2025.csv"
```

The required CSV header is:

```csv
DATE,SYMBOL,LDCP,OPEN,HIGH,LOW,CLOSE,CHANGE,CHANGE (%),VOLUME
2017-01-02,AABS,329.0,338.88,338.88,331.0,331.0,2.0,0.60790273556231,300
```

All columns map to lowercase names, with `CHANGE (%)` stored as `change_pct`.
Symbols are stripped and uppercased, dates become `YYYY-MM-DD`, numeric
whitespace/commas are removed, and volume is a nonnegative signed 64-bit integer.
Quote comma-containing numeric CSV fields, such as `"1,000"`.
Invalid dates, missing/invalid OHLC, inconsistent high/low ranges, and invalid or
missing historical volumes are skipped. Missing optional numeric values become
SQL `NULL`. Missing `change` and `change_pct` are computed from close/LDCP when
possible; supplied values are retained. A zero LDCP is retained, but a missing
percentage remains `NULL` rather than dividing by zero. Missing LDCP stays `NULL`.

Pandas reads 50,000 rows per chunk. SQLite disk-backed temporary staging
deduplicates across the entire file without holding all years in memory; the last
valid occurrence of each `(symbol, date)` wins. The final bulk upsert is atomic.
The summary counts unique inserted/updated keys; skipped includes malformed data
rows and duplicates. Updated counts include existing keys even if unchanged.
Malformed CSV structure or missing headers aborts the import with an error,
without partially changing prices.

Override the cache or chunk size if necessary:

```powershell
python scripts\import_historical_csv.py --file data\psx_2017_2025.csv --database stock_data.db --chunksize 50000
```

## Ongoing price synchronization

```powershell
python src\sync_psxdata.py
python src\sync_psxdata.py --symbols AABS GLAXO SYS
python src\sync_psxdata.py --symbols SYS --start 2017-01-01 --end 2025-12-31 --database stock_data.db
```

By default, sync checks all cached symbols from their first stored date onward,
filling missing trading sessions without re-fetching cached candles. It skips
weekends and dates on the [published PSX holiday calendar](https://www.psx.com.pk/psx/exchange/general/calendar-holidays).
Today's session is eligible only after 17:00 Pakistan time and once PSX Lens
reports it as published. Before then, older gaps can still be filled.
`--start` sets a different lower bound, including for historical backfills. New
symbols default to January 2017. Use `--refresh-days` to recheck cached sessions
within that many recent calendar days; the same publication rules apply. An empty cache requires
`--symbols` or an initial CSV import.

Sync uses up to six parallel downloads (`--workers` overrides this) and writes
to SQLite on one thread. It batches stocks with the same missing date window
into [PSX Lens](https://api.psxlens.com/docs) requests (up to 25 symbols, no API
key). For dates PSX Lens doesn't return, sync uses the faster available Yahoo
Finance chart endpoint, then falls back to `psxdata`. Yahoo endpoints share a
data feed, and the `psxdata` upstream may return its full history even for a
short request.

API `ldcp` uses the immediately preceding trading row's close, not the preceding
calendar day. `change` and `change_pct` are computed automatically after merging
the fetched candles with cached history. The first candle without a predecessor
has `NULL` derived values; zero previous close yields a `NULL` percentage.
Backfills/corrections also repair subsequent API-derived values, without
overriding CSV-supplied changes. API candles without volume retain `NULL` volume,
preserving the plotter's existing OHLC behavior.

Each range commits atomically. Successful downloads are kept even when other
ranges fail; the CLI then exits with a nonzero status. Empty responses do not
create fake prices. The GUI still shows cached prices if downloads fail.

There is no pump-and-dump detector in this workspace. A future detector can call
the service before querying `stock_prices`; synchronization errors propagate so
it need not proceed with stale data:

```python
from src.sync_psxdata import sync_psxdata

summary = sync_psxdata(database_file="data/stock_data.db")
print(summary)
# Run your detector against stock_prices after synchronization succeeds.
```

## Regression checks

```powershell
python -m unittest discover -s tests -v
```

## Eligible-stock circuit and volume dashboard

Run the new dashboard independently of the original plotter:

```powershell
python PumpDashboard.py
```

Open `http://127.0.0.1:8081`. `Numpy.py` and its plotting workflow are unchanged.
Optional arguments: `--port 8082`, `--database path\to\cache.db`,
`--eligible-file data\Eligible-Scrips-REG.xml`, and `--no-browser`.

The supplied eligibility file is **XML**, with `symbol_code` and `symbol_name`
entries. Only those symbols are fetched, written, and analyzed by this dashboard.
Existing non-eligible historical rows are retained but excluded. The original
plotter, CSV importer, and standalone sync retain their existing unrestricted
behavior. An unreadable/empty eligibility file reports an error, never an
all-symbol fallback.

The dashboard initially reads SQLite only. **Fetch all missing dates** uses each
eligible symbol's stored dates, observed market sessions, and recent successful
checks to find gaps. It groups adjacent missing sessions, skipping cached
sessions unless a refresh is requested. Historical dates not covered by the
published PSX calendar still rely on observed sessions and weekday estimates.
Older sessions checked successfully but not returned are retried after seven
days. Failed requests remain retryable and errors are displayed. Only one
watchlist dashboard sync runs at a time within a process.

Set **Earliest history date** (default 2017-01-01) to limit backfills. **Refresh past
X calendar days** forces recent ranges to be requested again, even if previously
checked; zero requests only unchecked missing sessions. New file eligibility is
read on each reload/sync. Refresh can recheck previously empty recent periods;
use an appropriately larger X for older provider corrections. A successful empty
request is a check, not proof of complete history. Market-wide missing historical
dates cannot be distinguished from holidays without an official trading calendar.

The watchlist displays the actual last candle date, stale-relative-to-market
flag, latest evidence, volume multiple, current streaks, and full-history maximum
upper/lower runs. Histories current to the newest cached market session sort
before older histories when probabilities are unavailable; dates remain visible and no stale signal is counted as
a signal for the newest session. Select a row/symbol for candlesticks with estimated limits and
touch markers, volume bars, monthly circuit event histograms, and recent events.
Chart range is relative to that symbol's latest stored candle, **not** a claim of
current data. Orange bars indicate elevated volume.

Initial screening rules are editable, explainable heuristics:

- Estimated move is `max(Rs 1, LDCP * 10%)`, rounded to paisa, with Rs 0.02
  matching tolerance. Missing/nonpositive LDCP falls back to the preceding stored
  close; without a valid reference no circuit is inferred.
  These are **indicative daily-candle classifications**, not
  exchange-verified locks. Actual historical PSX limits changed, and special
  scrips/corporate actions may require different rules. The selected rule applies
  uniformly to history; this version has no official historical rules calendar.
- Volume spikes default to 3 times the previous 20 observed sessions' mean,
  excluding the current candle. Missing/zero baselines are not assigned a ratio.
  Breakouts compare close against the preceding window's maximum high.
- Consecutive circuit closes reset across missing observed market sessions.
  An upper touch with a close away from the limit is flagged separately.
  Daily OHLC cannot determine whether a circuit actually locked or the order of
  intraday events. Historical eligibility is not reconstructed; the current XML
  universe is used throughout.

Labels such as **Volume breakout**, **Consecutive upper closes**, and **Reversal
after upper run** describe observed evidence. They are not validated forecasts,
buy/sell recommendations, proof of pump-and-dump manipulation, or probabilities.

### Next-session upper-close ranking

The watchlist starts with **Rank**, **Next upper close %**, and **Prediction status**.
Rank 1 has the highest estimated probability of closing at the indicative upper
circuit on the **next trading session**, not necessarily tomorrow's calendar date.
This is **not an actual order-book lock prediction** or a guarantee. The existing
evidence labels remain surveillance alerts, not model probabilities.

The experimental model learns from up to the most recent 504 cached eligible-market
sessions. Features include progress toward the upper circuit, close location within
the day's range, candle body/range, price/volume, prior-volume ratio, 5/20-session
momentum, volatility, breakout, circuit closes/retreats, streaks, and recent upper-close
frequency. Features never use future observations. Labels require a traded candle
on the immediately following observed market session with a usable circuit reference;
missing sessions, missing volumes, and candles outside the selected circuit bounds
are not silently labelled negative. A complete, contiguous feature baseline is required.

A histogram gradient-boosted classifier fits the earliest 70% of usable dates.
Logistic sigmoid calibration uses the following 15%, and the newest 15% is an
untouched temporal holdout. Splits apply across all symbols; outcomes crossing a
split boundary are purged. Random train/test splits, oversampling and class
reweighting are not used. The evaluated model is retained for current estimates,
rather than refitting on its holdout and misrepresenting those results.

The dashboard reports fit/calibration cutoffs, holdout dates/sample counts, the
per-session top-10 picks' aggregate evaluable hit rate, the evaluable holdout
universe event rate, and Brier loss versus a constant probability learned from
calibration data. Historical picks are selected **before** checking availability
of their following-session outcomes; outcome coverage is shown separately.
Unknown outcomes are neither successes nor assumed failures. Estimated chances
are conditional on an evaluable traded next-session candle, not unconditional
probabilities of an executable trade. These are
historical results, not promised future accuracy. **Weak holdout evidence** warns
when the model does not improve Brier loss or top-10 hit rate over its baseline.
No algorithm is claimed to be universally best; probabilities remain experimental.

At least 120 usable historical dates, 1,000 training rows (30 of each outcome),
200 calibration rows (10 of each outcome), and 200 holdout rows are required.
Insufficient model history produces an explicit message, not a made-up score.
Old histories, incomplete current/future candles, invalid/insufficient feature
history, and missing/zero current traded volume get blank chances and sort last.
All rows receive stable display positions from 1 to N; positions for blank chances
are **not probability ranks**. Equal estimates use alphabetical symbol order.
Search and **Signals only** retain the full-universe ranks.

Reload analysis after refreshing **completed-session** data. The newest cached
date can still be old, and observed sessions are not an official exchange calendar.
All historical labels use the chosen circuit settings uniformly; historical rule
changes, corporate actions, current-universe survivorship bias, trading costs,
and unavailable execution/liquidity information limit reliability.
Changing settings or eligible history rebuilds the model on reload.

Method references: [histogram gradient boosting](https://scikit-learn.org/stable/modules/ensemble.html#histogram-based-gradient-boosting),
[probability calibration](https://scikit-learn.org/stable/modules/calibration.html),
and [time-ordered validation with gaps](https://scikit-learn.org/stable/modules/generated/sklearn.model_selection.TimeSeriesSplit.html).

## NumPy-style intraday range dashboard

```powershell
python IntradayDashboard.py
```

Open `http://127.0.0.1:8082`. This is a separate dashboard; the original
`Numpy.py` Matplotlib workflow and `PumpDashboard.py` remain available.
Optional arguments: `--port 8083`, `--database path\to\cache.db`,
`--eligible-file data\Eligible-Scrips-REG.xml`, and `--no-browser`.

Choose a scope: **Stocks to compare** from your personal list, **All eligible
stocks**, a PSX **Index**, or a **Sector**. Choosing an index or sector replaces
the other scope and includes only stocks in the eligible REG list. The **Stock
list** box sits beside **Stocks to compare** on wider screens. Paste any symbols
(including Excel cells) into **Stock list** and click **Apply stock list** below
it to save them in the SQLite cache shared with the original plotter. Saving or
changing the selection does not plot anything.

Click **Refresh eligible stocks** to download the current [PSX REG eligibility
list](https://dps.psx.com.pk/eligible-scrips). The dashboard keeps ordinary
shares, ETFs, REITs, and other regularly traded REG units, including listed
funds and Modarabas. It excludes futures contracts, rights, preference
shares, warrants, debt, and GEM listings. It saves the last successful list
in SQLite for later visits and uses the local `--eligible-file` as the
fallback when there is no valid saved list. A refresh changes the eligible,
index and sector choices for the next plot; it does not change your personal
stock list or cached prices.

Click **Refresh sectors & indices** to load or update classifications from the
[PSX stock screener](https://dps.psx.com.pk/screener). The dashboard reuses the
last successful snapshot from SQLite on subsequent visits, even offline, and
shows how many eligible stocks PSX classified. Stocks without classifications
are still included in **All eligible stocks**.

Click **Plot cached charts** to load the comparison table for the chosen scope.
Opening the page does not load any price history or contact PSX. The table shows
sector, latest session, close, range statistics, trading activity, and indices.
Select a row or use **Stock to chart** to load that stock's history. Hover over
the graphs to see each day's values.

Sort by **Median range %** (highest first) to compare typical daily movement
across the selected history. The **Average range %** still shows the arithmetic
mean, which a few unusually wide sessions can inflate.

**Minimum average volume (shares)** starts at **10,000** and shows only stocks
whose mean traded volume is strictly higher. It uses up to the last 20 cached
sessions in the plotted history, ignoring missing volume but counting zero.
Stocks without a known average are hidden while the filter is on. Enter a
whole number (e.g. `10,000` or `10K`) or clear the field to disable it. This
filters the table and chart picker without changing which stocks are fetched.

The eight optional price-pattern filters are off by default. **Screen flags**
shows observed patterns even when filters are off. Checking a box removes
stocks with that flag from the table and chart picker immediately. It does not
change which stocks are fetched. There is no minimum price.

- **Consecutive upper closes** and **Consecutive lower closes** are separate
  filters for two or more consecutive closes at the respective estimated limit.
- **Upper/lower circuit flips** flags a close at one limit followed by a close
  at the opposite limit within three sessions.
- **Frequent circuit closes** flags at least four closes at either limit
  accounting for at least 25% of the recent cached sessions.
- **Near-flat limit candles** flags a session where all four OHLC prices are
  within Rs 0.02 of the same estimated limit.
- **Repeated failed upper touches** flags at least two sessions that touched
  the upper limit but closed at or below the circuit reference price.
- **Run-up and sharp giveback** flags a rise of at least two circuit steps
  within five sessions, then a fall of at least 1.5 steps within five sessions
  of the peak. Each step is `max(Rs 1, 10% of the starting or peak close)`.
- **Spike-driven averages** flags an average range above 1.5 times the median
  when at least ten daily ranges are valid in the selected history.

Except for spike-driven averages, these checks use up to the last 20 cached
sessions within the selected history for each stock. Sequence checks skip
weekends, and break at missing weekdays or a changed LDCP reference (beyond the
Rs 0.02 tolerance). This conservative gap rule also breaks runs across weekday
holidays. An unflagged stock is not necessarily safe: missing data can hide
patterns, and daily candles cannot establish order-book locks, manipulation,
or achievable returns.

Use the **Price chart** radio buttons to switch between **Line** (with selectable
Open/High/Low/Close lines and minimum/maximum annotations) and **Candlesticks**
(the default). Candlestick mode reuses PumpDashboard's
green/red candles, dashed upper/lower circuit estimates, and orange upper-touch
and purple lower-touch circles, with the same legend and axis tooltips.
Switching modes does not fetch data and retains the linked zoom and line choices.

The intraday dashboard uses a fixed circuit estimate:
`LDCP +/- max(Rs 1, LDCP * 10%)`, rounded to paisa, with Rs 0.02 touch tolerance.
Missing/nonpositive LDCP falls back to the preceding cached close, including the
session immediately before the displayed window; no valid reference means no
estimate. These are indicative limits applied uniformly to the displayed history,
not exchange-verified caps or historical PSX rule changes. Daily candles cannot
confirm an order-book lock, and corporate actions may distort comparisons.

The range histogram remains available in both modes and uses the original formula
`(High - Low) / Low * 100`, with percentage labels; a zero low produces no
percentage. The third panel shows daily volume (green for close >= open, red
otherwise); missing volume remains blank.

**All three panels share linked date zoom, pan, and hover guides.** Mouse-wheel
zoom over any panel, drag to pan, or adjust the bottom slider: price, range and
volume always show the same session/date interval. **Reset linked zoom** restores
the full displayed history. Price-line visibility can be changed without fetching.

**History (calendar days)** is measured back from each stock's latest cached
session, whose date is always displayed; this can be old data.
**Fetch / update selected** uses the original plotter's missing-history and
recent-refresh mechanism through today, with the configured history and refresh
days. A progress bar counts each stock once after its planned date ranges
finish, including stocks that needed no download. Fetching runs off the UI
thread, updates the shared SQLite cache, and reports per-stock failures or
empty periods while keeping available history viewable. An empty provider
response does not imply up-to-date cached data.

These are **daily OHLC-derived intraday ranges**, not live or minute-level
intraday feeds. Daily high/low data cannot establish the sequence of trades,
executable entry/exit prices, or achievable profit; the dashboard is a research
view, not a trading recommendation.
