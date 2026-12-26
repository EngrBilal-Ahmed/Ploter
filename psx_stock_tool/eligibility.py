"""The dashboard's explicit eligible-scrip universe."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import requests

from .database import load_app_setting, save_app_setting


DEFAULT_ELIGIBLE_FILE = Path(__file__).resolve().parents[1] / "data" / "Eligible-Scrips-REG.xml"
_REG_URL = "https://dps.psx.com.pk/data/eligible-scrips/REG.xml"
# The older filtered cache cannot recover omitted REG listings.
_REG_CACHE_KEY = "psx_intraday_reg_listings"
_STOCK_CODE = re.compile(r"[A-Z0-9]+")
_EXCLUDED_CODE = re.compile(r"^GEM|TFC[0-9]*$")
_EXCLUDED_NAME = re.compile(
    r"\b(?:prefs?|preference|preferred|warrants?|gem)\b"
    r"|\brights?\s+(?:issues?|shares?|entitlements?)\b"
    r"|\brights?(?:[-\s]*[0-9]+)?[.)\s]*$|\(\s*rights?\s*\)",
    re.IGNORECASE,
)
_DEBT_OR_FUTURES_NAME = re.compile(
    r"\b(?:sukuk|bonds?|debentures?|futures?|tfc[0-9]*)\b",
    re.IGNORECASE,
)
_FUND_NAME = re.compile(
    r"\b(?:etfs?|reits?|modarabas?)\b|\b(?:exchange[- ]traded|mutual)\s+funds?\b"
    r"|\bfunds?(?:\s+(?:limited|ltd))?[.\s]*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class RegStockSnapshot:
    updated_at: datetime
    stocks: dict[str, str]


def _parse_stocks(items, *, require_names=False):
    stocks = {}
    for item in items:
        symbol = (item.findtext("symbol_code") or "").strip().upper()
        if not symbol:
            raise ValueError("The eligibility file contains a blank symbol")
        name = (item.findtext("symbol_name") or "").strip()
        if require_names and not name:
            raise ValueError(f"The PSX REG list has no security name for {symbol}.")
        name = name or symbol
        if symbol in stocks and stocks[symbol] != name:
            raise ValueError(f"Conflicting eligible-stock names for {symbol}")
        stocks[symbol] = name
    if not stocks:
        raise ValueError("No symbol_code entries found in the eligibility XML")
    return stocks


def load_eligible_stocks(file=DEFAULT_ELIGIBLE_FILE):
    root = ET.parse(file).getroot()
    return _parse_stocks(item for item in root.iter() if item.find("symbol_code") is not None)


def _filter_reg_listings(listings):
    eligible = {
        symbol: name for symbol, name in listings.items()
        if _STOCK_CODE.fullmatch(symbol)
        and not _EXCLUDED_CODE.search(symbol)
        and not _EXCLUDED_NAME.search(name)
        and (not _DEBT_OR_FUTURES_NAME.search(name) or symbol.endswith("ETF") or _FUND_NAME.search(name))
    }
    if not eligible:
        raise ValueError("No eligible REG listings were found.")
    return eligible


def load_local_reg_stocks(file=DEFAULT_ELIGIBLE_FILE):
    return _filter_reg_listings(load_eligible_stocks(file))


def load_reg_stock_snapshot(database_file):
    cached = load_app_setting(database_file, _REG_CACHE_KEY)
    if cached is None:
        return None
    try:
        payload = json.loads(cached)
        updated_at = datetime.fromisoformat(payload["updated_at"])
        listings = payload["listings"]
        if (
            updated_at.tzinfo is None or not isinstance(listings, dict)
            or not all(isinstance(name, str) and name.strip() for name in listings.values())
        ):
            raise ValueError("Invalid REG stock snapshot")
        return RegStockSnapshot(updated_at.astimezone(timezone.utc), _filter_reg_listings(listings))
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError("Cached PSX REG stock data is invalid; refresh the eligible stocks.") from error


def refresh_reg_stocks(database_file):
    response = requests.get(_REG_URL, timeout=(3, 10))
    response.raise_for_status()
    root = ET.fromstring(response.content)
    if root.tag != "eligible_data":
        raise ValueError("PSX did not return a REG eligibility XML file.")
    listings = _parse_stocks(root.findall("./data/data"), require_names=True)
    stocks = _filter_reg_listings(listings)
    updated_at = datetime.now(timezone.utc)
    save_app_setting(database_file, _REG_CACHE_KEY, json.dumps({
        "updated_at": updated_at.isoformat(), "listings": listings,
    }))
    return RegStockSnapshot(updated_at, stocks)


def register_eligible_stocks(connection, stocks):
    connection.execute("CREATE TEMP TABLE eligible_symbols (symbol TEXT PRIMARY KEY)")
    connection.executemany("INSERT INTO eligible_symbols VALUES (?)", ((s,) for s in stocks))
