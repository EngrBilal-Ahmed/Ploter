"""Plan missing sessions with indexed SQLite reads; download concurrently, write serially."""

from bisect import bisect_left, bisect_right
from collections import defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from .database import upsert_staged_prices
from .ingestion import IngestionSummary, stage_price_frame
from .market_calendar import EARLIEST_DAILY_CHECK, MARKET_CALENDAR
from .providers import PRICE_ROUTER, PSX_LENS_MAX_DAYS, PSX_LENS_MAX_SYMBOLS, market_now, market_today


DEFAULT_HISTORY_START = date(2017, 1, 1)
DEFAULT_WORKERS = 6
_DAY = timedelta(days=1)
_RECHECK_AFTER = timedelta(days=7)
_LENS_BATCH_ROW_BUDGET = 5_000


@dataclass(frozen=True)
class FetchRange:
    symbol: str
    days: tuple[date, ...]
    refresh_days: frozenset[date]


def _weekdays(start, end):
    while start <= end:
        if start.weekday() < 5:
            yield start
        if start == end:
            break
        start += _DAY


def _market_sessions(connection, start, end, refresh_start):
    params = (start.isoformat(), end.isoformat())
    observed = {
        date.fromisoformat(day) for (day,) in connection.execute(
            "SELECT DISTINCT date FROM stock_prices WHERE date BETWEEN ? AND ?", params,
        )
    }
    sessions = {day for day in observed if day.weekday() < 5}
    first, last = connection.execute(
        "SELECT (SELECT MIN(date) FROM stock_prices), (SELECT MAX(date) FROM stock_prices)"
    ).fetchone()
    if first is None:
        sessions.update(_weekdays(start, end))
    else:
        first, last = date.fromisoformat(first), date.fromisoformat(last)
        if start < first:
            sessions.update(_weekdays(start, min(end, first - _DAY)))
        if end > last:
            sessions.update(_weekdays(max(start, last + _DAY), end))
    if refresh_start is not None:
        sessions.update(_weekdays(max(start, refresh_start), end))
    return sorted(sessions), observed


def plan_price_fetches(connection, starts, end, refresh_days=0):
    """Group adjacent missing market sessions without crossing known cached sessions."""
    if refresh_days < 0:
        raise ValueError("Refresh days must not be negative")
    now = market_now()
    today = now.date()
    end = min(end, today)
    refresh_start = (
        end - timedelta(days=min(end.toordinal() - 1, refresh_days - 1)) if refresh_days else None
    )
    if end == today and now.time() < EARLIEST_DAILY_CHECK:
        end -= _DAY
    starts = {symbol: start for symbol, start in starts.items() if start <= end}
    if not starts:
        return []

    cutoff = (now.astimezone(timezone.utc) - _RECHECK_AFTER).isoformat()
    sessions, observed = _market_sessions(connection, min(starts.values()), end, refresh_start)
    holidays = None
    today_published = None
    plans = []
    for symbol, start in starts.items():
        params = (symbol, start.isoformat(), end.isoformat())
        stored = {date.fromisoformat(day) for (day,) in connection.execute(
            "SELECT date FROM stock_prices WHERE symbol = ? AND date BETWEEN ? AND ?", params,
        )}
        checked = {date.fromisoformat(day) for (day,) in connection.execute(
            """SELECT date FROM price_sync_checks
               WHERE symbol = ? AND date BETWEEN ? AND ? AND checked_at >= ?""",
            (*params, cutoff),
        )}
        missing, forced = [], set()
        for day in sessions[bisect_left(sessions, start):]:
            refresh = refresh_start is not None and day >= refresh_start
            if refresh or (day not in stored and day not in checked):
                if day not in observed or day == today:
                    if holidays is None:
                        holidays = MARKET_CALENDAR.holidays()
                    if day in holidays:
                        continue
                if day == today:
                    if today_published is None:
                        today_published = MARKET_CALENDAR.daily_prices_published(today)
                    if not today_published:
                        continue
                missing.append(day)
                if refresh:
                    forced.add(day)
            elif missing:
                plans.append(FetchRange(symbol, tuple(missing), frozenset(forced)))
                missing, forced = [], set()
        if missing:
            plans.append(FetchRange(symbol, tuple(missing), frozenset(forced)))
    return plans


