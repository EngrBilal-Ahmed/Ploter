"""SQLite schema migration and bulk storage shared by all price writers."""

from contextlib import closing
from datetime import datetime, timezone
import sqlite3


PRICE_COLUMNS = (
    "symbol", "date", "ldcp", "open", "high", "low", "close",
    "change", "change_pct", "volume",
)
STORAGE_COLUMNS = (*PRICE_COLUMNS, "source", "updated_at", "fetched_at")
_COLUMN_NAMES = ", ".join(STORAGE_COLUMNS)
_PRICE_SCHEMA = """
    id INTEGER NOT NULL UNIQUE CHECK(typeof(id) = 'integer'),
    symbol TEXT NOT NULL,
    date TEXT NOT NULL,
    ldcp REAL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    change REAL,
    change_pct REAL,
    volume BIGINT,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    PRIMARY KEY (symbol, date)
"""
API_PRICE_SOURCES = ("psxdata_api", "yahoo_finance", "psx_lens")


def _refresh_api_changes(connection):
    """Only incoming candles and their immediate successors can have new LDCPs."""
    connection.execute(
        f"""
        WITH affected(symbol, date) AS (
            SELECT symbol, date FROM incoming_stock_prices
            UNION
            SELECT incoming.symbol, (
                SELECT date FROM stock_prices AS next
                WHERE next.symbol = incoming.symbol AND next.date > incoming.date
                ORDER BY next.date LIMIT 1
            )
            FROM incoming_stock_prices AS incoming
        ), previous_prices AS MATERIALIZED (
            SELECT prices.symbol, prices.date, prices.close, (
                SELECT close FROM stock_prices AS previous
                WHERE previous.symbol = prices.symbol AND previous.date < prices.date
                ORDER BY previous.date DESC LIMIT 1
            ) AS ldcp
            FROM affected JOIN stock_prices AS prices USING (symbol, date)
            WHERE prices.source IN ({", ".join("?" for _ in API_PRICE_SOURCES)})
        ), changes AS (
            SELECT symbol, date, ldcp, close - ldcp AS change,
                   ((close - ldcp) / NULLIF(ldcp, 0)) * 100 AS change_pct
            FROM previous_prices
        )
        UPDATE stock_prices
        SET ldcp = changes.ldcp,
            change = changes.change,
            change_pct = changes.change_pct,
            updated_at = ?
        FROM changes
        WHERE stock_prices.symbol = changes.symbol AND stock_prices.date = changes.date
          AND (stock_prices.ldcp IS NOT changes.ldcp
               OR stock_prices.change IS NOT changes.change
               OR stock_prices.change_pct IS NOT changes.change_pct)
        """,
        (*API_PRICE_SOURCES, datetime.now(timezone.utc).isoformat()),
    )


def is_clustered(connection):
    keys = {row[1]: row[5] for row in connection.execute("PRAGMA table_info(stock_prices)")}
    # WITHOUT ROWID tables expose their primary-key order via index_info.
    clustered_key = [row[2] for row in connection.execute("PRAGMA index_info(stock_prices)")]
    return keys.get("symbol") == 1 and keys.get("date") == 2 and clustered_key == ["symbol", "date"]


def initialize_database(connection):
    """Initialize a fresh cache; an existing legacy cache needs an explicit backup/migration."""
    existing = connection.execute(
        "SELECT type FROM sqlite_master WHERE name = 'stock_prices' COLLATE NOCASE"
    ).fetchone()
    if existing is not None and not is_clustered(connection):
        raise sqlite3.DatabaseError(
            r"Legacy price cache: close the app and run scripts\migrate_price_cache.py first."
        )
    connection.execute(f"CREATE TABLE IF NOT EXISTS stock_prices ({_PRICE_SCHEMA}) WITHOUT ROWID")
    connection.execute("CREATE INDEX IF NOT EXISTS idx_stock_prices_date ON stock_prices (date)")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS price_sync_checks (
            symbol TEXT NOT NULL,
            date TEXT NOT NULL,
            checked_at TEXT NOT NULL,
            PRIMARY KEY (symbol, date)
        ) WITHOUT ROWID
        """
    )


def load_app_setting(database_file, key):
    with closing(sqlite3.connect(database_file)) as connection, connection:
        initialize_database(connection)
        row = connection.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key = ?", (key,),
        ).fetchone()
    return row[0] if row else None


def save_app_setting(database_file, key, value):
    with closing(sqlite3.connect(database_file)) as connection, connection:
        initialize_database(connection)
        connection.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (?, ?)
            ON CONFLICT(setting_key) DO UPDATE SET setting_value = excluded.setting_value
            """,
            (key, value),
        )


