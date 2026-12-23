"""AB5: measuring new against repeat people."""
import pytest
from test_lists import _engineer
from test_sourcing import FakeExa

from lead_engine import repeat_test
from lead_engine.cli import main
from lead_engine.runtime import Run


@pytest.fixture
def rctx(ctx):
    ctx.exa = FakeExa()
    ctx.settings.data["sourcing"] = {"queries": {"engineer": ["q1", "q2", "q3"]}, "engineer_companies": ["Microsoft"],
                                     "moved_to_us": "off"}
    return ctx


def _day(ctx, day, names):
    ctx.exa.routes = []
    ctx.exa.on("q1", [_engineer(f"Ada {n}") for n in names] + [_engineer("Eve Elsewhere", "Apple")])
    with Run(ctx.con, "repeat-test") as r:
        return repeat_test.run_group(ctx, r, "engineer", 2, day), r


def test_counts_new_and_repeat_people_and_adds_no_leads(rctx):
    _day(rctx, "2026-12-01", ["Aa", "Bb", "Cc", "Dd"])
    _day(rctx, "2026-12-08", ["Aa", "Bb", "Ee", "Ff"])
    msg, run = _day(rctx, "2026-12-15", ["Aa", "Ee", "Gg", "Hh"])
    rows = repeat_test.analyse(repeat_test.history(rctx.con, "engineer"))
    assert [(r["returned"], r["fit"], r["new"], r["repeat"]) for r in rows] == [(5, 4, 4, 0), (5, 4, 2, 2), (5, 4, 2, 2)]
    assert all(r["cost_usd"] == pytest.approx(2 * 0.007 + 5 * 0.001) for r in rows)
    assert {q for q, _ in rctx.exa.queries} == {"q1", "q2"}             # always the same searches
    assert repeat_test.recommend("engineer", rows).startswith("weekly: 4 of 8 fitting people (50%)")
    assert rctx.con.execute("SELECT COUNT(*) AS n FROM persons").fetchone()["n"] == 0


def test_same_day_and_changed_searches_do_not_count(rctx):
    _day(rctx, "2026-12-01", ["Aa"])
    spent = len(rctx.exa.queries)
    assert "already done today" in _day(rctx, "2026-12-01", ["Bb"])[0] and len(rctx.exa.queries) == spent
    rctx.settings.data["sourcing"]["queries"]["engineer"] = ["other", "q2"]
    with pytest.raises(RuntimeError, match="can't be compared"):
        _day(rctx, "2026-12-02", ["Bb"])
    assert len(repeat_test.history(rctx.con, "engineer")) == 1


@pytest.mark.parametrize("new, want", [(10, "weekly:"), (5, "weekly:"), (3, "every two weeks:"), (1, "monthly")])
def test_recommendation(new, want):
    rows = [{"date": f"2026-12-0{d}", "fit": 10, "new": 10 if d == 1 else new} for d in (1, 2, 3)]
    assert repeat_test.recommend("engineer", rows).startswith(want)
    assert "2 of 3" in repeat_test.recommend("engineer", rows[:2])


def test_exa_reported_cost_is_used(ctx, router):
    from lead_engine.sources import cold
    router.add("POST", r"api.exa.ai/search", {"results": [{"url": "u"}], "costDollars": {"total": 0.032}})
    with Run(ctx.con, "x") as r:
        cold._search(ctx, r, "q", num_results=25, include_text=True)
    assert r.cost_usd == pytest.approx(0.032)


def test_command(rctx, capsys):
    rctx.exa.on("q1", [_engineer("Ada Aa")])
    assert main(["repeat-test", "run", "--groups", "engineer"], rctx) == 0
    assert main(["repeat-test", "report"], rctx) == 0
    out = capsys.readouterr().out
    assert "1 fit our filters" in out and "not enough data yet: 1 of 3" in out
