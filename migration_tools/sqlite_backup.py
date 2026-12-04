from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from migration_tools.common import MigrationToolError, quote_identifier


def _encoded_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {"blob": base64.b64encode(value).decode("ascii")}
    return value


def _snapshot(connection: sqlite3.Connection) -> dict[str, Any]:
    integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
    foreign_key_violations = connection.execute(
        "PRAGMA foreign_key_check"
    ).fetchall()
    schema_rows = connection.execute(
        """
        SELECT type, name, tbl_name, sql
        FROM sqlite_master
        WHERE name NOT LIKE 'sqlite_%'
        ORDER BY type, name
        """
    ).fetchall()
    schema_digest = hashlib.sha256(
        json.dumps(
            [tuple(row) for row in schema_rows],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()

    tables: dict[str, dict[str, Any]] = {}
    for (table_name,) in connection.execute(
        """
        SELECT name FROM sqlite_master
        WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
        ORDER BY name
        """
    ):
        columns = connection.execute(
            f"PRAGMA table_info({quote_identifier(table_name)})"
        ).fetchall()
        primary_key = [
            row[1]
            for row in sorted(columns, key=lambda row: row[5])
            if row[5]
        ]
        order_by = primary_key or [row[1] for row in columns]
        ordering = ", ".join(quote_identifier(column) for column in order_by)
        digest = hashlib.sha256()
        count = 0
        for row in connection.execute(
            f"SELECT * FROM {quote_identifier(table_name)} ORDER BY {ordering}"
        ):
            payload = json.dumps(
                [_encoded_value(value) for value in row],
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
            digest.update(payload.encode("utf-8"))
            digest.update(b"\n")
            count += 1
        tables[table_name] = {"row_count": count, "sha256": digest.hexdigest()}

    return {
        "integrity_check": integrity,
        "foreign_key_violations": len(foreign_key_violations),
        "schema_sha256": schema_digest,
        "tables": tables,
    }


def backup_sqlite(source: str | Path, destination: str | Path) -> dict[str, Any]:
    source_path = Path(source).expanduser().resolve(strict=True)
    destination_path = Path(destination).expanduser().resolve()
    if source_path == destination_path:
        raise MigrationToolError("Backup destination cannot be the SQLite source.")
    if destination_path.exists():
        raise MigrationToolError("Backup destination already exists; refusing to overwrite.")
    if not destination_path.parent.is_dir():
        raise MigrationToolError("Backup destination directory must already exist.")

    source_connection = sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)
    created_destination = False
    try:
        source_snapshot = _snapshot(source_connection)
        if source_snapshot["integrity_check"] != "ok":
            raise MigrationToolError("SQLite source integrity check failed.")
        if source_snapshot["foreign_key_violations"]:
            raise MigrationToolError("SQLite source has foreign-key violations.")

        with destination_path.open("xb"):
            created_destination = True
        destination_connection = sqlite3.connect(destination_path)
        try:
            source_connection.backup(destination_connection)
        finally:
            destination_connection.close()
    except (OSError, sqlite3.Error, TypeError, ValueError):
        if created_destination:
            destination_path.unlink()
        raise
    finally:
        source_connection.close()

    backup_connection = sqlite3.connect(
        destination_path.as_uri() + "?mode=ro", uri=True
    )
    try:
        backup_snapshot = _snapshot(backup_connection)
    finally:
        backup_connection.close()

    if backup_snapshot["integrity_check"] != "ok":
        raise MigrationToolError("SQLite backup integrity check failed.")
    if backup_snapshot["foreign_key_violations"]:
        raise MigrationToolError("SQLite backup has foreign-key violations.")
    if backup_snapshot != source_snapshot:
        raise MigrationToolError(
            "SQLite backup verification did not match the source snapshot."
        )

    return {
        "backup_path": str(destination_path),
        "table_count": len(backup_snapshot["tables"]),
        "row_count": sum(
            table["row_count"] for table in backup_snapshot["tables"].values()
        ),
        "integrity_check": backup_snapshot["integrity_check"],
        "foreign_key_violations": backup_snapshot["foreign_key_violations"],
        "schema_and_data_match": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create and verify a non-overwriting SQLite online backup."
    )
    parser.add_argument("--source", required=True, help="SQLite source database.")
    parser.add_argument("--destination", required=True, help="New backup file path.")
    parser.add_argument(
        "--confirm-sensitive-backup",
        action="store_true",
        help="Confirm the backup contains personal and authentication data.",
    )
    args = parser.parse_args(argv)
    if not args.confirm_sensitive_backup:
        print("ERROR: --confirm-sensitive-backup is required.")
        return 2
    try:
        result = backup_sqlite(args.source, args.destination)
    except (MigrationToolError, OSError, sqlite3.Error, ValueError, TypeError) as exc:
        print(f"ERROR: SQLite backup failed ({type(exc).__name__}); details withheld.")
        return 2

    print("BACKUP=VERIFIED")
    print("TABLE_COUNT=" + str(result["table_count"]))
    print("ROW_COUNT=" + str(result["row_count"]))
    print("INTEGRITY_CHECK=" + result["integrity_check"])
    print("FOREIGN_KEY_VIOLATIONS=" + str(result["foreign_key_violations"]))
    print("SCHEMA_AND_DATA_MATCH=PASS")
    print("BACKUP_PATH=" + result["backup_path"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