def migrate_price_table(connection):
    """Rebuild the prices inside the caller's migration transaction."""
    columns = {row[1] for row in connection.execute("PRAGMA table_xinfo(stock_prices)")}
    required = {"symbol", "date", "open", "high", "low", "close", "volume"}
    if not required <= columns or columns - {"id", *STORAGE_COLUMNS}:
        raise sqlite3.DatabaseError("Unrecognized stock_prices schema; no columns were discarded.")
    schema_objects = connection.execute(
        """
        SELECT name, sql FROM sqlite_master
        WHERE tbl_name = 'stock_prices' AND type IN ('index', 'trigger') AND sql IS NOT NULL
        """
    ).fetchall()
    connection.execute(f"CREATE TABLE stock_prices_migrating ({_PRICE_SCHEMA}) WITHOUT ROWID")
    timestamp = datetime.now(timezone.utc).isoformat()
    previous_close = "LAG(close) OVER (PARTITION BY symbol ORDER BY date)"
    ldcp = "ldcp" if "ldcp" in columns else "previous_close"
    defaults = {
        "id": "rowid", "source": "'psxdata_api'",
        "updated_at": "fetched_at" if "fetched_at" in columns else ":timestamp",
        "fetched_at": "updated_at" if "updated_at" in columns else ":timestamp",
        "ldcp": "previous_close", "change": f"close - {ldcp}",
        "change_pct": f"((close - {ldcp}) / NULLIF({ldcp}, 0)) * 100",
    }
    backfill = not {"ldcp", "change", "change_pct"} <= columns
    original = (
        f"(SELECT *, {defaults['id']} AS legacy_id, {previous_close} AS previous_close "
        "FROM stock_prices)" if backfill else "stock_prices"
    )
    if backfill:
        defaults["id"] = "legacy_id"
    projected = ", ".join(
        column if column in columns else defaults[column] for column in ("id", *STORAGE_COLUMNS)
    )
    connection.execute(
        f"INSERT INTO stock_prices_migrating (id, {_COLUMN_NAMES}) "
        f"SELECT {projected} FROM {original} ORDER BY symbol, date",
        {"timestamp": timestamp},
    )
    counts = connection.execute(
        "SELECT (SELECT COUNT(*) FROM stock_prices), (SELECT COUNT(*) FROM stock_prices_migrating)"
    ).fetchone()
    if counts[0] != counts[1] or connection.execute(
        f"SELECT {projected} FROM {original} EXCEPT "
        f"SELECT id, {_COLUMN_NAMES} FROM stock_prices_migrating LIMIT 1",
        {"timestamp": timestamp},
    ).fetchone():
        raise sqlite3.DatabaseError("Price verification failed; the migration was not applied.")
    connection.execute("DROP TABLE stock_prices")
    connection.execute("ALTER TABLE stock_prices_migrating RENAME TO stock_prices")
    for name, sql in schema_objects:
        if name != "idx_stock_prices_symbol_date":  # Replaced by the clustered primary key.
            connection.execute(sql)
    initialize_database(connection)
    return counts[1]


def stage_price_rows(connection, records, source):
    """Stage rows on disk; the last occurrence of a symbol/date wins."""
    connection.execute(
        """
        CREATE TEMP TABLE IF NOT EXISTS incoming_stock_prices (
            symbol TEXT NOT NULL,
            date TEXT NOT NULL,
            ldcp REAL,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            change REAL,
            change_pct REAL,
            volume BIGINT,
            source TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (symbol, date)
        )
        """
    )
    timestamp = datetime.now(timezone.utc).isoformat()
    assignments = ", ".join(
        f"{column} = excluded.{column}" for column in STORAGE_COLUMNS[2:]
    )
    placeholders = ", ".join("?" for _ in STORAGE_COLUMNS)
    connection.executemany(
        f"""
        INSERT INTO incoming_stock_prices ({_COLUMN_NAMES})
        VALUES ({placeholders})
        ON CONFLICT(symbol, date) DO UPDATE SET {assignments}
        """,
        ((*record, source, timestamp, timestamp) for record in records),
    )


def upsert_staged_prices(connection, *, overwrite=True):
    """Merge a staged import atomically and return unique inserted/updated counts."""
    total = connection.execute("SELECT COUNT(*) FROM incoming_stock_prices").fetchone()[0]
    existing_count = connection.execute(
        """
        SELECT COUNT(*) FROM incoming_stock_prices incoming
        JOIN stock_prices existing USING (symbol, date)
        """
    ).fetchone()[0]
    assignments = ", ".join(
        f"{column} = excluded.{column}" for column in STORAGE_COLUMNS[2:]
    )
    conflict = f"DO UPDATE SET {assignments}" if overwrite else "DO NOTHING"
    last_id = connection.execute("SELECT COALESCE(MAX(id), 0) FROM stock_prices").fetchone()[0]
    incoming_columns = ", ".join(f"incoming.{column}" for column in STORAGE_COLUMNS)
    connection.execute(
        f"""
        INSERT INTO stock_prices (id, {_COLUMN_NAMES})
        SELECT COALESCE(existing.id, ? + ROW_NUMBER() OVER (ORDER BY incoming.symbol, incoming.date)),
               {incoming_columns}
        FROM incoming_stock_prices AS incoming LEFT JOIN stock_prices AS existing USING (symbol, date)
        WHERE 1
        ON CONFLICT(symbol, date) {conflict}
        """,
        (last_id,),
    )
    _refresh_api_changes(connection)
    connection.execute("DELETE FROM incoming_stock_prices")
    return total - existing_count, existing_count if overwrite else 0
