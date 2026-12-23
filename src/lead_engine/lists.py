"""Lead lists: a saved search plus filters, a weekly quota and a status (PRD 5.2).

Lists are described in a TOML file and saved with `lead-engine lists apply <file>`; sourcing then reads
them from the database. A list only overrides what it states: everything else comes from [sourcing] in
config.toml. Its settings are laid over a copy of the context, so the source modules work the same for
a group (`source --group founder`) and for a list (`source --list "..."`).

A person is on at most one list (persons.list_id), and sourcing never moves someone from one to another.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import tomllib
from pathlib import Path

from . import db

STATUSES = ("active", "paused", "retired")

# filter name -> ([sourcing] setting it overrides, type), per group
_MOVE = {"moved_to_us": ("moved_to_us", str)}
_PROFILE_MOVE = {**_MOVE, "moved_within_years": ("engineer_moved_within_years", int)}
FILTERS = {
    "engineer": {**_PROFILE_MOVE, "companies": ("engineer_companies", list),
                 "results_per_search": ("engineer_results_per_search", int)},
    "founder": {**_PROFILE_MOVE, "require_funding": ("founder_require_funding", bool),
                "funding_within_days": ("founder_funding_days", int),
                "results_per_search": ("founder_results_per_search", int)},
    "researcher": {**_MOVE, "moved_within_years": ("moved_within_years", int),
                   "min_h_index": ("researcher_min_h", int), "max_h_index": ("researcher_max_h", int),
                   "min_works": ("researcher_min_works", int), "min_citations": ("researcher_min_cites", int),
                   "max_citations": ("researcher_max_cites", int)},
}
# the first source is the one that runs search phrases (`queries`); patents and Form D take none
SOURCES = {"engineer": ("exa", "patents"), "founder": ("exa_people", "exa", "sec_form_d"), "researcher": ("openalex",)}
_QUERY_KEYS = {"engineer": ("engineer",), "founder": ("founder_people", "founder")}


class ListError(ValueError):
    pass


def validate(segment: str, config: dict) -> dict:
    """Catch typos when the list is saved, not weeks later in an unattended run."""
    from .sources.cold import COMPANIES
    from .sources.researchers import FIELDS

    if segment not in FILTERS:
        raise ListError(f"group must be one of {', '.join(FILTERS)}, not {segment!r}")
    unknown = set(config) - {"source", "queries", "field", "filters"}
    if unknown:
        raise ListError(f"unknown settings: {', '.join(sorted(unknown))}")
    if config.get("source") and config["source"] not in SOURCES[segment]:
        raise ListError(f"source for {segment} must be one of {', '.join(SOURCES[segment])}")
    queries = config.get("queries")
    if queries is not None:
        if segment == "researcher":
            raise ListError("researcher lists search by `field` and filters, not `queries`")
        if not isinstance(queries, list) or not queries or not all(isinstance(q, str) and q.strip() for q in queries):
            raise ListError("queries must be a list of search phrases")
        if config.get("source") in ("patents", "sec_form_d"):
            raise ListError(f"{config['source']} doesn't use search phrases; remove `queries` or `source`")
    field = config.get("field")
    if field is not None and (segment != "researcher" or (field not in FIELDS and not str(field).isdigit())):
        raise ListError(f"field is for researchers and must be one of {', '.join(FIELDS)}")
    for name, value in (config.get("filters") or {}).items():
        if name not in FILTERS[segment]:
            raise ListError(f"unknown {segment} filter {name!r}; available: {', '.join(FILTERS[segment])}")
        kind = FILTERS[segment][name][1]
        if not isinstance(value, kind) or (kind is int and (isinstance(value, bool) or value < 0)):
            raise ListError(f"filter {name} must be {'a whole number' if kind is int else kind.__name__}")
        if name == "moved_to_us" and value not in ("require", "prefer", "off"):
            raise ListError("moved_to_us must be require, prefer or off")
        if name == "companies" and (not value or [c for c in value if c not in COMPANIES]):
            raise ListError(f"unknown companies: {[c for c in value if c not in COMPANIES] or 'none given'}; "
                            "names must match COMPANIES in sources/cold.py")
    return config


# ---------------- reading and saving ----------------
def get(con, name: str):
    return con.execute("SELECT * FROM lead_lists WHERE lower(name)=?", (name.strip().lower(),)).fetchone()


def require(con, name: str):
    row = get(con, name)
    if row is None:
        have = [r["name"] for r in all_lists(con)]
        raise ListError(f"no lead list named {name!r}. " + (f"Lists: {', '.join(have)}" if have else
                        "There are none yet: lead-engine lists apply lists.example.toml"))
    return row


def all_lists(con) -> list:
    return con.execute("SELECT * FROM lead_lists ORDER BY name").fetchall()


def save(con, name: str, segment: str, config: dict, weekly_quota: int, status: str | None = None, **links) -> str:
    """Create the list, or update the one with this name. Returns 'created' or 'updated'.
    Without `status` a new list is active and an existing one keeps its status (a paused list stays paused)."""
    name = (name or "").strip()
    if not name:
        raise ListError("a list needs a name")
    if not isinstance(weekly_quota, int) or isinstance(weekly_quota, bool) or weekly_quota < 0:
        raise ListError(f"{name}: weekly_quota must be a whole number")
    if status is not None and status not in STATUSES:
        raise ListError(f"{name}: status must be one of {', '.join(STATUSES)}")
    try:
        validate(segment, config)
    except ListError as exc:
        raise ListError(f"{name}: {exc}") from None
    links = {k: links.get(k) for k in ("playbook_id", "instantly_campaign_id", "calcom_event_type_id") if links.get(k)}
    old = get(con, name)
    if old is None:
        cols = {"list_id": db.new_id("ll"), "name": name, "segment": segment, "query_config": json.dumps(config),
                "status": status or "active", "weekly_quota": weekly_quota, **links,
                "created_at": db.now(), "updated_at": db.now()}
        con.execute(f"INSERT INTO lead_lists({','.join(cols)}) VALUES({','.join('?' * len(cols))})", tuple(cols.values()))
        return "created"
    if old["segment"] != segment:
        raise ListError(f"{name}: this list is for {old['segment']}s; make a new list instead of changing its group")
    cols = {"query_config": json.dumps(config), "weekly_quota": weekly_quota, "status": status or old["status"],
            **links, "updated_at": db.now()}
    con.execute(f"UPDATE lead_lists SET {', '.join(f'{c}=?' for c in cols)} WHERE list_id=?",
                (*cols.values(), old["list_id"]))
    return "updated"


def apply_file(con, path: Path) -> list[tuple[str, str]]:
    """Save every [[list]] in a TOML file. If one is wrong, none is saved."""
    data = tomllib.loads(Path(path).read_text(encoding="utf-8-sig"))
    entries = data.get("list") or []
    if not entries:
        raise ListError(f"{path} has no [[list]] entries")
    out = []
    try:
        for e in entries:
            e = dict(e)
            name, segment, quota = e.pop("name", ""), e.pop("group", ""), e.pop("weekly_quota", None)
            links = {k: e.pop(k, None) for k in ("playbook_id", "instantly_campaign_id", "calcom_event_type_id")}
            status = e.pop("status", None)
            out.append((name, save(con, name, segment, e, quota, status, **links)))
    except ListError:
        con.rollback()
        raise
    con.commit()
    return out


def set_status(con, name: str, status: str) -> None:
    row = require(con, name)
    con.execute("UPDATE lead_lists SET status=?, updated_at=? WHERE list_id=?", (status, db.now(), row["list_id"]))
    con.commit()


def assign_unlisted(con, name: str) -> int:
    """Put people of the list's group who are on no list (leads from before lists existed) on this one."""
    row = require(con, name)
    n = con.execute("UPDATE persons SET list_id=?, updated_at=? WHERE segment=? AND group_source='cold' AND list_id IS NULL",
                    (row["list_id"], db.now(), row["segment"])).rowcount
    con.commit()
    return n


