"""Unified database connection adapter for local SQLite and Supabase PostgreSQL."""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

DatabaseBackend = Literal["sqlite", "postgresql"]

_URI_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/@\s]+:)([^@\s]+)(@)")


def redact_database_url(text: str, database_url: str | None = None) -> str:
    """Scrub PostgreSQL/DB connection strings and passwords from logs or error messages."""
    cleaned = str(text)
    if database_url:
        cleaned = cleaned.replace(database_url, "[REDACTED_DATABASE_URL]")
    return _URI_CREDENTIALS_RE.sub(r"\1[REDACTED]\3", cleaned)


@dataclass(frozen=True, slots=True)
class DatabaseHealthStatus:
    """Secret-safe database connectivity and latency status."""

    backend: DatabaseBackend
    ok: bool
    latency_ms: float
    error_summary: str | None = None


class DatabaseConnection:
    """Explicit dual-backend DB wrapper preserving sqlite3 transaction and row semantics.

    - Connection ownership belongs to the caller (always close via ``try ... finally``).
    - ``with conn:`` commits on clean exit and rolls back on exception without closing
      the underlying connection, leaving it reusable across subsequent operations.
    - No automatic SQL placeholder translation is performed; callers pass explicit SQL
      for the active backend when parameter markers differ.
    """

    def __init__(
        self,
        raw_connection: Any,
        *,
        backend: DatabaseBackend,
    ) -> None:
        self._raw = raw_connection
        self.backend: DatabaseBackend = backend
        self._tx_ctx: Any = None
        self._closed = False

    def __repr__(self) -> str:
        state = "closed" if self._closed else "open"
        return f"<DatabaseConnection backend={self.backend!r} state={state}>"

    @property
    def raw_connection(self) -> Any:
        return self._raw

    def __enter__(self) -> DatabaseConnection:
        if self.backend == "sqlite":
            self._raw.__enter__()
        else:
            self._tx_ctx = self._raw.transaction()
            self._tx_ctx.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        if self.backend == "sqlite":
            return bool(self._raw.__exit__(exc_type, exc_val, exc_tb))
        assert self._tx_ctx is not None
        ctx = self._tx_ctx
        self._tx_ctx = None
        return bool(ctx.__exit__(exc_type, exc_val, exc_tb))

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any:
        """Execute a single statement using backend-native parameter markers."""
        return self._raw.execute(sql, params)

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> Any:
        """Execute a parameterized statement across multiple parameter tuples."""
        if self.backend == "sqlite":
            return self._raw.executemany(sql, seq_of_params)
        with self._raw.cursor() as cur:
            cur.executemany(sql, list(seq_of_params))
            return cur

    def executescript(self, sql_script: str) -> None:
        """Execute multi-statement DDL scripts (SQLite executescript / PG execute)."""
        if self.backend == "sqlite":
            self._raw.executescript(sql_script)
        else:
            self._raw.execute(sql_script)

    def insert_returning_id(
        self,
        *,
        sqlite_sql: str,
        postgres_sql: str,
        params: Sequence[Any] = (),
    ) -> int:
        """Execute an INSERT and return the generated integer primary key."""
        if self.backend == "sqlite":
            cursor = self._raw.execute(sqlite_sql, params)
            if cursor.lastrowid is None:
                raise RuntimeError("SQLite INSERT did not produce lastrowid.")
            return int(cursor.lastrowid)
        row = self._raw.execute(postgres_sql, params).fetchone()
        if row is None:
            raise RuntimeError("PostgreSQL INSERT ... RETURNING did not return a row.")
        if isinstance(row, dict):
            return int(next(iter(row.values())))
        return int(row[0])

    def table_columns(self, table_name: str) -> set[str]:
        """Return existing column names for a table on the active backend."""
        if self.backend == "sqlite":
            rows = self._raw.execute(f"PRAGMA table_info({table_name});").fetchall()
            return {str(row["name"]) for row in rows}
        rows = self._raw.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = %s
            """,
            (table_name,),
        ).fetchall()
        return {str(row["column_name"]) for row in rows}

    def commit(self) -> None:
        if not self._closed:
            self._raw.commit()

    def rollback(self) -> None:
        if not self._closed:
            self._raw.rollback()

    def close(self) -> None:
        if not self._closed:
            self._raw.close()
            self._closed = True


def is_postgres_connection(conn: object) -> bool:
    """Return True when conn is a PostgreSQL DatabaseConnection (raw sqlite3 -> False)."""
    return getattr(conn, "backend", "sqlite") == "postgresql"


def sql_for_backend(conn: object, *, sqlite_sql: str, postgres_sql: str) -> str:
    """Select explicit backend-specific SQL without runtime placeholder translation."""
    return postgres_sql if is_postgres_connection(conn) else sqlite_sql


def execute_backend_sql(
    conn: Any,
    *,
    sqlite_sql: str,
    postgres_sql: str,
    params: Sequence[Any] = (),
) -> Any:
    """Execute explicit SQL for the active backend on raw sqlite3 or DatabaseConnection."""
    sql = sql_for_backend(conn, sqlite_sql=sqlite_sql, postgres_sql=postgres_sql)
    return conn.execute(sql, params)


def insert_returning_id_any(
    conn: Any,
    *,
    sqlite_sql: str,
    postgres_sql: str,
    params: Sequence[Any] = (),
) -> int:
    """Insert a row on raw sqlite3 or DatabaseConnection and return generated integer PK."""
    if hasattr(conn, "insert_returning_id"):
        return int(
            conn.insert_returning_id(
                sqlite_sql=sqlite_sql,
                postgres_sql=postgres_sql,
                params=params,
            )
        )
    cursor = conn.execute(sqlite_sql, params)
    if cursor.lastrowid is None:
        raise RuntimeError("SQLite INSERT did not produce lastrowid.")
    return int(cursor.lastrowid)


def open_sqlite_connection(db_path: Path | str) -> DatabaseConnection:
    """Open a SQLite connection with foreign-key enforcement and WAL mode."""
    target = str(db_path)
    if target != ":memory:":
        Path(target).parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(target)
    raw.row_factory = sqlite3.Row
    raw.execute("PRAGMA foreign_keys = ON;")
    if target != ":memory:":
        raw.execute("PRAGMA journal_mode = WAL;")
    return DatabaseConnection(raw, backend="sqlite")


def open_postgres_connection(
    database_url: str,
    *,
    connect_timeout_seconds: int = 10,
) -> DatabaseConnection:
    """Open a PostgreSQL connection (Supabase Session Pooler compatible)."""
    if not database_url or not database_url.strip():
        raise ValueError("database_url cannot be empty")
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:
        raise RuntimeError(
            "psycopg is required for PostgreSQL connections. Install psycopg[binary]."
        ) from exc

    try:
        # autocommit=True ensures standalone reads do not linger idle-in-transaction,
        # while `with conn:` opens explicit top-level BEGIN/COMMIT/ROLLBACK blocks.
        raw = psycopg.connect(
            database_url.strip(),
            autocommit=True,
            row_factory=dict_row,
            connect_timeout=connect_timeout_seconds,
        )
    except Exception as exc:
        safe_msg = redact_database_url(str(exc), database_url)
        raise RuntimeError(f"PostgreSQL connection failed ({type(exc).__name__}): {safe_msg}") from None
    return DatabaseConnection(raw, backend="postgresql")


def check_database_health(
    *,
    db_path: Path | str | None = None,
    database_url: str | None = None,
    connect_timeout_seconds: int = 5,
) -> DatabaseHealthStatus:
    """Run a non-destructive connectivity check (SELECT 1) without exposing secrets."""
    backend: DatabaseBackend = "postgresql" if database_url else "sqlite"
    started = time.perf_counter()
    conn: DatabaseConnection | None = None
    try:
        if database_url:
            conn = open_postgres_connection(
                database_url, connect_timeout_seconds=connect_timeout_seconds
            )
        else:
            if db_path is None:
                raise ValueError("db_path is required for SQLite health check")
            conn = open_sqlite_connection(db_path)
        row = conn.execute("SELECT 1 AS ok").fetchone()
        ok = bool(row is not None and (row["ok"] == 1))
        elapsed = round((time.perf_counter() - started) * 1000.0, 2)
        return DatabaseHealthStatus(backend=backend, ok=ok, latency_ms=elapsed)
    except Exception as exc:
        elapsed = round((time.perf_counter() - started) * 1000.0, 2)
        safe_err = redact_database_url(str(exc), database_url)
        return DatabaseHealthStatus(
            backend=backend,
            ok=False,
            latency_ms=elapsed,
            error_summary=f"{type(exc).__name__}: {safe_err}",
        )
    finally:
        if conn is not None:
            conn.close()
