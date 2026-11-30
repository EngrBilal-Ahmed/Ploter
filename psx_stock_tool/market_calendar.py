"""Published PSX holidays and end-of-day availability for price synchronization."""

from datetime import date, time, timedelta
import logging
import re
from threading import Lock
from time import monotonic

from bs4 import BeautifulSoup
import requests


_HOLIDAYS_URL = "https://www.psx.com.pk/psx/exchange/general/calendar-holidays"
_FRESHNESS_URL = "https://api.psxlens.com/v1/freshness"
_TIMEOUT = (2, 3)
# The Friday post-close session may run until 16:50 PKT.
EARLIEST_DAILY_CHECK = time(17)
_MONTHS = dict(zip(
    "January February March April May June July August September October November December".split(),
    range(1, 13),
))
_DAY = r"\d{1,2}(?:\s*(?:st|nd|rd|th))?"
_DATES = re.compile(
    rf"(?<!\d)({_DAY}(?:\s*(?:,|&|and|to|[-\u2013])\s*{_DAY})*)"
    rf"\s+({'|'.join(_MONTHS)})\s*,?\s*(\d{{4}})\b",
)
logger = logging.getLogger(__name__)


def _parse_holidays(html):
    page = BeautifulSoup(html, "html.parser")
    for table in page.find_all("table"):
        headers = [cell.get_text(" ", strip=True).casefold() for cell in table.find_all("th")]
        if "name of holiday" in headers and "date" in headers:
            break
    else:
        raise ValueError("holiday table not found")

    date_column = headers.index("date")
    holidays = set()
    for row in table.find_all("tr"):
        cells = row.find_all("td")
        if not cells or not cells[0].get_text(strip=True).isdigit():
            continue
        if len(cells) <= date_column:
            raise ValueError("holiday row has no date")
        # Discard lunar-calendar annotations, which are not Gregorian trading dates.
        text = re.sub(r"\([^)]*\)", "", cells[date_column].get_text(" ", strip=True))
        matches = _DATES.findall(text)
        if not matches:
            raise ValueError(f"unrecognized holiday date: {text.strip()}")
        for day_text, month, year in matches:
            days = [int(day) for day in re.findall(r"\d+", day_text)]
            first = date(int(year), _MONTHS[month], days[0])
            if re.search(r"\bto\b|[-\u2013]", day_text):
                last = first.replace(day=days[-1])
                holidays.update(first + timedelta(days=offset) for offset in range((last - first).days + 1))
            else:
                holidays.update(first.replace(day=day) for day in days)
    if not holidays:
        raise ValueError("holiday table was empty")
    return frozenset(holidays)


def _latest_published_session(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("invalid freshness response")
    for item in payload["data"]:
        if isinstance(item, dict) and item.get("dataset") == "prices":
            latest = item.get("latest_session")
            return date.fromisoformat(latest) if isinstance(latest, str) else None
    raise ValueError("price freshness data not found")


class MarketCalendar:
    def __init__(self):
        self._lock = Lock()
        self._holidays = frozenset()
        self._holiday_retry = 0.0
        self._freshness_day = None
        self._freshness_retry = 0.0
        self._published = False

    def holidays(self):
        with self._lock:
            if monotonic() >= self._holiday_retry:
                try:
                    response = requests.get(_HOLIDAYS_URL, timeout=_TIMEOUT)
                    response.raise_for_status()
                    self._holidays = _parse_holidays(response.text)
                    self._holiday_retry = monotonic() + 6 * 60 * 60
                except (requests.RequestException, ValueError) as error:
                    logger.warning("Could not refresh the PSX holiday calendar: %s", error)
                    self._holiday_retry = monotonic() + 5 * 60
            return self._holidays

    def daily_prices_published(self, today):
        with self._lock:
            if today != self._freshness_day:
                self._freshness_day = today
                self._freshness_retry = 0.0
                self._published = False
            if not self._published and monotonic() >= self._freshness_retry:
                try:
                    response = requests.get(_FRESHNESS_URL, timeout=_TIMEOUT)
                    response.raise_for_status()
                    self._published = _latest_published_session(response.json()) == today
                except (requests.RequestException, ValueError) as error:
                    logger.warning("Could not confirm today's PSX daily prices; deferring: %s", error)
                self._freshness_retry = monotonic() + 2 * 60
            return self._published


MARKET_CALENDAR = MarketCalendar()
