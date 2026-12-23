"""`lead-engine import-sqlite <file>`: copy an existing SQLite database into the current one
(normally Neon) and prove that nothing was left behind.

- The source file is opened read-only and never changed.
- Everything happens in one transaction: if any row is missing at the end, nothing is kept.
- Safe to repeat: rows that are already there are left alone.
- If the target already has some of the same people (say, from a test run), their records are joined
  through their identifiers (LinkedIn, ORCID, ...) instead of creating duplicates.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import db

# parents before children, so foreign keys always hold: table -> primary key
TABLES = {
    "source_records": ("record_id",),
    "lead_lists": ("list_id",),
    "persons": ("person_id",),
    "person_identifiers": ("id_type", "id_value"),
    "identity_edges": ("edge_id",),
    "merge_queue": ("queue_id",),
    "signals": ("signal_id",),
    "scores": ("score_id",),
    "enrichment_ledger": ("ledger_id",),
    "suppression": ("supp_id",),
    "crawl_cursors": ("source", "ckey"),
    "drafts": ("draft_id",),
    "sends": ("send_id",),
    "events": ("event_id",),
    "runs": ("run_id",),
}


class ImportFailed(Exception):
    pass


def open_source(path: Path) -> sqlite3.Connection:
    path = Path(path)
    if not path.is_file():
        raise ImportFailed(f"no such file: {path}")
    src = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    return src


def _tables(src) -> set[str]:
    return {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _person_map(src, con) -> dict[str, str]:
    """source person_id -> target person_id, for people the target already has under another id."""
    target = {(r["id_type"], r["id_value"]): r["person_id"]
              for r in con.execute("SELECT id_type, id_value, person_id FROM person_identifiers").fetchall()}
    ids = {r["person_id"] for r in con.execute("SELECT person_id FROM persons").fetchall()}
    found: dict[str, set[str]] = {}
    for r in src.execute("SELECT person_id, id_type, id_value FROM person_identifiers"):
        pid = target.get((r["id_type"], r["id_value"]))
        if pid and r["person_id"] not in ids:
            found.setdefault(r["person_id"], set()).add(pid)
    unclear = [p for p, targets in found.items() if len(targets) > 1]
    if unclear:
        raise ImportFailed(f"{len(unclear)} people match more than one person already in the target; "
                           f"import into an empty database, or resolve these first: {unclear[:5]}")
    return {p: targets.pop() for p, targets in found.items()}


def _remap(table: str, row: dict, people: dict[str, str]) -> dict:
    """Point a row at the target's person id. Ids derived from the person id are derived again."""
    if table == "merge_queue":
        ids = json.loads(row["candidate_person_ids"] or "[]")
        if any(p in people for p in ids):
            row["candidate_person_ids"] = json.dumps([people.get(p, p) for p in ids])
        return row
    old = row.get("person_id")
    if table == "persons" or old not in people:
        return row
    new = row["person_id"] = people[old]
    if table == "signals":
        row["signal_id"] = db.stable_id(new, row["signal_type"], row["provenance"])
    elif table == "scores":
        row["score_id"] = db.stable_id(new, row["score_version"])
    elif table == "enrichment_ledger":
        from .emails.finders import request_hash

        if row["request_hash"] == request_hash(row["provider"], old):
            row["request_hash"] = request_hash(row["provider"], new)
            row["ledger_id"] = db.stable_id(row["provider"], row["request_hash"])
    return row


def _fill_blanks(con, person_id: str, row: dict) -> None:
    """The target already has this person: only fill in what it doesn't know (such as a verified email)."""
    have = db.get_person(con, person_id)
    db.touch_person(con, person_id, **{k: v for k, v in row.items() if k in db.PERSON_COLS
                                       and v not in (None, "") and have[k] in (None, "")})


def _advance_cursors(con, rows: list[dict]) -> None:
    """Search positions: keep whichever database got further, so paid searches aren't repeated."""
    for r in rows:
        if r["source"] not in ("exa_people", "openalex") or not str(r["cursor"] or "").isdigit():
            continue
        have = db.get_cursor(con, r["source"], r["ckey"])
        if not str(have or "").isdigit() or int(have) < int(r["cursor"]):
            db.set_cursor(con, r["source"], r["ckey"], r["cursor"])


def import_sqlite(con, path: Path, dry_run: bool = False) -> dict:
    """Returns {"tables": {table: counts}, "people_already_there": n, "missing": total}."""
    src = open_source(path)
    try:
        tables = _tables(src)
        if "persons" not in tables:
            raise ImportFailed(f"{path} is not a lead-engine database (no persons table)")
        unknown = sorted(t for t in tables - set(TABLES) - {"schema_migrations"}
                         if src.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0])
        if unknown:
            raise ImportFailed(f"the file has tables this version doesn't know: {', '.join(unknown)}")
        people = _person_map(src, con)
        report = {}
        for table, key in TABLES.items():
            if table not in tables:
                continue
            report[table] = _copy(src, con, table, key, people)
        missing = sum(t["missing"] for t in report.values())
        if missing:
            raise ImportFailed(f"{missing} rows did not arrive, so nothing was imported: "
                               + json.dumps({t: r for t, r in report.items() if r["missing"]}))
        if dry_run:
            con.rollback()
        else:
            con.commit()
        return {"tables": report, "people_already_there": len(people), "missing": 0}
    except Exception:
        con.rollback()
        raise
    finally:
        src.close()


def _keys(con, table: str, key: tuple) -> set[tuple]:
    return {tuple(r) for r in con.execute(f"SELECT {', '.join(key)} FROM {table}").fetchall()}


def _copy(src, con, table: str, key: tuple, people: dict[str, str]) -> dict:
    have = con.execute(f"SELECT * FROM {table} LIMIT 0")
    cols = [d[0] for d in have.description]
    src_cols = [r[1] for r in src.execute(f"PRAGMA table_info({table})")]
    extra = [c for c in src_cols if c not in cols]
    if extra:
        raise ImportFailed(f"the target's {table} table lacks {', '.join(extra)}; run `lead-engine migrate` first")
    rows = [_remap(table, dict(r), people) for r in src.execute(f"SELECT * FROM {table}")]
    before = _keys(con, table, key)
    new = []
    for r in rows:
        if table == "persons" and r["person_id"] in people:
            _fill_blanks(con, people[r["person_id"]], r)
        elif tuple(r[k] for k in key) not in before:
            new.append(r)
    if new:
        con.executemany(f"INSERT INTO {table}({', '.join(src_cols)}) VALUES({', '.join('?' * len(src_cols))}) "
                        "ON CONFLICT DO NOTHING", [[r[c] for c in src_cols] for r in new])
    if table == "crawl_cursors":
        _advance_cursors(con, rows)

    def key_of(r):
        if table == "persons":
            return (people.get(r["person_id"], r["person_id"]),)
        return tuple(r[k] for k in key)

    # read back: every source row must be findable, and every row we inserted must be identical
    sql = f"SELECT {', '.join(src_cols)} FROM {table}"
    stored = {tuple(r[k] for k in key): tuple(r) for r in con.execute(sql).fetchall()}
    missing = [r for r in rows if key_of(r) not in stored]
    if table != "crawl_cursors":
        missing += [r for r in new if key_of(r) in stored
                    and stored[key_of(r)] != tuple(_as_stored(r[c]) for c in src_cols)]
    return {"in_file": len(rows), "added": len(new), "already_there": len(rows) - len(new),
            "in_target_now": len(stored), "missing": len(missing)}


def _as_stored(v):
    return v.replace("\x00", "") if isinstance(v, str) else v