def _store_download(connection, plan, downloaded):
    summary = IngestionSummary()
    refresh = {day.isoformat() for day in plan.refresh_days}
    checked = sorted(day for day in downloaded.checked if day < market_today())
    if not downloaded.frames and not checked:
        return summary
    with connection:
        connection.execute("BEGIN IMMEDIATE")
        for overwrite in (False, True):
            staged = 0
            for source, frame in downloaded.frames.items():
                selected = frame["date"].isin(refresh)
                rows = frame.loc[selected if overwrite else ~selected]
                if not rows.empty:
                    stage_price_frame(connection, rows, source)
                    staged += len(rows)
            if staged:
                inserted, updated = upsert_staged_prices(connection, overwrite=overwrite)
                summary.add(IngestionSummary(staged, inserted, updated, staged - inserted - updated))
        checked_at = datetime.now(timezone.utc).isoformat()
        connection.executemany(
            """
            INSERT INTO price_sync_checks (symbol, date, checked_at) VALUES (?, ?, ?)
            ON CONFLICT(symbol, date) DO UPDATE SET checked_at = excluded.checked_at
            """,
            ((plan.symbol, day.isoformat(), checked_at) for day in checked),
        )
    return summary


def _lens_batches(plans):
    by_window = defaultdict(list)
    for plan in plans:
        offset = 0
        while offset < len(plan.days):
            last = date.fromordinal(min(
                plan.days[-1].toordinal(), plan.days[offset].toordinal() + PSX_LENS_MAX_DAYS - 1,
            ))
            stop = bisect_right(plan.days, last, lo=offset)
            days = plan.days[offset:stop]
            by_window[days[0], days[-1]].append(
                FetchRange(plan.symbol, days, plan.refresh_days.intersection(days)),
            )
            offset = stop
    for (start, end), group in by_window.items():
        window_days = (end - start).days + 1
        size = min(PSX_LENS_MAX_SYMBOLS, _LENS_BATCH_ROW_BUDGET // window_days)
        for index in range(0, len(group), size):
            yield group[index:index + size]


def _missing_days(plan, downloaded):
    returned = {day for frame in downloaded.frames.values() for day in frame["date"]}
    return tuple(day for day in plan.days if day.isoformat() not in returned)


def _download_remainder(plan, days, initial):
    result = PRICE_ROUTER.fetch(plan.symbol, days)
    result.frames.update(initial.frames)
    if result.error is not None and initial.error is not None:
        result.error = RuntimeError(f"{initial.error}; {result.error}")
    return result


def fetch_price_ranges(connection, plans, *, workers=DEFAULT_WORKERS, progress=None):
    """Download batches and fallbacks in the same bounded pool; write on the calling thread."""
    if not 1 <= workers <= 16:
        raise ValueError("Workers must be between 1 and 16")
    if not plans:
        return
    lens = PRICE_ROUTER.lens
    batches = list(_lens_batches(plans)) if lens is not None else [[plan] for plan in plans]
    pending = iter(enumerate(batches, 1))
    remainders = deque()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="psx-fetch") as pool:
        active = {}

        def fill_slots():
            while len(active) < workers:
                if remainders:
                    plan, days, initial = remainders.popleft()
                    active[pool.submit(_download_remainder, plan, days, initial)] = plan
                    continue
                item = next(pending, None)
                if item is None:
                    break
                index, batch = item
                first = batch[0]
                if progress:
                    label = f"{len(batch)} stocks" if len(batch) > 1 else first.symbol
                    progress(f"{index}/{len(batches)}: {label}, {first.days[0]} through {first.days[-1]}")
                if lens is None:
                    active[pool.submit(PRICE_ROUTER.fetch, first.symbol, first.days)] = first
                else:
                    active[pool.submit(lens.fetch, {plan.symbol: plan.days for plan in batch})] = batch

        fill_slots()
        while active:
            ready, _ = wait(active, return_when=FIRST_COMPLETED)
            for future in ready:
                task = active.pop(future)
                downloaded = future.result()
                if isinstance(task, FetchRange):
                    yield task, _store_download(connection, task, downloaded), downloaded.error
                else:
                    for plan in task:
                        initial = downloaded[plan.symbol]
                        missing = _missing_days(plan, initial)
                        if missing:
                            remainders.append((plan, missing, initial))
                        else:
                            yield plan, _store_download(connection, plan, initial), initial.error
            fill_slots()
