import os
import re
import sqlite3
from pathlib import Path
from typing import Any

import pandas as pd

try:
    import streamlit as st
except Exception:
    st = None  # type: ignore

DEFAULT_SQLITE_PATH = str(Path(__file__).resolve().parent / "study_plan.db")


def get_secret(key: str, default: str = "") -> str:
    """Read a config value from Streamlit secrets first, then environment variables."""
    if st is not None:
        try:
            val = st.secrets.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
        except Exception:
            pass
    env_val = os.environ.get(key, "")
    return env_val.strip() if env_val else default


def get_database_url() -> str:
    for key in ("DATABASE_URL", "SUPABASE_DB_URL", "POSTGRES_URL", "DB_URL"):
        val = get_secret(key, "")
        if val:
            return val
    return ""


def is_postgres() -> bool:
    url = get_database_url().lower()
    return url.startswith("postgres://") or url.startswith("postgresql://")


def get_db_mode_label() -> str:
    return "☁️ Supabase (PostgreSQL)" if is_postgres() else "💻 ローカル (SQLite)"


class _DualRow(dict):
    """Row object supporting both dict-style row['col'] and tuple-style row[0] access."""

    def __init__(self, columns: list[str], values: tuple[Any, ...]):
        super().__init__(zip(columns, values))
        self._values = values

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


