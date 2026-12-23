"""AB4: sourcing by lead list."""
import json

import pytest
from test_sourcing import FakeExa, _entity

from lead_engine import db, lists
from lead_engine.cli import main
from lead_engine.sources import cold

ENG = {"companies": ["Microsoft"], "moved_to_us": "off"}


def _engineer(name, company="Microsoft"):
    slug = name.lower().replace(" ", "-")
    return {"title": name, "url": f"https://linkedin.com/in/{slug}", "text": "", "entities": [
        _entity(name, company, [("Staff Software Engineer", company, "Seattle, Washington, United States",
                                 "2019-05-01", None)], [])]}


@pytest.fixture
def lctx(ctx):
    ctx.exa = FakeExa()
    ctx.exa.on(r"compilers", [_engineer(f"Ada Compiler{c}") for c in "abcdefgh"])
    ctx.exa.on(r"databases", [_engineer(f"Bob Database{c}") for c in "abc"] + [_engineer("Eve Elsewhere", "Apple")])
    return ctx


def _add(ctx, name="Compilers", quota=5, query="staff engineer, compilers", status=None, filters=None):
    lists.save(ctx.con, name, "engineer", {"queries": [query], "filters": {**ENG, **(filters or {})}}, quota, status)
    ctx.con.commit()
    return lists.get(ctx.con, name)


def _people(ctx, list_id="any"):
    rows = ctx.con.execute("SELECT * FROM persons ORDER BY display_name").fetchall()
    return [r for r in rows if list_id == "any" or r["list_id"] == list_id]


def test_sourcing_one_list_uses_its_search_and_marks_every_lead(lctx):
    comp, data = _add(lctx), _add(lctx, "Databases", 10, "staff engineer, databases")
    assert main(["source", "--list", "databases"], lctx) == 0          # names aren't case-sensitive
    assert [q for q, _ in lctx.exa.queries] == ["staff engineer, databases"]
    people = _people(lctx)
    assert len(people) == 3 and all(p["list_id"] == data["list_id"] for p in people)      # Eve is at Apple
    assert not _people(lctx, comp["list_id"])
    run = lctx.con.execute("SELECT * FROM runs WHERE command='source'").fetchone()
    assert (run["list_id"], run["ok"], run["skipped"], run["repeats"]) == (data["list_id"], 3, 1, 0)
    assert people[0]["linkedin_url"] == "https://linkedin.com/in/bob-databasea"


@pytest.mark.parametrize("status", ["paused", "retired"])
def test_inactive_lists_are_skipped(lctx, capsys, status):
    _add(lctx, status=status)
    assert main(["source", "--list", "Compilers"], lctx) == 0
    assert main(["source", "--all-lists"], lctx) == 0
    assert lctx.exa.queries == [] and not _people(lctx)
    assert capsys.readouterr().out.count(f"skipped ({status})") == 2


def test_quota_stops_sourcing_and_resets_on_monday(lctx, capsys):
    row = _add(lctx, quota=5)
    lctx.settings.data.setdefault("sourcing", {})["engineer_per_query"] = 3
    main(["source", "--list", "Compilers"], lctx)                       # 3 per search
    assert lists.room(lctx.con, row) == 2
    main(["source", "--list", "Compilers"], lctx)                       # only 2 left in the quota
    assert len(_people(lctx)) == 5 and lists.room(lctx.con, row) == 0
    searches = len(lctx.exa.queries)
    main(["source", "--list", "Compilers"], lctx)
    assert len(lctx.exa.queries) == searches and "quota of 5 reached" in capsys.readouterr().out   # nothing spent
    lctx.con.execute("UPDATE persons SET created_at='2026-01-01T00:00:00Z'")                       # an earlier week
    assert lists.room(lctx.con, row) == 5


def test_person_stays_on_one_list_and_is_counted_as_repeat(lctx):
    first, second = _add(lctx), _add(lctx, "Also compilers")
    main(["source", "--list", "Compilers"], lctx)
    main(["source", "--list", "Also compilers"], lctx)
    on = [{p["display_name"] for p in _people(lctx, r["list_id"])} for r in (first, second)]
    assert len(on[0]) == 5 and not on[0] & on[1]
    rep = lctx.con.execute("SELECT repeats FROM runs WHERE list_id=? AND command='source'", (second["list_id"],)).fetchone()
    assert rep["repeats"] == 5


def test_all_lists_run_and_one_failure_does_not_stop_the_rest(lctx, monkeypatch, capsys):
    bad, good = _add(lctx, "A broken list"), _add(lctx, "Databases", 10, "staff engineer, databases")
    real = cold.source

    def flaky(ctx, run, group, limit, *a):
        if ctx.list_id == bad["list_id"]:
            raise RuntimeError("Exa is down")
        return real(ctx, run, group, limit, *a)
    monkeypatch.setattr(cold, "source", flaky)
    assert main(["source", "--all-lists"], lctx) == 1                   # visible as a failure to a scheduler
    assert len(_people(lctx, good["list_id"])) == 3
    status = {r["list_id"]: (r["status"], r["error"]) for r in lctx.con.execute("SELECT * FROM runs").fetchall()}
    assert status[bad["list_id"]] == ("error", "RuntimeError: Exa is down") and status[good["list_id"]][0] == "ok"


