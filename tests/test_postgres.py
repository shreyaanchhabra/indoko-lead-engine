"""AB2: Postgres behaviour and the SQLite import. The import tests run on SQLite too; `pg_url` tests
need TEST_DATABASE_URL."""
import pytest

from lead_engine import db, importer, storage
from lead_engine.cli import main
from lead_engine.runtime import AlreadyRunning, Run, advisory_lock


def test_row_iterates_values_like_sqlite():
    r = storage.Row(["a", "b"], [1, 2])
    a, b = r
    assert (a, b) == (1, 2) and dict(r) == {"a": 1, "b": 2} and len(r) == 2
    with pytest.raises(IndexError):
        r["missing"]


@pytest.mark.parametrize("url, want", [
    ("postgresql://u:p@ep-cool-1-pooler.us-east-2.aws.neon.tech/db?sslmode=require",
     "postgresql://u:p@ep-cool-1.us-east-2.aws.neon.tech/db?sslmode=require"),
    ("postgresql://u:p-pooler.x@ep-cool-1.us-east-2.aws.neon.tech/db",
     "postgresql://u:p-pooler.x@ep-cool-1.us-east-2.aws.neon.tech/db"),
    ("postgresql://u:p@db-pooler.example.com/db", "postgresql://u:p@db-pooler.example.com/db"),
])
def test_neon_pooled_host_is_replaced(url, want):
    assert storage.direct_url(url) == want


def test_page_finder_needs_an_exa_key(ctx):
    from lead_engine.emails import finders

    assert "published_page" in finders.available(ctx)
    ctx.settings.secrets["EXA_API_KEY"] = ""
    assert "published_page" not in finders.available(ctx)     # skipped, instead of stopping the pipeline


def _pg(url):
    import psycopg

    con = storage.PgConnection(psycopg.connect(url))
    storage.init(con)
    return con


def test_pg_keeps_full_precision_and_drops_nul(pg_url):
    con = _pg(pg_url)
    db.ledger_add(con, None, "exa", "h", 0.123456789012, "hit", {})
    assert db.ledger_spent(con) == 0.123456789012
    pid = db.create_person(con, "Ada\x00 Lovelace")
    assert db.get_person(con, pid)["display_name"] == "Ada Lovelace"
    assert con.execute("SELECT 7 % 4 AS r").fetchone()["r"] == 3
    con.close()


def test_pg_lock_is_exclusive_and_released_after_an_sql_error(pg_url):
    import psycopg

    a, b = _pg(pg_url), _pg(pg_url)
    with pytest.raises(psycopg.Error):
        with advisory_lock(a):
            with pytest.raises(AlreadyRunning):
                with advisory_lock(b):
                    pass
            a.execute("SELECT * FROM no_such_table")
    with advisory_lock(b):      # released, although the first holder failed
        pass
    a.close(), b.close()


@pytest.fixture
def old_db(tmp_path):
    """A small SQLite database like the one from the first test runs."""
    path = tmp_path / "old.sqlite"
    con = db.connect(path)
    db.init_db(con)
    for i in range(5):
        pid = db.create_person(con, f"Person {i}", segment="engineer", us_located=1)
        db.add_identifier(con, pid, "linkedin", f"https://linkedin.com/in/p{i}")
        db.add_signal(con, pid, "role", 1, "src", evidence_text="Staff Engineer", url="u")
        db.record_score(con, pid, "v1", "engineer", 0.1 + i / 7, 50.0, {}, "h")
        db.ledger_add(con, pid, "pattern_guess", importer_hash("pattern_guess", pid), 0.007, "miss", {"candidates": []})
    db.touch_person(con, pid, email="p4@x.io", email_status="verified")
    db.upsert_source_record(con, "exa_people", "u1", "person", {"name": "Person"})
    db.set_cursor(con, "exa_people", "engineer_query", "40")
    with Run(con, "source") as r:
        r.cost_usd = 5.0
    con.commit()
    con.close()
    return path


def importer_hash(provider, pid):
    from lead_engine.emails.finders import request_hash
    return request_hash(provider, pid)


def test_import_copies_everything_and_repeats_safely(ctx, old_db, capsys):
    assert main(["import-sqlite", str(old_db)], ctx) == 0
    n = lambda t: ctx.con.execute(f"SELECT COUNT(*) n FROM {t}").fetchone()["n"]  # noqa: E731
    assert (n("persons"), n("signals"), n("scores"), n("enrichment_ledger")) == (5, 5, 5, 5)
    assert db.get_cursor(ctx.con, "exa_people", "engineer_query") == "40"
    assert "every row in the file is accounted for" in capsys.readouterr().out
    again = importer.import_sqlite(ctx.con, old_db)
    assert all(t["added"] == 0 and t["missing"] == 0 for t in again["tables"].values()) and n("persons") == 5


def test_import_joins_people_already_there(ctx, old_db):
    """The sprint order is: small run on Neon first, then the import. The overlap must not duplicate."""
    con = ctx.con
    mine = db.create_person(con, "Person 4", segment="engineer")
    db.add_identifier(con, mine, "linkedin", "https://www.linkedin.com/in/P4/")
    db.set_cursor(con, "exa_people", "engineer_query", "3")
    con.commit()
    res = importer.import_sqlite(con, old_db)
    assert res["people_already_there"] == 1 and res["missing"] == 0
    assert con.execute("SELECT COUNT(*) n FROM persons").fetchone()["n"] == 5
    assert db.get_person(con, mine)["email"] == "p4@x.io"            # blank filled from the old record
    assert len(db.evidence_for(con, mine)) == 1                      # evidence followed the person
    assert db.ledger_seen(con, "pattern_guess", importer_hash("pattern_guess", mine))   # no paying twice
    assert db.get_cursor(con, "exa_people", "engineer_query") == "40"


def test_import_dry_run_and_bad_files_change_nothing(ctx, old_db, tmp_path):
    importer.import_sqlite(ctx.con, old_db, dry_run=True)
    assert ctx.con.execute("SELECT COUNT(*) n FROM persons").fetchone()["n"] == 0
    with pytest.raises(importer.ImportFailed, match="no such file"):
        importer.import_sqlite(ctx.con, tmp_path / "nope.sqlite")
    import sqlite3
    other = sqlite3.connect(tmp_path / "other.sqlite")
    other.execute("CREATE TABLE t(x)")
    other.close()
    with pytest.raises(importer.ImportFailed, match="not a lead-engine database"):
        importer.import_sqlite(ctx.con, tmp_path / "other.sqlite")