def _translate_sql_to_pg(sql: str, *, for_executemany: bool = False) -> tuple[str, bool]:
    """Translate SQLite-flavored SQL in app.py to PostgreSQL-compatible SQL.
    Returns (translated_sql, wants_returning_id).
    """
    s = sql.strip()

    # PRAGMA table_info(table_name)
    m_pragma = re.match(r"^PRAGMA\s+table_info\((\w+)\)\s*;?$", s, re.IGNORECASE)
    if m_pragma:
        tbl = m_pragma.group(1).lower()
        return (
            f"SELECT ordinal_position, column_name, data_type, is_nullable, column_default, 0 "
            f"FROM information_schema.columns "
            f"WHERE table_schema = 'public' AND table_name = '{tbl}' "
            f"ORDER BY ordinal_position",
            False,
        )

    # DDL adjustments
    s = re.sub(r"INTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT", "SERIAL PRIMARY KEY", s, flags=re.IGNORECASE)

    # REPLACE INTO settings (key, value) VALUES (?, ?)
    m_rep = re.match(
        r"^REPLACE\s+INTO\s+settings\s*\(\s*key\s*,\s*value\s*\)\s*VALUES\s*\((.+)\)\s*;?$",
        s,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if m_rep:
        vals = m_rep.group(1).replace("?", "%s")
        return (
            f"INSERT INTO settings (key, value) VALUES ({vals}) "
            f"ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            False,
        )

    # INSERT OR IGNORE INTO subjects (...) VALUES (...)
    m_ign = re.match(
        r"^INSERT\s+OR\s+IGNORE\s+INTO\s+subjects\s*\(([^)]+)\)\s*VALUES\s*\((.+)\)\s*;?$",
        s,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if m_ign:
        cols = m_ign.group(1)
        vals = m_ign.group(2).replace("?", "%s")
        return f"INSERT INTO subjects ({cols}) VALUES ({vals}) ON CONFLICT (name) DO NOTHING", False

    # Convert ? placeholders to %s
    s = s.replace("?", "%s")

    # Auto-add RETURNING id for single-row INSERTs on serial-ID tables
    wants_returning = False
    if not for_executemany:
        m_ins = re.match(
            r"^INSERT\s+INTO\s+(tasks|history|subjects|ronsho_inbox)\s*\(([^)]+)\)\s*VALUES",
            s,
            flags=re.IGNORECASE,
        )
        if m_ins and "RETURNING" not in s.upper():
            col_names = [c.strip().lower() for c in m_ins.group(2).split(",")]
            if "id" not in col_names:
                s = s.rstrip(";") + " RETURNING id"
                wants_returning = True

    return s, wants_returning


class _PgCursorWrapper:
    def __init__(self, raw_cursor: Any, use_dict_rows: bool = False):
        self._cur = raw_cursor
        self._use_dict_rows = use_dict_rows
        self.lastrowid: int | None = None

    @property
    def description(self) -> Any:
        return self._cur.description

    def execute(self, sql: str, params: Any = None) -> "_PgCursorWrapper":
        pg_sql, wants_returning = _translate_sql_to_pg(sql, for_executemany=False)
        if params is None:
            self._cur.execute(pg_sql)
        else:
            self._cur.execute(pg_sql, params)
        if wants_returning:
            row = self._cur.fetchone()
            self.lastrowid = int(row[0]) if row else None
        return self

    def executemany(self, sql: str, seq_of_params: Any) -> "_PgCursorWrapper":
        pg_sql, _ = _translate_sql_to_pg(sql, for_executemany=True)
        self._cur.executemany(pg_sql, seq_of_params)
        return self

    def _wrap_row(self, row: Any) -> Any:
        if row is None or not self._use_dict_rows:
            return row
        cols = [d[0] for d in (self._cur.description or [])]
        return _DualRow(cols, tuple(row))

    def fetchone(self) -> Any:
        return self._wrap_row(self._cur.fetchone())

    def fetchall(self) -> list[Any]:
        rows = self._cur.fetchall()
        if not self._use_dict_rows:
            return rows
        cols = [d[0] for d in (self._cur.description or [])]
        return [_DualRow(cols, tuple(r)) for r in rows]


class _PgConnectionWrapper:
    def __init__(self, raw_conn: Any):
        self._conn = raw_conn
        self.row_factory: Any = None

    def cursor(self) -> _PgCursorWrapper:
        return _PgCursorWrapper(self._conn.cursor(), use_dict_rows=self.row_factory is not None)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()

    def close(self) -> None:
        self._conn.close()


def _open_pg_connection(dsn: str) -> _PgConnectionWrapper:
    # Ensure sslmode=require for Supabase/cloud PostgreSQL if not already specified
    conn_dsn = dsn.strip().rstrip("?&")
    if "sslmode=" not in conn_dsn.lower() and "localhost" not in conn_dsn.lower() and "127.0.0.1" not in conn_dsn:
        sep = "&" if "?" in conn_dsn else "?"
        conn_dsn = f"{conn_dsn}{sep}sslmode=require"

    # Prefer psycopg v3 (supports Python 3.14+), fallback to psycopg2
    try:
        import psycopg  # type: ignore

        raw = psycopg.connect(conn_dsn, connect_timeout=15, prepare_threshold=None)
        return _PgConnectionWrapper(raw)
    except ImportError:
        pass

    try:
        import psycopg2  # type: ignore

        raw = psycopg2.connect(conn_dsn, connect_timeout=15)
        return _PgConnectionWrapper(raw)
    except ImportError as e:
        raise RuntimeError(
            "Supabase (PostgreSQL) へ接続するには `psycopg[binary]` が必要です。\n"
            "ローカルPCで実行する場合は `python -m pip install \"psycopg[binary]\"` を実行してください。"
        ) from e


def get_connection(sqlite_path: str | None = None) -> Any:
    """Open either Supabase PostgreSQL (if DATABASE_URL is configured) or local SQLite."""
    dsn = get_database_url()
    if dsn and (dsn.lower().startswith("postgres://") or dsn.lower().startswith("postgresql://")):
        return _open_pg_connection(dsn)
    return sqlite3.connect(sqlite_path or DEFAULT_SQLITE_PATH)


def read_df(sql: str, params: Any = None, sqlite_path: str | None = None) -> pd.DataFrame:
    """Execute a SELECT query on SQLite or PostgreSQL and return a DataFrame cleanly."""
    conn = get_connection(sqlite_path=sqlite_path)
    try:
        c = conn.cursor()
        if params is None:
            c.execute(sql)
        else:
            c.execute(sql, params)
        rows = c.fetchall()
        cols = [d[0] for d in (c.description or [])]
        return pd.DataFrame(rows, columns=cols)
    finally:
        conn.close()


def sync_sequences(conn: Any, tables: tuple[str, ...] = ("tasks", "history", "subjects", "ronsho_inbox")) -> None:
    """Resync auto-increment sequences after restoring explicit IDs on either SQLite or PostgreSQL."""
    c = conn.cursor()
    if is_postgres():
        for tbl in tables:
            c.execute(f"SELECT COALESCE(MAX(id), 0) FROM {tbl}")
            max_id = int(c.fetchone()[0] or 0)
            if max_id > 0:
                c.execute(f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), {max_id}, true)")
    else:
        for tbl in tables:
            c.execute(f"SELECT MAX(id) FROM {tbl}")
            max_id = c.fetchone()[0]
            if max_id is not None:
                c.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = ?", (int(max_id), tbl))
