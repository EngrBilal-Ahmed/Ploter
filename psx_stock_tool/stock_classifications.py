"""Current sector and index membership published by the PSX stock screener."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json

from bs4 import BeautifulSoup
import requests

from .database import load_app_setting, save_app_setting


_SCREENER_URL = "https://dps.psx.com.pk/screener"
_CACHE_KEY = "psx_stock_classifications"


@dataclass(frozen=True)
class StockClassification:
    sector: str
    indices: tuple[str, ...]


@dataclass(frozen=True)
class ClassificationSnapshot:
    updated_at: datetime
    stocks: dict[str, StockClassification]


def parse_stock_classifications(html):
    page = BeautifulSoup(html, "html.parser")
    table = page.find("table", id="screenerTable")
    if table is None:
        raise ValueError("PSX screener table not found.")
    headers = [cell.get_text(" ", strip=True).casefold() for cell in table.select("thead th")]
    try:
        symbol_col, sector_col, index_col = (headers.index(label) for label in ("symbol", "sector", "listed in"))
    except ValueError as error:
        raise ValueError("PSX screener table is missing stock classification columns.") from error
    last_column = max(symbol_col, sector_col, index_col)
    sector_names = {
        option["value"]: option.get_text(" ", strip=True)
        for option in page.select('select[name="sector"] option[value]')
        if option["value"]
    }

    stocks = {}
    for row in table.select("tbody tr"):
        cells = row.find_all("td", recursive=False)
        if len(cells) <= last_column:
            raise ValueError("Incomplete stock classification row in the PSX screener.")
        link = cells[symbol_col].find("a")
        symbol = link.get_text(strip=True).upper() if link else ""
        if not symbol:
            raise ValueError("PSX screener stock row has no symbol.")
        sector_code = cells[sector_col].get_text(" ", strip=True)
        sector = sector_names.get(sector_code, sector_code)
        indices = tuple(sorted({
            index.strip().upper()
            for index in cells[index_col].get_text(" ", strip=True).split(",")
            if index.strip()
        }))
        classification = StockClassification(sector, indices)
        if symbol in stocks and stocks[symbol] != classification:
            raise ValueError(f"Conflicting PSX stock classifications for {symbol}.")
        stocks[symbol] = classification
    if not stocks or not any(stock.sector for stock in stocks.values()) or not any(
        stock.indices for stock in stocks.values()
    ):
        raise ValueError("PSX screener did not return sector and index memberships.")
    return stocks


def load_stock_classifications(database_file):
    cached = load_app_setting(database_file, _CACHE_KEY)
    if cached is None:
        return None
    try:
        payload = json.loads(cached)
        stocks = {}
        for symbol, (sector, indices) in payload["stocks"].items():
            if not isinstance(sector, str) or not isinstance(indices, list) or not all(
                isinstance(index, str) for index in indices
            ):
                raise ValueError(f"Invalid classification for {symbol}")
            stocks[symbol] = StockClassification(sector, tuple(indices))
        updated_at = datetime.fromisoformat(payload["updated_at"])
        if not stocks or updated_at.tzinfo is None:
            raise ValueError("Missing classifications or refresh time")
        return ClassificationSnapshot(updated_at.astimezone(timezone.utc), stocks)
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("Cached sector and index data is invalid; refresh it from PSX.") from error


def refresh_stock_classifications(database_file):
    response = requests.get(_SCREENER_URL, timeout=(3, 10))
    response.raise_for_status()
    stocks = parse_stock_classifications(response.content)
    updated_at = datetime.now(timezone.utc)
    save_app_setting(database_file, _CACHE_KEY, json.dumps({
        "updated_at": updated_at.isoformat(),
        "stocks": {symbol: (stock.sector, stock.indices) for symbol, stock in stocks.items()},
    }))
    return ClassificationSnapshot(updated_at, stocks)
