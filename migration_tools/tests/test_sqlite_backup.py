from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from migration_tools.common import MigrationToolError
from migration_tools.sqlite_backup import backup_sqlite


class SQLiteBackupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.source = self.root / "source.sqlite"
        connection = sqlite3.connect(self.source)
        try:
            connection.executescript(
                """
                PRAGMA foreign_keys=ON;
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    password_hash TEXT NOT NULL
                );
                CREATE TABLE farms (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL REFERENCES users(id),
                    notes BLOB
                );
                CREATE INDEX idx_farms_user ON farms(user_id);
                INSERT INTO users VALUES (7, 'unchanged-hash');
                INSERT INTO farms VALUES (11, 7, X'0001FF');
                """
            )
        finally:
            connection.close()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_backup_copies_and_verifies_all_rows_without_changing_source(self) -> None:
        before = hashlib.sha256(self.source.read_bytes()).hexdigest()
        destination = self.root / "verified.sqlite"

        result = backup_sqlite(self.source, destination)

        self.assertEqual(result["table_count"], 2)
        self.assertEqual(result["row_count"], 2)
        self.assertEqual(result["integrity_check"], "ok")
        self.assertEqual(result["foreign_key_violations"], 0)
        self.assertTrue(result["schema_and_data_match"])
        self.assertEqual(
            hashlib.sha256(self.source.read_bytes()).hexdigest(),
            before,
        )

    def test_backup_refuses_to_overwrite_an_existing_destination(self) -> None:
        destination = self.root / "existing.sqlite"
        destination.write_bytes(b"keep")

        with self.assertRaises(MigrationToolError):
            backup_sqlite(self.source, destination)

        self.assertEqual(destination.read_bytes(), b"keep")


if __name__ == "__main__":
    unittest.main()
