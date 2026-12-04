"""Explicit SQLAlchemy engine and session helpers for isolated database use."""

from __future__ import annotations

import math
import os
import re
import ssl
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import date, datetime
from typing import Any, Mapping, Sequence

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, URL, make_url
from sqlalchemy.exc import (
    ArgumentError,
    IntegrityError as SQLAlchemyIntegrityError,
    OperationalError as SQLAlchemyOperationalError,
    SQLAlchemyError,
)
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import Base


_POSTGRES_SSL_MODES = {"verify-full", "require"}


class DatabaseConfigurationError(RuntimeError):
    """Raised when DATABASE_URL is missing or unsupported."""


class DatabaseConnectionError(RuntimeError):
    """Raised when the configured database cannot be reached."""


class DatabaseRow(Mapping[str, Any]):
    """Mapping-style row that also preserves the positional access used by the app."""

    def __init__(self, values: Mapping[str, Any]) -> None:
        self._values = {
            key: _normalize_database_value(value) for key, value in values.items()
        }
        self._keys = tuple(self._values)

    def __getitem__(self, key: str | int) -> Any:
        if isinstance(key, int):
            return self._values[self._keys[key]]
        return self._values[key]

    def __iter__(self):
        return iter(self._keys)

    def __len__(self) -> int:
        return len(self._keys)

    def keys(self):
        return self._values.keys()


def _normalize_database_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, date):
        return value.isoformat()
    return value


def _bind_qmark_parameters(
    statement: str, parameters: Sequence[Any] | Mapping[str, Any] | None
) -> tuple[Any, dict[str, Any]]:
    """Translate legacy positional markers into SQLAlchemy named parameters."""
    if isinstance(parameters, Mapping):
        return text(statement), dict(parameters)

    values = tuple(parameters or ())
    bound: dict[str, Any] = {}
    output: list[str] = []
    index = 0
    quote: str | None = None
    line_comment = False
    block_comment_depth = 0
    position = 0

    while position < len(statement):
        char = statement[position]
        following = statement[position + 1] if position + 1 < len(statement) else ""

        if line_comment:
            output.append(char)
            if char in "\r\n":
                line_comment = False
            position += 1
            continue

        if block_comment_depth:
            output.append(char)
            if char == "/" and following == "*":
                output.append(following)
                block_comment_depth += 1
                position += 2
                continue
            if char == "*" and following == "/":
                output.append(following)
                block_comment_depth -= 1
                position += 2
                continue
            position += 1
            continue

        if quote:
            output.append(char)
            if char == quote:
                if following == quote:
                    output.append(following)
                    position += 2
                    continue
                quote = None
            position += 1
            continue

        if char in ("'", '"'):
            quote = char
            output.append(char)
            position += 1
            continue
        if char == "-" and following == "-":
            line_comment = True
            output.extend((char, following))
            position += 2
            continue
        if char == "/" and following == "*":
            block_comment_depth = 1
            output.extend((char, following))
            position += 2
            continue
        if char == "?":
            if index >= len(values):
                raise ValueError("SQL placeholder count does not match parameters.")
            name = f"db_param_{index}"
            output.append(f":{name}")
            bound[name] = values[index]
            index += 1
            position += 1
            continue

        output.append(char)
        position += 1

    if index != len(values):
        raise ValueError("SQL placeholder count does not match parameters.")
    return text("".join(output)), bound


def _insert_primary_key(statement: str) -> str | None:
    if re.search(r"\bRETURNING\b", statement, re.IGNORECASE):
        return None

    match = re.match(
        r'\s*INSERT\s+INTO\s+(?:"([^"]+)"|([A-Za-z_][A-Za-z0-9_]*))',
        statement,
        re.IGNORECASE,
    )
    if not match:
        return None

    table_name = match.group(1) or match.group(2)
    table = Base.metadata.tables.get(table_name)
    if table is None:
        return None
    primary_keys = list(table.primary_key.columns)
    if len(primary_keys) != 1:
        return None
    return primary_keys[0].name


def _postgresql_compatible_statement(statement: str) -> str:
    return re.sub(
        r"\bdatetime\(\s*created_at\s*\)",
        "created_at",
        statement,
        flags=re.IGNORECASE,
    )


