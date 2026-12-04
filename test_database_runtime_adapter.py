import os
import ssl
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

from database.db import (
    DatabaseConfigurationError,
    DatabaseConnectionError,
    DatabaseConnection,
    _bind_qmark_parameters,
    _normalize_database_value,
    _postgresql_compatible_statement,
    create_database_engine,
    resolve_database_url,
    verify_database_connection,
)
from database.models import Base


class DatabaseRuntimeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_database_engine(
            URL.create("sqlite+pysqlite", database=":memory:")
        )
        Base.metadata.create_all(self.engine)
        self.connection = DatabaseConnection(self.engine.connect())

    def tearDown(self):
        self.connection.close()
        self.engine.dispose()

    def test_qmark_binding_ignores_quoted_text_and_sql_comments(self):
        statement, parameters = _bind_qmark_parameters(
            "SELECT '?' AS literal, ? AS value, \"?\" AS identifier -- ?\n"
            "/* ? /* ? */ */",
            (7,),
        )

        self.assertIn("'?' AS literal", str(statement))
        self.assertIn(":db_param_0 AS value", str(statement))
        self.assertIn('"?" AS identifier -- ?', str(statement))
        self.assertEqual(parameters, {"db_param_0": 7})

    def test_qmark_binding_rejects_mismatched_parameters(self):
        with self.assertRaisesRegex(ValueError, "placeholder count"):
            _bind_qmark_parameters("SELECT ?", ())

    def test_postgresql_statement_conversion_preserves_sqlite_ordering_behavior(self):
        statement = (
            "SELECT id FROM disease_scans "
            "ORDER BY datetime(created_at) DESC, id DESC"
        )
        self.assertEqual(
            _postgresql_compatible_statement(statement),
            "SELECT id FROM disease_scans ORDER BY created_at DESC, id DESC",
        )

    def test_datetime_row_normalization_preserves_fractional_seconds(self):
        value = datetime(2026, 12, 2, 15, 23, 0, 123456)

        self.assertEqual(
            _normalize_database_value(value),
            "2026-12-02 15:23:00.123456",
        )

    def test_connection_verification_runs_read_only_probe_and_enforces_postgres(self):
        verify_database_connection(self.engine)

        with self.assertRaisesRegex(
            DatabaseConfigurationError, "REQUIRE_POSTGRES"
        ):
            verify_database_connection(self.engine, require_postgres=True)

    def test_connection_failure_message_does_not_expose_driver_details(self):
        engine = Mock()
        engine.connect.side_effect = SQLAlchemyError("sensitive connection detail")

        with self.assertRaises(DatabaseConnectionError) as error:
            verify_database_connection(engine, require_postgres=True)

        self.assertIn("SQLAlchemyError", str(error.exception))
        self.assertNotIn("sensitive connection detail", str(error.exception))

    def test_render_require_mode_is_gated_and_uses_encrypted_tls(self):
        url = "postgresql+pg8000://farmer:secret@dpg-test-a/farmer_ai"
        with patch.dict(
            os.environ,
            {"DATABASE_PROVIDER": "render", "DATABASE_SSL_MODE": "require"},
        ):
            resolved = resolve_database_url(url)
            with patch("database.db.create_engine") as create_engine:
                create_database_engine(url)

        self.assertEqual(resolved.query["sslmode"], "require")
        ssl_context = create_engine.call_args.kwargs["connect_args"]["ssl_context"]
        self.assertFalse(ssl_context.check_hostname)
        self.assertEqual(ssl_context.verify_mode, ssl.CERT_NONE)

    def test_require_mode_is_rejected_outside_render_provider(self):
        with patch.dict(os.environ, {"DATABASE_PROVIDER": ""}):
            with self.assertRaisesRegex(
                DatabaseConfigurationError, "only enabled for the Render"
            ):
                resolve_database_url(
                    "postgresql+pg8000://farmer@db.example.invalid/farmer_ai"
                    "?sslmode=require"
                )

    def test_postgresql_begin_immediate_uses_transaction_scoped_advisory_lock(self):
        connection = Mock()
        connection.dialect = SimpleNamespace(name="postgresql")
        connection.in_transaction.return_value = True
        adapter = DatabaseConnection(connection)

        adapter.execute("BEGIN IMMEDIATE")

        connection.begin.assert_not_called()
        connection.exec_driver_sql.assert_called_once_with(
            "SELECT pg_advisory_xact_lock(731942685023114221)"
        )

    def test_database_connection_preserves_rows_ids_and_transactions(self):
        self.connection.row_factory = object
        cursor = self.connection.cursor()
        cursor.execute(
            "INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)",
            ("Test Farmer", "adapter@example.invalid", "unchanged-hash"),
        )
        user_id = cursor.lastrowid
        self.assertIsNotNone(user_id)
        self.connection.commit()

        row = self.connection.execute(
            "SELECT id, name, password_hash FROM users WHERE id = ?", (user_id,)
        ).fetchone()
        self.assertEqual(row[0], user_id)
        self.assertEqual(row["name"], "Test Farmer")
        self.assertEqual(dict(row)["password_hash"], "unchanged-hash")

        self.connection.execute(
            "INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)",
            ("Rolled Back", "rollback@example.invalid", "hash"),
        )
        self.connection.rollback()
        count = self.connection.execute(
            "SELECT COUNT(*) AS count FROM users"
        ).fetchone()
        self.assertEqual(count["count"], 1)

    def test_begin_immediate_and_rowcount_remain_supported_on_sqlite(self):
        self.connection.execute("BEGIN IMMEDIATE")
        self.connection.execute(
            "INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)",
            ("Locked", "lock@example.invalid", "hash"),
        )
        updated = self.connection.execute(
            "UPDATE users SET location = ? WHERE email = ?",
            ("Telangana", "lock@example.invalid"),
        )
        self.assertEqual(updated.rowcount, 1)
        self.connection.commit()


if __name__ == "__main__":
    unittest.main()
