"""AB3: the migration must work on a new and on an existing database, and lose nothing."""
import pytest

from lead_engine import db, migrations, storage
from lead_engine.cli import main
from lead_engine.emails.finders import request_hash

NEW_PERSON_FIELDS = {"list_id", "linkedin_url", "timezone", "alt_emails", "attio_person_id", "email_checked_at"}


def _columns(con, table):
    return {d[0] for d in con.execute(f"SELECT * FROM {table} LIMIT 0").description}


@pytest.fixture
def old(ctx):
    """An existing version-1 database with leads in it, opened directly (the engine would refuse it)."""
    con = storage.connect(ctx.settings)
    for stmt in storage.statements(con, db.SCHEMA):
        con.execute(stmt)
    t = "2026-10-20T00:00:00Z"
    for i in range(3):
        con.execute("INSERT INTO persons(person_id,display_name,segment,us_located,email,created_at,updated_at) "
                    "VALUES(?,?,?,?,?,?,?)", (f"p{i}", f"Person {i}", "engineer", 1, f"p{i}@x.io" if i else None, t, t))
        con.execute("INSERT INTO person_identifiers VALUES(?,?,?,?,?)", (f"p{i}", "linkedin", f"linkedin.com/in/p{i}", "high", t))
        con.execute("INSERT INTO signals(signal_id,person_id,signal_type,provenance,observed_at) VALUES(?,?,?,?,?)",
                    (f"s{i}", f"p{i}", "role", "src", t))
    con.execute("INSERT INTO enrichment_ledger VALUES(?,?,?,?,?,?,?,?)",
                ("l1", "p1", "reoon", db.verify_hash("p1@x.io"), 0, "hit", "{}", "2026-10-22T09:00:00Z"))
    con.execute("INSERT INTO enrichment_ledger VALUES(?,?,?,?,?,?,?,?)",
                ("l2", "p2", "hunter", request_hash("hunter", "p2"), 0, "hit", "{}", t))
    con.commit()
    yield con
    con.close()


def test_new_database_gets_everything(con):
    assert migrations.version(con) == migrations.LATEST and migrations.pending(con) == []
    assert NEW_PERSON_FIELDS <= _columns(con, "persons") and "weekly_quota" in _columns(con, "lead_lists")


def test_existing_database_is_upgraded_without_losing_data(ctx, old):
    before = [tuple(r) for r in old.execute(
        "SELECT person_id, display_name, segment, us_located, email, created_at FROM persons ORDER BY person_id").fetchall()]
    old.commit()
    assert main(["migrate"], ctx) == 0
    con = ctx.con
    after = [tuple(r) for r in con.execute(
        "SELECT person_id, display_name, segment, us_located, email, created_at FROM persons ORDER BY person_id").fetchall()]
    assert after == before and len(after) == 3
    assert con.execute("SELECT COUNT(*) AS n FROM signals").fetchone()["n"] == 3
    p1, p2 = db.get_person(con, "p1"), db.get_person(con, "p2")
    assert p1["linkedin_url"] == "https://linkedin.com/in/p1"
    assert p1["email_checked_at"] == "2026-10-22T09:00:00Z" and p2["email_checked_at"] is None
    assert p1["list_id"] is None
    con.commit()
    assert migrations.upgrade(con) == []                      # running it again does nothing


def test_other_commands_refuse_an_outdated_database(ctx, old, capsys):
    assert main(["score"], ctx) == 1
    assert "lead-engine migrate" in capsys.readouterr().err
    assert main(["--dry-run", "migrate"], ctx) == 0           # shows the steps, changes nothing
    assert "step 2" in capsys.readouterr().err
    assert migrations.version(old) == 1


def test_failed_migration_leaves_the_database_as_it_was(old, monkeypatch):
    def boom(con):
        raise RuntimeError("boom")
    v, name, steps = migrations.MIGRATIONS[0]
    monkeypatch.setattr(migrations, "MIGRATIONS", [(v, name, (*steps, boom))])
    with pytest.raises(RuntimeError, match="boom"):
        migrations.upgrade(old)
    assert migrations.version(old) == 1 and not NEW_PERSON_FIELDS & _columns(old, "persons")


def test_migration_that_drops_rows_is_undone(old, monkeypatch):
    v, name, steps = migrations.MIGRATIONS[0]
    monkeypatch.setattr(migrations, "MIGRATIONS", [(v, name, (*steps, "DELETE FROM signals"))])
    with pytest.raises(RuntimeError, match="row counts changed"):
        migrations.upgrade(old)
    assert old.execute("SELECT COUNT(*) AS n FROM signals").fetchone()["n"] == 3


def test_old_sqlite_file_imports_into_the_new_tables(ctx, tmp_path):
    from lead_engine import importer
    src = db.connect(tmp_path / "v1.sqlite")
    src.executescript(db.SCHEMA)
    src.execute("INSERT INTO persons(person_id,display_name,created_at,updated_at) VALUES('p9','Old Lead','t','t')")
    src.commit()
    src.close()
    res = importer.import_sqlite(ctx.con, tmp_path / "v1.sqlite")
    assert res["missing"] == 0 and db.get_person(ctx.con, "p9")["display_name"] == "Old Lead"