class DatabaseResult:
    def __init__(self, result: Any, lastrowid: int | None = None) -> None:
        self._result = result
        self.lastrowid = lastrowid
        self.rowcount = result.rowcount

    def fetchone(self) -> DatabaseRow | None:
        row = self._result.fetchone()
        return DatabaseRow(row._mapping) if row is not None else None

    def fetchall(self) -> list[DatabaseRow]:
        return [DatabaseRow(row._mapping) for row in self._result.fetchall()]


class DatabaseConnection:
    """SQLAlchemy-backed bridge for the app's existing SQLite-style query calls."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection
        self.dialect_name = connection.dialect.name
        self._lastrowid: int | None = None

    @property
    def lastrowid(self) -> int | None:
        return self._lastrowid

    @property
    def row_factory(self):
        return sqlite3.Row

    @row_factory.setter
    def row_factory(self, _factory: Any) -> None:
        return

    def cursor(self) -> DatabaseConnection:
        return self

    def execute(
        self, statement: str, parameters: Sequence[Any] | Mapping[str, Any] | None = None
    ) -> DatabaseResult:
        normalized = statement.strip().rstrip(";")
        if normalized.upper() == "BEGIN IMMEDIATE":
            if self.dialect_name == "sqlite":
                result = self._connection.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                if not self._connection.in_transaction():
                    self._connection.begin()
                # Preserve the serialization expected by SQLite's immediate lock.
                result = self._connection.exec_driver_sql(
                    "SELECT pg_advisory_xact_lock(731942685023114221)"
                )
            self._lastrowid = None
            return DatabaseResult(result)

        self._lastrowid = None
        returning = None
        if self.dialect_name == "postgresql":
            statement = _postgresql_compatible_statement(statement)
            returning = _insert_primary_key(statement)
            if returning:
                statement = statement.rstrip().rstrip(";")
                statement += (
                    " RETURNING "
                    + self._connection.dialect.identifier_preparer.quote(returning)
                )

        sql, bound = _bind_qmark_parameters(statement, parameters)
        result = self._connection.execute(sql, bound)
        if returning:
            returned = result.fetchone()
            self._lastrowid = returned[0] if returned is not None else None
        elif self.dialect_name == "sqlite":
            self._lastrowid = result.lastrowid
        return DatabaseResult(result, self._lastrowid)

    def commit(self) -> None:
        self._connection.commit()

    def rollback(self) -> None:
        self._connection.rollback()

    def close(self) -> None:
        self._connection.close()


DATABASE_INTEGRITY_ERRORS = (sqlite3.IntegrityError, SQLAlchemyIntegrityError)
DATABASE_ERRORS = (sqlite3.Error, SQLAlchemyError)
DATABASE_OPERATIONAL_ERRORS = (sqlite3.OperationalError, SQLAlchemyOperationalError)


def resolve_database_url(database_url: str | URL | None = None) -> URL:
    """Parse a database URL without including its contents in errors."""
    raw_url = database_url if database_url is not None else os.environ.get("DATABASE_URL")
    if not isinstance(raw_url, (str, URL)) or (
        isinstance(raw_url, str) and not raw_url.strip()
    ):
        raise DatabaseConfigurationError("DATABASE_URL is required to create a database engine.")

    try:
        url = raw_url if isinstance(raw_url, URL) else make_url(raw_url.strip())
    except (ArgumentError, TypeError, AttributeError):
        raise DatabaseConfigurationError("DATABASE_URL is not a valid SQLAlchemy URL.") from None

    backend = url.drivername.split("+", 1)[0]
    if backend in ("postgres", "postgresql"):
        if url.drivername in ("postgres", "postgresql"):
            url = url.set(drivername="postgresql+pg8000")
        elif url.drivername != "postgresql+pg8000":
            raise DatabaseConfigurationError(
                "PostgreSQL DATABASE_URL must use the pg8000 driver."
            )

        query = dict(url.query)
        database_provider = os.environ.get("DATABASE_PROVIDER", "").strip().lower()
        if database_provider == "neon":
            query.pop("channel_binding", None)
        sslmode = query.get("sslmode")
        if isinstance(sslmode, tuple):
            raise DatabaseConfigurationError(
                "PostgreSQL sslmode must be specified at most once."
            )
        normalized_sslmode = sslmode.strip().lower() if sslmode is not None else ""
        if not normalized_sslmode:
            normalized_sslmode = os.environ.get(
                "DATABASE_SSL_MODE", "verify-full"
            ).strip().lower()
        if normalized_sslmode not in _POSTGRES_SSL_MODES:
            raise DatabaseConfigurationError(
                "PostgreSQL sslmode must be verify-full or require."
            )
        if normalized_sslmode == "require" and database_provider == "neon":
            normalized_sslmode = "verify-full"
        elif normalized_sslmode == "require" and database_provider != "render":
            raise DatabaseConfigurationError(
                "PostgreSQL sslmode=require is only enabled for the Render or Neon provider."
            )
        query["sslmode"] = normalized_sslmode
        url = url.set(query=query)
    elif backend != "sqlite":
        raise DatabaseConfigurationError(
            "DATABASE_URL must use PostgreSQL with pg8000 or SQLite."
        )

    return url


def create_database_engine(database_url: str | URL | None = None) -> Engine:
    """Create an engine on demand; this function does not open a connection."""
    url = resolve_database_url(database_url)
    backend = url.drivername.split("+", 1)[0]

    if backend in ("postgres", "postgresql"):
        query = dict(url.query)
        ca_path = query.pop("sslrootcert", None)
        if isinstance(ca_path, tuple):
            raise DatabaseConfigurationError(
                "PostgreSQL CA certificate must be specified at most once."
            )

        sslmode = query.pop("sslmode", None)
        if sslmode not in _POSTGRES_SSL_MODES:
            raise DatabaseConfigurationError(
                "PostgreSQL sslmode must be verify-full or require."
            )

        timeout_values = [
            query.pop(name, None) for name in ("connect_timeout", "timeout")
        ]
        if any(isinstance(value, tuple) for value in timeout_values):
            raise DatabaseConfigurationError(
                "PostgreSQL connection timeout must be specified at most once."
            )
        configured_timeouts = [value for value in timeout_values if value is not None]
        if len(configured_timeouts) > 1:
            raise DatabaseConfigurationError(
                "PostgreSQL connection timeout must be specified at most once."
            )
        try:
            timeout = float(configured_timeouts[0]) if configured_timeouts else 10.0
        except (TypeError, ValueError):
            raise DatabaseConfigurationError(
                "PostgreSQL connection timeout must be a positive number."
            ) from None
        if not math.isfinite(timeout) or timeout <= 0:
            raise DatabaseConfigurationError(
                "PostgreSQL connection timeout must be a positive number."
            )

        try:
            if sslmode == "verify-full":
                ssl_context = ssl.create_default_context(
                    cafile=str(ca_path) if ca_path else None
                )
                ssl_context.check_hostname = True
                ssl_context.verify_mode = ssl.CERT_REQUIRED
            else:
                ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ssl_context.check_hostname = False
                ssl_context.verify_mode = ssl.CERT_NONE
        except (OSError, ssl.SSLError, ValueError):
            raise DatabaseConfigurationError(
                "PostgreSQL CA certificate is invalid or unreadable."
            ) from None

        engine = create_engine(
            url.set(query=query),
            pool_pre_ping=True,
            pool_size=5,
            max_overflow=5,
            pool_timeout=30,
            pool_recycle=300,
            connect_args={"ssl_context": ssl_context, "timeout": timeout},
        )
    elif url.database in (None, "", ":memory:"):
        engine = create_engine(
            url,
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
    else:
        engine = create_engine(url, pool_pre_ping=True)

    if backend == "sqlite":

        @event.listens_for(engine, "connect")
        def _enable_sqlite_foreign_keys(
            dbapi_connection: sqlite3.Connection, _record: object
        ) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
            finally:
                cursor.close()

    return engine


def verify_database_connection(
    engine: Engine, *, require_postgres: bool = False
) -> None:
    """Open and verify a database connection without changing stored data."""
    try:
        with engine.connect() as connection:
            if require_postgres and connection.dialect.name != "postgresql":
                raise DatabaseConfigurationError(
                    "REQUIRE_POSTGRES is enabled, but the database is not PostgreSQL."
                )
            connection.exec_driver_sql("SELECT 1")
    except DatabaseConfigurationError:
        raise
    except (SQLAlchemyError, sqlite3.Error) as exc:
        raise DatabaseConnectionError(
            "The configured database could not be reached "
            f"({type(exc).__name__}). Check DATABASE_URL and database availability."
        ) from None


def create_session_factory(engine: Engine) -> sessionmaker[Session]:
    """Bind a session factory to an explicitly managed engine."""
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Generator[Session, None, None]:
    """Commit on success; roll back and close the session on failure."""
    with factory.begin() as db_session:
        yield db_session