# ---------------- quota ----------------
def week_start(today: dt.date | None = None) -> str:
    """Monday 00:00 UTC, in the format of created_at."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    return (today - dt.timedelta(days=today.weekday())).isoformat() + "T00:00:00Z"


def found_this_week(con, list_id: str, today: dt.date | None = None) -> int:
    """New leads only: older people put on the list later (`lists assign`) don't use up its quota."""
    return con.execute("SELECT COUNT(*) AS n FROM persons WHERE list_id=? AND created_at >= ?",
                       (list_id, week_start(today))).fetchone()["n"]


def room(con, row, today: dt.date | None = None) -> int:
    return max(0, row["weekly_quota"] - found_this_week(con, row["list_id"], today))


# ---------------- sourcing ----------------
def scoped(ctx, row):
    """A copy of the context whose [sourcing] settings are this list's. Shares the database and clients."""
    config = validate(row["segment"], json.loads(row["query_config"]))
    seg = row["segment"]
    sourcing = copy.deepcopy(ctx.settings.section("sourcing"))
    source = config.get("source") or (SOURCES[seg][0] if config.get("queries") else None)
    if source:
        sourcing[f"{seg}_source"] = source
    if config.get("queries"):
        sourcing["queries"] = {**sourcing.get("queries", {}), **{k: config["queries"] for k in _QUERY_KEYS[seg]}}
    if config.get("field"):
        sourcing["researcher_field"] = str(config["field"])
    for name, value in (config.get("filters") or {}).items():
        sourcing[FILTERS[seg][name][0]] = value
    _ = ctx.con                              # open it first, so the copy shares this connection
    out = copy.copy(ctx)
    out.settings = copy.copy(ctx.settings)
    out.settings.data = {**ctx.settings.data, "sourcing": sourcing}
    out.list_id = row["list_id"]
    return out


def source_list(ctx, run, row, limit: int | None = None) -> str:
    """Source one list up to its weekly quota. Returns a line saying what happened."""
    from .sources import cold

    run.list_id = row["list_id"]
    if row["status"] != "active":
        run.note(f"{row['name']}: skipped, the list is {row['status']}")
        return f"{row['name']}: skipped ({row['status']})"
    left = room(ctx.con, row)
    if not left:
        run.note(f"{row['name']}: skipped, weekly quota of {row['weekly_quota']} reached")
        return f"{row['name']}: skipped (weekly quota of {row['weekly_quota']} reached)"
    want = left if limit is None else min(limit, left)
    if ctx.dry_run:
        return f"[dry-run] {row['name']}: would source up to {want} {row['segment']}s (no API calls made)"
    cold.source(scoped(ctx, row), run, row["segment"], want)
    now = found_this_week(ctx.con, row["list_id"])
    ctx.con.commit()
    return (f"{row['name']}: {now - (row['weekly_quota'] - left)} new, {run.repeats} already known, "
            f"{run.skipped} didn't fit, cost ~${run.cost_usd:.2f}; {now} of {row['weekly_quota']} this week")
