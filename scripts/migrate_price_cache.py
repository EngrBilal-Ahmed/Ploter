"""Back up a legacy SQLite price cache and organize its rows by symbol and date."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import sys

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from psx_stock_tool.database import is_clustered, migrate_price_table


def _backup_database(database_uri, backup):
    with backup.open("xb"):
        pass
    try:
        with (
            closing(sqlite3.connect(database_uri + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(backup)) as target,
        ):
            source.backup(target)
    except BaseException:
        backup.unlink()
        raise


def migrate(database_file, backup_file=None):
    database = Path(database_file).resolve(strict=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    backup = (
        Path(backup_file).resolve() if backup_file is not None
        else database.with_name(f"{database.name}.backup-{stamp}")
    )
    if backup == database:
        raise ValueError("The backup path must differ from the database path.")
    uri = database.as_uri()
    with closing(sqlite3.connect(uri + "?mode=rw", uri=True, timeout=5)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        if is_clustered(connection):
            return None
        if not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'stock_prices' AND type = 'table'"
        ).fetchone():
            raise sqlite3.DatabaseError("No stock_prices table was found. Nothing was changed.")
        _backup_database(uri, backup)
        print(f"Backup saved to: {backup}", flush=True)
        # Existing views/foreign keys keep referring to the original public table name.
        connection.execute("PRAGMA legacy_alter_table = ON")
        count = migrate_price_table(connection)
        if (
            connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]
            or connection.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise sqlite3.DatabaseError("Integrity verification failed; changes were rolled back.")
    return count


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", default="stock_data.db", help="Existing SQLite cache path")
    parser.add_argument("--backup", help="New backup path (default: timestamped file beside the cache)")
    args = parser.parse_args(argv)
    try:
        count = migrate(args.database, args.backup)
    except (OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"Price cache migration failed: {error}\n")
    if count is None:
        print("Already migrated; no changes made.")
    else:
        print(f"Migrated {count:,} price rows.")


if __name__ == "__main__":
    main()
