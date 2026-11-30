"""Date-bounded PSX quotes with latency-based routing and a legacy fallback."""

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from threading import BoundedSemaphore, Lock, local
from time import monotonic
from urllib.parse import quote

import pandas as pd
import psxdata
from psxdata.exceptions import PSXDataError
import requests

from .ingestion import normalize_price_data


_KARACHI = timezone(timedelta(hours=5))
_HTTP = local()
_YAHOO_HOSTS = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
PSX_LENS_MAX_SYMBOLS = 25
PSX_LENS_MAX_DAYS = 500  # The bulk endpoint caps the per-symbol result at 500 bars.


def market_now():
    return datetime.now(_KARACHI)


def market_today():
    return market_now().date()


def _session():
    if not hasattr(_HTTP, "session"):
        _HTTP.session = requests.Session()
        _HTTP.session.headers.update({"User-Agent": "Mozilla/5.0"})
    return _HTTP.session


def _rate_limit_delay(response):
    retry_after = response.headers.get("Retry-After", "")
    return max(60, int(retry_after)) if retry_after.isdecimal() else 60


def _yahoo_prices(host, symbol, start, end):
    ticker = f"{symbol}.KA"
    response = _session().get(
        f"https://{host}/v8/finance/chart/{quote(ticker, safe='')}",
        params={
            "period1": int(datetime.combine(start, time.min, _KARACHI).timestamp()),
            "period2": int(datetime.combine(end, time.max, _KARACHI).timestamp()) + 1,
            "interval": "1d",
        },
        timeout=(3, 5),
    )
    response.raise_for_status()
    chart = response.json()["chart"]
    if chart.get("error") or not chart.get("result"):
        raise ValueError(f"No Yahoo chart result for {ticker}")
    result = chart["result"][0]
    meta = result["meta"]
    if (meta["symbol"].upper(), meta["currency"], meta["exchangeName"]) != (ticker, "PKR", "KAR"):
        raise ValueError(f"Unexpected Yahoo market or ticker for {ticker}")
    timestamps = result.get("timestamp")
    if not timestamps:
        return pd.DataFrame()
    candles = result["indicators"]["quote"][0]
    frame = pd.DataFrame({
        "date": [datetime.fromtimestamp(value, _KARACHI).date() for value in timestamps],
        "volume": pd.Series(candles["volume"], dtype=object),
        **{
            column: [round(value, 2) if value is not None else None for value in candles[column]]
            for column in ("open", "high", "low", "close")
        },
    })
    return frame


@dataclass
class PriceDownload:
    frames: dict[str, pd.DataFrame] = field(default_factory=dict)
    checked: set[date] = field(default_factory=set)
    error: RuntimeError | None = None


class PSXLensClient:
    """Fetch unadjusted candles for stocks that need the same date window."""

    def __init__(self):
        self._lock = Lock()
        self._retry_after = 0.0

    def fetch(self, days_by_symbol):
        def failed(message):
            return {
                symbol: PriceDownload(error=RuntimeError(f"PSX Lens: {message}"))
                for symbol in days_by_symbol
            }

        with self._lock:
            if monotonic() < self._retry_after:
                return failed("temporarily unavailable")
        days = next(iter(days_by_symbol.values()))
        start, end = days[0], days[-1]
        try:
            response = _session().get(
                "https://api.psxlens.com/v1/prices",
                params={
                    "symbols": ",".join(days_by_symbol),
                    "date_from": start.isoformat(),
                    "date_to": end.isoformat(),
                    "limit": (end - start).days + 1,
                },
                timeout=(3, 5),
            )
            response.raise_for_status()
            payload = response.json()
            if (
                not isinstance(payload, dict) or payload.get("adjusted") is not False
                or not isinstance(payload.get("data"), dict)
            ):
                return failed("invalid response or non-raw candles")
        except requests.HTTPError as error:
            status = error.response.status_code
            if status == 429:
                self._cooldown(_rate_limit_delay(error.response))
            elif status in (401, 403) or status >= 500:
                self._cooldown(30)
            return failed(f"HTTP {status}")
        except requests.exceptions.JSONDecodeError:
            return failed("invalid JSON response")
        except requests.RequestException as error:
            self._cooldown(30)
            return failed(str(error))

        results = {}
        for symbol, requested in days_by_symbol.items():
            result = results[symbol] = PriceDownload()
            entry = payload["data"].get(symbol)
            if entry is None:
                continue
            if (
                not isinstance(entry, dict) or entry.get("symbol") != symbol
                or not isinstance(entry.get("data"), list)
                or not all(isinstance(row, dict) for row in entry["data"])
            ):
                result.error = RuntimeError(f"PSX Lens: invalid price entry for {symbol}")
                continue
            try:
                frame = normalize_price_data(pd.DataFrame(entry["data"], dtype=object), symbol)
                frame = frame.loc[frame["date"].isin({day.isoformat() for day in requested})]
                if not frame.empty:
                    result.frames["psx_lens"] = frame
            except (ValueError, TypeError, AttributeError) as error:
                result.error = RuntimeError(f"PSX Lens: invalid candles for {symbol} ({error})")
        return results

    def _cooldown(self, seconds):
        with self._lock:
            self._retry_after = max(self._retry_after, monotonic() + seconds)


