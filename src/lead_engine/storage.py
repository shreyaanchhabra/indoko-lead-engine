"""Storage backends behind one connection interface (docs/DESIGN.md section 12).

The pipeline talks to a sqlite3-style connection: execute() with `?` placeholders, rows readable
by column name or index, commit(), and `with con:` as a transaction. SQLite provides that
natively. For Postgres (Neon) PgConnection adapts psycopg 3 to the same interface.

The whole test suite runs against a real Postgres when TEST_DATABASE_URL is set (docs/HOSTING.md).
"""
from __future__ import annotations

import logging
import re
import urllib.parse

from . import db

log = logging.getLogger("lead_engine.storage")
_DDL_SKIP = re.compile(r"^\s*PRAGMA\b", re.I)


def translate(sql: str) -> str:
    """`?` placeholders -> `%s`, and literal `%` -> `%%`, ignoring anything inside quotes."""
    out, quote = [], None
    for ch in sql:
        if quote:
            out.append("%%" if ch == "%" else ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        elif ch == "%":
            out.append("%%")
        else:
            out.append(ch)
    return "".join(out)


class Row:
    """Behaves like sqlite3.Row: access by name or index, dict(row) works, and iterating gives the
    VALUES (a plain dict would give column names, so `for a, b in con.execute(...)` went wrong)."""

    __slots__ = ("_cols", "_values")

    def __init__(self, cols, values):
        self._cols, self._values = list(cols), tuple(values)

    def __getitem__(self, key):
        if isinstance(key, (int, slice)):
            return self._values[key]
        try:
            return self._values[self._cols.index(key)]
        except ValueError:
            raise IndexError(f"no column named {key!r}") from None

    def keys(self):
        return list(self._cols)

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)

    def __eq__(self, other):
        return isinstance(other, Row) and (self._cols, self._values) == (other._cols, other._values)

    def __repr__(self):
        return f"Row({dict(zip(self._cols, self._values))})"


def pg_ddl(stmt: str) -> str:
    """SQLite's REAL is 8 bytes and Postgres's is 4, which would round costs and scores."""
    return re.sub(r"\bREAL\b", "DOUBLE PRECISION", stmt)


def _clean(value):
    """Postgres text can't hold NUL characters, which scraped pages sometimes contain."""
    return value.replace("\x00", "") if isinstance(value, str) else value


def direct_url(url: str) -> str:
    """Neon's default connection string goes through a pooler ("-pooler" in the host) that shares
    connections between clients. The single-run lock belongs to one connection, so through the pooler
    two runs could both think they hold it. Use the direct host instead."""
    host = urllib.parse.urlsplit(url).hostname or ""
    if host.endswith(".neon.tech") and "-pooler." in host:
        log.info("using Neon's direct host instead of the pooled one (the run lock needs it)")
        return url.replace("-pooler.", ".", 1)
    return url


class _Cursor:
    def __init__(self, cur):
        self._cur = cur

    @property
    def rowcount(self):
        return self._cur.rowcount

    @property
    def description(self):
        return [(d.name,) for d in (self._cur.description or [])]

    def _cols(self):
        return [d.name for d in (self._cur.description or [])]

    def fetchone(self):
        r = self._cur.fetchone()
        return Row(self._cols(), r) if r is not None else None

    def fetchall(self):
        cols = self._cols()
        return [Row(cols, r) for r in self._cur.fetchall()]

    def __iter__(self):
        return iter(self.fetchall())


class PgConnection:
    def __init__(self, raw):
        self.raw = raw  # psycopg.Connection, autocommit off

    def execute(self, sql: str, params=()):
        cur = self.raw.cursor()
        # always pass a tuple: psycopg only turns `%%` back into `%` when it gets parameters
        cur.execute(translate(sql), tuple(_clean(p) for p in params))
        return _Cursor(cur)

    def executemany(self, sql: str, rows) -> None:
        self.raw.cursor().executemany(translate(sql), [tuple(_clean(p) for p in r) for r in rows])

    def executescript(self, script: str) -> None:
        for stmt in statements(self, script):
            self.execute(stmt)
        self.commit()

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()

    # sqlite3 semantics: `with con:` commits or rolls back, and does NOT close
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.raw.rollback()
        else:
            self.raw.commit()
        return False


def connect(settings):
    backend = settings.get("storage.backend", "sqlite")
    if backend == "sqlite":
        return db.connect(settings.db_path)
    if backend == "postgres":
        try:
            import psycopg
        except ModuleNotFoundError as exc:
            raise RuntimeError("install the postgres extra: uv sync --extra postgres") from exc
        url = settings.secret("DATABASE_URL") or settings.get("storage.database_url", "")
        if not url:
            raise RuntimeError("DATABASE_URL is not set")
        raw = psycopg.connect(direct_url(url), connect_timeout=30, keepalives_idle=60)
        # sourcing can wait minutes on outside APIs between statements; hosts often end such sessions
        raw.execute("SET idle_in_transaction_session_timeout = 0")
        raw.commit()
        return PgConnection(raw)
    raise RuntimeError(f"unknown storage backend: {backend}")


def statements(con, script: str) -> list[str]:
    """A script split into single statements, in the connection's dialect."""
    stmts = [s for s in script.split(";") if s.strip()]
    if isinstance(con, PgConnection):
        return [pg_ddl(s) for s in stmts if not _DDL_SKIP.match(s)]
    return stmts


def init(con, allow_upgrade: bool = True) -> None:
    from . import migrations

    migrations.ensure(con, allow_upgrade)


def describe(con, settings) -> str:
    """Where the data lives, without credentials."""
    if isinstance(con, PgConnection):
        info = con.raw.info
        return f"postgres {info.host}/{info.dbname}"
    return str(settings.db_path)


def ping(con, settings) -> dict:
    n = con.execute("SELECT COUNT(*) AS n FROM persons").fetchone()["n"]
    return {"ok": True, "where": describe(con, settings), "people": n}