def test_group_command_still_works_and_keeps_its_own_place(lctx):
    row = _add(lctx)
    lctx.settings.data["sourcing"] = {"queries": {"engineer": ["databases one", "databases two"]}, "moved_to_us": "off"}
    assert main(["source", "--group", "engineer", "--via", "exa", "--limit", "1"], lctx) == 0
    assert db.get_cursor(lctx.con, "exa_people", "engineer_query") == "1"
    main(["source", "--list", "Compilers"], lctx)
    assert db.get_cursor(lctx.con, "exa_people", "engineer_query") == "1"
    assert db.get_cursor(lctx.con, "exa_people", f"engineer_query@{row['list_id']}") == "0"
    assert len(_people(lctx, None)) == 1                                # group leads have no list
    assert lctx.settings.get("sourcing.queries.engineer") == ["databases one", "databases two"]   # list settings don't leak
    assert main(["lists", "assign", "Compilers"], lctx) == 0
    assert not _people(lctx, None)


def test_apply_file_creates_updates_and_keeps_paused(lctx, tmp_path, capsys):
    f = tmp_path / "lists.toml"
    f.write_text('[[list]]\nname = "R"\ngroup = "researcher"\nweekly_quota = 5\nfield = "biology"\n'
                 '[list.filters]\nmax_h_index = 20\n', encoding="utf-8")
    assert main(["lists", "apply", str(f)], lctx) == 0
    main(["lists", "pause", "R"], lctx)
    f.write_text(f.read_text().replace("weekly_quota = 5", "weekly_quota = 9"), encoding="utf-8")
    assert main(["lists", "apply", str(f)], lctx) == 0
    row = lists.get(lctx.con, "R")
    assert (row["weekly_quota"], row["status"], json.loads(row["query_config"])["field"]) == (9, "paused", "biology")
    assert lists.scoped(lctx, row).settings.get("sourcing.researcher_max_h") == 20
    assert "created: R" in capsys.readouterr().out


@pytest.mark.parametrize("segment, config, message", [
    ("engineer", {"filters": {"companys": ["Apple"]}}, "unknown engineer filter"),
    ("engineer", {"filters": {"companies": ["Aple"]}}, "unknown companies"),
    ("engineer", {"queries": "one string"}, "list of search phrases"),
    ("engineer", {"filters": {"moved_to_us": "maybe"}}, "require, prefer or off"),
    ("researcher", {"queries": ["x"]}, "not `queries`"),
    ("researcher", {"filters": {"max_h_index": "20"}}, "whole number"),
    ("founder", {"source": "patents"}, "source for founder"),
    ("founder", {"source": "sec_form_d", "queries": ["x"]}, "doesn't use search phrases"),
    ("doctor", {}, "group must be one of"),
])
def test_mistakes_are_caught_when_saving(con, segment, config, message):
    with pytest.raises(lists.ListError, match=message):
        lists.save(con, "X", segment, config, 5)


def test_wrong_file_saves_nothing(lctx, tmp_path):
    f = tmp_path / "lists.toml"
    f.write_text('[[list]]\nname="Good"\ngroup="founder"\nweekly_quota=5\n[[list]]\nname="Bad"\ngroup="founder"\nweekly_quota=-1\n')
    assert main(["lists", "apply", str(f)], lctx) == 2 and lists.all_lists(lctx.con) == []
    assert main(["source", "--list", "Nope"], lctx) == 2


def test_example_file_is_valid(con):
    from pathlib import Path
    done = lists.apply_file(con, Path(__file__).parents[1] / "lists.example.toml")
    assert [w for _, w in done] == ["created"] * 3
    assert sorted(r["segment"] for r in lists.all_lists(con)) == ["engineer", "founder", "researcher"]


def test_founder_list_narrows_the_funding_window(lctx):
    import datetime as dt
    lists.save(lctx.con, "F", "founder", {"queries": ["founders"], "filters": {"funding_within_days": 180}}, 5)
    sub = lists.scoped(lctx, lists.get(lctx.con, "F"))
    from lead_engine.runtime import Run
    with Run(lctx.con, "x") as r:
        cold._funding_evidence(sub, r, "Acme", "Ada Lovelace")
    since = lctx.exa.queries[-1][1]["start_published_date"][:10]
    assert since == (dt.date.today() - dt.timedelta(days=180)).isoformat()


def test_researchers_continue_with_new_people(ctx, router):
    """Every run used to draw the same random sample, so weekly runs found nobody new."""
    from lead_engine.runtime import Run
    from lead_engine.sources import researchers

    def sample(request):
        import httpx
        seed = int(request.url.params["seed"])
        return httpx.Response(200, json={"results": [
            {"id": f"https://openalex.org/A{seed}{i}", "display_name": f"Person {seed} {i}", "works_count": 40,
             "cited_by_count": 900, "summary_stats": {"h_index": 12},
             "counts_by_year": [{"year": db.now()[:4] and int(db.now()[:4]), "works_count": 5}],
             "last_known_institutions": [{"display_name": "MIT", "country_code": "US"}]} for i in range(4)]})
    router.add("GET", r"/authors", handler=sample)
    router.add("GET", r"/works", {"results": []})
    ctx.settings.data.setdefault("sourcing", {})["moved_to_us"] = "off"
    names = []
    for _ in range(3):
        with Run(ctx.con, "source") as r:
            assert researchers.source(ctx, r, 2) == 2
        names.append({p["display_name"] for p in ctx.con.execute("SELECT display_name FROM persons").fetchall()})
    assert [len(n) for n in names] == [2, 4, 6]
