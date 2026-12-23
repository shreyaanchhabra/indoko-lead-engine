"""Database versions. `db.SCHEMA` is version 1; every later change is a numbered step below.

- A new database gets version 1 and then every step.
- An existing database gets only the steps it is missing, when someone runs `lead-engine migrate`.
  Other commands refuse to run on an out-of-date database instead of changing a shared one by surprise.
- All pending steps run in one transaction. If a step fails, or any table ends up with a different
  number of rows, everything is undone.

To change the schema: append a step here (never edit an old one). Only add tables and columns, so
code from before the change keeps working on the shared database.
"""
from __future__ import annotations

import logging

from . import db

log = logging.getLogger("lead_engine.migrations")
_PG_LOCK = 815_204_312      # not the run lock (runtime.LOCK_KEY): that one is held while this runs


class SchemaOutdated(Exception):
    pass


def _fill_linkedin_and_checked_dates(con) -> None:
    """Version 2 fields we already know the answer to, for people found before they existed."""
    for r in con.execute("SELECT person_id, id_value FROM person_identifiers WHERE id_type='linkedin' "
                         "ORDER BY created_at DESC").fetchall():
        con.execute("UPDATE persons SET linkedin_url=? WHERE person_id=?", (db.linkedin_url(r["id_value"]), r["person_id"]))
    checked = {r["request_hash"]: r["created_at"] for r in con.execute(
        "SELECT request_hash, created_at FROM enrichment_ledger ORDER BY created_at").fetchall()}
    for r in con.execute("SELECT person_id, email FROM persons WHERE email IS NOT NULL").fetchall():
        when = checked.get(db.verify_hash(r["email"]))
        if when:
            con.execute("UPDATE persons SET email_checked_at=? WHERE person_id=?", (when, r["person_id"]))


# (version, name, steps). A step is one SQL statement or a function taking the connection.
MIGRATIONS = [
    (2, "lead lists and person fields", (
        """CREATE TABLE lead_lists (
            list_id               TEXT PRIMARY KEY,
            name                  TEXT NOT NULL UNIQUE,
            segment               TEXT NOT NULL,      -- the group: engineer|founder|researcher|creator
            query_config          TEXT NOT NULL,      -- JSON: the search and filters (lists.py)
            status                TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','retired')),
            weekly_quota          INTEGER NOT NULL CHECK (weekly_quota >= 0),
            playbook_id           TEXT,
            instantly_campaign_id TEXT,
            calcom_event_type_id  TEXT,
            created_at            TEXT NOT NULL,
            updated_at            TEXT NOT NULL
        )""",
        "ALTER TABLE persons ADD COLUMN list_id TEXT REFERENCES lead_lists(list_id)",
        "ALTER TABLE persons ADD COLUMN linkedin_url TEXT",
        "ALTER TABLE persons ADD COLUMN timezone TEXT",            # IANA name, e.g. America/Los_Angeles
        "ALTER TABLE persons ADD COLUMN alt_emails TEXT",          # JSON: [{"email", "source", "checked_at"}]
        "ALTER TABLE persons ADD COLUMN attio_person_id TEXT",
        "ALTER TABLE persons ADD COLUMN email_checked_at TEXT",    # when persons.email was last verified
        "CREATE INDEX persons_list ON persons(list_id, created_at)",
        "ALTER TABLE runs ADD COLUMN list_id TEXT",
        "ALTER TABLE runs ADD COLUMN repeats INTEGER DEFAULT 0",   # people a search returned that we already had
        _fill_linkedin_and_checked_dates,
    )),
]
LATEST = MIGRATIONS[-1][0]


def _tables(con) -> set[str]:
    from .storage import PgConnection

    sql = ("SELECT table_name AS name FROM information_schema.tables WHERE table_schema = current_schema()"
           if isinstance(con, PgConnection) else
           "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    return {r["name"] for r in con.execute(sql).fetchall()}


def version(con) -> int:
    """0 = empty database, 1 = the original tables, then the last step applied."""
    tables = _tables(con)
    if "schema_migrations" in tables:
        return con.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_migrations").fetchone()["v"]
    return 1 if "persons" in tables else 0


def pending(con) -> list[tuple[int, str]]:
    have = version(con)
    return [(v, name) for v, name, _ in MIGRATIONS if v > have]


def _counts(con) -> dict[str, int]:
    return {t: con.execute(f"SELECT COUNT(*) AS n FROM {t}").fetchone()["n"]
            for t in sorted(_tables(con) - {"schema_migrations"})}


def _begin(con) -> None:
    """Start the transaction and make sure nobody else is migrating at the same time."""
    from .storage import PgConnection

    con.commit()
    if isinstance(con, PgConnection):
        con.execute("SELECT pg_advisory_xact_lock(?)", (_PG_LOCK,))
    else:
        con.execute("BEGIN IMMEDIATE")


def upgrade(con) -> list[tuple[int, str]]:
    """Create or update the tables. Returns the steps applied; safe to run any number of times."""
    from .storage import statements

    _begin(con)
    try:
        have = version(con)
        before = _counts(con)
        done = []
        if have == 0:
            for stmt in statements(con, db.SCHEMA):
                con.execute(stmt)
        con.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                    "(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
        con.execute("INSERT INTO schema_migrations(version,name,applied_at) VALUES(1,'original tables',?) "
                    "ON CONFLICT(version) DO NOTHING", (db.now(),))
        for v, name, steps in MIGRATIONS:
            if v <= have:
                continue
            for step in steps:
                if callable(step):
                    step(con)
                else:
                    con.execute(step)
            con.execute("INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)", (v, name, db.now()))
            done.append((v, name))
        after = _counts(con)
        changed = {t: (n, after.get(t)) for t, n in before.items() if after.get(t) != n}
        if changed:
            raise RuntimeError(f"row counts changed, so the migration was undone: {changed}")
        con.commit()
    except BaseException:
        con.rollback()
        raise
    if done and have:
        log.info("database updated from version %d to %d; %d rows kept", have, LATEST, sum(before.values()))
    return done


def ensure(con, allow_upgrade: bool = False) -> None:
    """Called whenever a command opens the database."""
    have = version(con)
    if have == 0 or (have < LATEST and allow_upgrade):
        upgrade(con)
    elif have < LATEST:
        raise SchemaOutdated(f"the database is at version {have} and this code needs version {LATEST}. "
                             "Run `lead-engine migrate` (adds tables and columns; nothing is removed)")
    elif have > LATEST:
        log.warning("the database (version %d) is newer than this code (version %d); pull the latest main", have, LATEST)
    con.commit()
