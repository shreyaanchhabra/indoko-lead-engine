"""How often should sourcing run? (AB5)

`repeat-test run` does the same searches each time, whatever sourcing has done in between, and records
who came back. Run it on at least 3 different days; `repeat-test report` then says how many people were
new, how many were repeats, what each run cost, and which schedule those numbers support.

It only looks: nobody is added as a lead, no emails are looked up. People are stored as hashes.
"""
from __future__ import annotations

import datetime as dt
import json

from . import db
from .sources import cold, mobility, researchers

SOURCE = "repeat_test"
MIN_DAYS = 3
# Repeats cost the same as new people. If half of a run is new, each new person costs twice the normal
# price; if a quarter is new, four times.
WEEKLY_SHARE, TWO_WEEK_SHARE = 0.50, 0.25


def _exa_group(ctx, run, group: str, searches: int) -> tuple[list[str], set[str], set[str]]:
    queries = (cold.founder_queries(ctx) if group == "founder" else cold._queries(ctx, "engineer"))[:searches]
    category = ctx.settings.get("sourcing.people_category", "people")
    num = int(ctx.settings.get(f"sourcing.{group}_results_per_search", 25))
    match = cold.founder_match if group == "founder" else cold.engineer_match
    returned, fit = set(), set()
    for q in queries:
        results = cold._search(ctx, run, q, num_results=num, category=category, include_text=True)
        mobility.prefetch_schools(ctx, [e.get("properties") or {} for r in results for e in (r.get("entities") or [])
                                        if e.get("type") == "person"])
        for r in results:
            who = db.stable_id("person", db.norm_identifier("linkedin", r.get("url") or ""))
            returned.add(who)
            if match(ctx, r):
                fit.add(who)
    return queries, returned, fit


def _researchers(ctx, nth: int) -> tuple[list[str], set[str], set[str]]:
    """OpenAlex has no ranking to repeat: each weekly run draws a new random sample, so this does too."""
    seed = 10_000 + nth
    field = ctx.settings.get("sourcing.researcher_field")
    authors = researchers.search_authors(ctx, 200, field, seed_offset=seed)
    ident = lambda a: db.stable_id("person", a["id"])  # noqa: E731
    works_for_government = lambda a: ((a.get("last_known_institutions") or [{}])[0].get("type") or "") == "government"  # noqa: E731
    fit = {ident(a) for a in authors if researchers.recent_works_3y(a) >= researchers.MIN_RECENT_WORKS
           and not works_for_government(a)
           and (mobility.mode(ctx) != "require" or mobility.researcher_move(a, mobility.within_years(ctx)))}
    return [f"random sample of 200 (field: {field or 'all'})"], {ident(a) for a in authors}, fit


def history(con, group: str) -> list[dict]:
    rows = con.execute("SELECT payload FROM source_records WHERE source=? AND kind=?", (SOURCE, group)).fetchall()
    return sorted((json.loads(r["payload"]) for r in rows), key=lambda p: p["at"])


def run_group(ctx, run, group: str, searches: int, today: str | None = None) -> str:
    today = today or db.now()[:10]
    past = history(ctx.con, group)
    if any(p["at"][:10] == today for p in past):
        return f"{group}: already done today ({today}); the next run counts from tomorrow (UTC)"
    before = run.cost_usd
    if group == "researcher":
        queries, returned, fit = _researchers(ctx, len(past))
    else:
        queries, returned, fit = _exa_group(ctx, run, group, searches)
    if past and group != "researcher" and past[0]["queries"] != queries:
        raise RuntimeError(f"{group}: these aren't the searches used on {past[0]['at'][:10]} (the config or --searches "
                           "changed), so the runs can't be compared. Put them back")
    rec = {"at": today + db.now()[10:], "queries": queries, "returned": sorted(returned), "fit": sorted(fit),
           "cost_usd": round(run.cost_usd - before, 4)}
    db.upsert_source_record(ctx.con, SOURCE, f"{group}:{today}", group, rec)
    ctx.con.commit()
    run.ok += 1
    return f"{group}: {len(returned)} people returned, {len(fit)} fit our filters, cost ${rec['cost_usd']:.3f} (day {len(past) + 1} of {MIN_DAYS})"


def analyse(runs: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out = []
    for p in runs:
        fit = set(p["fit"])
        new = fit - seen
        out.append({"date": p["at"][:10], "returned": len(p["returned"]), "fit": len(fit), "new": len(new),
                    "repeat": len(fit) - len(new), "cost_usd": p["cost_usd"],
                    "cost_per_new": round(p["cost_usd"] / len(new), 4) if new else None})
        seen |= fit
    return out


def recommend(group: str, rows: list[dict]) -> str:
    if len(rows) < MIN_DAYS:
        return f"not enough data yet: {len(rows)} of {MIN_DAYS} days done"
    again = rows[1:]
    fit, new = sum(r["fit"] for r in again), sum(r["new"] for r in again)
    if not fit:
        return "the repeat runs found nobody who fits; check the searches before choosing a schedule"
    share = new / fit
    gap = (dt.date.fromisoformat(rows[-1]["date"]) - dt.date.fromisoformat(rows[0]["date"])).days / (len(rows) - 1)
    advice = ("weekly" if share >= WEEKLY_SHARE else "every two weeks" if share >= TWO_WEEK_SHARE else
              "monthly, or weekly with different searches each time")
    return (f"{advice}: {new} of {fit} fitting people ({share:.0%}) were new when the same searches were repeated "
            f"about every {gap:.0f} day(s)")