class PriceRouter:
    def __init__(self, hosts=_YAHOO_HOSTS, *, lens=None):
        self.lens = lens
        self._hosts = hosts
        self._latency = dict.fromkeys(hosts)
        self._inflight = dict.fromkeys(hosts, 0)
        self._retry_after = dict.fromkeys(hosts, 0.0)
        self._lock = Lock()
        self._fallback_slots = BoundedSemaphore(2)

    def _choose_host(self, tried):
        with self._lock:
            now = monotonic()
            hosts = [host for host in self._hosts if host not in tried and self._retry_after[host] <= now]
            if not hosts:
                return None
            def cost(host):
                latency, inflight = self._latency[host], self._inflight[host]
                if latency is None:
                    return 2.0 * inflight if inflight else -1.0
                return latency * (1 + inflight)

            host = min(hosts, key=cost)
            self._inflight[host] += 1
            return host

    def _release_host(self, host, elapsed, cooldown, rate_limited):
        with self._lock:
            self._inflight[host] -= 1
            if elapsed is not None:
                previous = self._latency[host]
                self._latency[host] = elapsed if previous is None else 0.7 * previous + 0.3 * elapsed
            if cooldown:
                retry_time = monotonic() + cooldown
                for affected in self._hosts if rate_limited else (host,):
                    self._retry_after[affected] = max(retry_time, self._retry_after[affected])

    def fetch(self, symbol, days):
        result = PriceDownload()
        remaining = {day.isoformat(): day for day in days}
        errors = []

        def accept(frame, source):
            cleaned = normalize_price_data(frame, symbol)
            malformed = len(cleaned) != len(frame)
            cleaned = cleaned.loc[cleaned["date"].isin(remaining)]
            if not cleaned.empty:
                result.frames[source] = cleaned
                for day in cleaned["date"]:
                    remaining.pop(day)
            return malformed

        tried = set()
        while (host := self._choose_host(tried)) is not None:
            tried.add(host)
            started = monotonic()
            elapsed = None
            cooldown = 0
            rate_limited = False
            try:
                raw = _yahoo_prices(host, symbol, days[0], days[-1])
                accept(raw, "yahoo_finance")
                elapsed = monotonic() - started
                break  # Both Yahoo hosts serve the same chart feed.
            except requests.HTTPError as error:
                status = error.response.status_code
                if status == 429:
                    rate_limited = True
                    cooldown = _rate_limit_delay(error.response)
                elif status in (401, 403) or status >= 500:
                    cooldown = 30
                errors.append(f"{host}: {error}")
                if status == 404:
                    break  # Neither mirror lists this ticker or requested range.
            except requests.RequestException as error:
                cooldown = 30
                errors.append(f"{host}: {error}")
            except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
                errors.append(f"{host}: invalid data ({error})")
            finally:
                self._release_host(host, elapsed, cooldown, rate_limited)

        if remaining:
            try:
                with self._fallback_slots:
                    raw = psxdata.stocks(
                        symbol, start=min(remaining.values()), end=max(remaining.values()), cache=False,
                    )
                if accept(raw, "psxdata_api"):
                    raise ValueError("the response contained invalid or duplicate candles")
                result.checked.update(remaining.values())
            except (PSXDataError, requests.RequestException, ValueError, RuntimeError,
                    KeyError, TypeError, AttributeError) as error:
                errors.append(f"psxdata: {error}")
                result.error = RuntimeError("; ".join(errors))
        return result


PRICE_ROUTER = PriceRouter(lens=PSXLensClient())
