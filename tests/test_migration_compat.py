"""An older Hubzoid on a database a newer one migrated (hubzoid.migrations).

During a rolling upgrade the first new server migrates the shared database
while older servers still run, and an older one may restart. Each migration
records the oldest schema head whose Hubzoid keeps working on the database. An
older Hubzoid that knows that revision uses the database as it is; any other
refuses, as before the record existed. A database that is behind still has to
be upgraded.

The last tests keep the rule true: a revision that would break an older
Hubzoid's reads or writes must say so with ``oldest_compatible_head``.
"""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, inspect, text

from hubzoid import migrations
from hubzoid.migrations import SchemaError
from tests._alembic import migrate_to

HEAD = "op_0102"  # this version's head; a test that fails here after a new revision only needs the id


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    migrations._done.clear()
    monkeypatch.setattr(migrations, "_SETTLE_SECONDS", 0)
    yield
    migrations._done.clear()


def _sqlite(path):
    return create_engine(f"sqlite:///{path}")


def _upgraded_by_newer(eng, store="operational", oldest=HEAD, revision="op_9999", record_head=None):
    """What a newer Hubzoid leaves: its own revision, and its record (or none)."""
    migrations.upgrade(eng, store)
    migrations._done.clear()
    _stamp_newer(eng, store, oldest, revision, record_head)


def _stamp_newer(eng, store="operational", oldest=HEAD, revision="op_9999", record_head=None):
    table, compat = migrations.STORES[store], migrations.compat_table(store)
    with eng.begin() as c:
        c.execute(text(f"UPDATE {table} SET version_num = :r"), {"r": revision})
        c.execute(text(f"DELETE FROM {compat}"))
        if oldest is not None:
            c.execute(text(f"INSERT INTO {compat} (database_head, oldest_head, written_by, written_at) "
                           "VALUES (:r, :o, '9.9.9', 0)"), {"r": record_head or revision, "o": oldest})


def test_head_is_as_this_file_expects():
    assert migrations.head("operational") == HEAD


def test_a_migration_records_how_old_a_hubzoid_may_be(tmp_path):
    eng = _sqlite(tmp_path / "ops.db")
    migrations.upgrade(eng, "operational")
    with eng.connect() as c:
        rows = c.execute(text("SELECT database_head, oldest_head, written_by "
                              "FROM hz_alembic_operational_compat")).all()
    assert len(rows) == 1 and rows[0][0] == HEAD
    assert rows[0][1] == migrations.oldest_compatible("operational") == "op_0102"
    assert rows[0][2]  # the Hubzoid version that wrote it
    assert migrations.state(eng, "operational") == "current"


def test_an_older_store_brought_up_to_date_gets_the_record(tmp_path):
    eng = _sqlite(tmp_path / "ops.db")
    migrate_to(eng, "op_0100")
    assert migrations.recorded_compatible(eng, "operational") is None
    assert migrations.state(eng, "operational") == "behind"
    migrations.upgrade(eng, "operational")
    assert migrations.recorded_compatible(eng, "operational") == "op_0102"


def test_a_start_at_head_writes_nothing(tmp_path):
    """The record is written with a migration only: a read-only process at head
    must keep working, and a newer Hubzoid's record must not be overwritten."""
    eng = _sqlite(tmp_path / "ops.db")
    migrations.upgrade(eng, "operational")
    migrations._done.clear()
    with eng.begin() as c:
        c.execute(text("UPDATE hz_alembic_operational_compat SET written_by = 'marker'"))
    migrations.upgrade(eng, "operational")
    with eng.connect() as c:
        assert c.execute(text("SELECT written_by FROM hz_alembic_operational_compat")).scalar() == "marker"


def test_a_newer_database_that_says_this_version_keeps_working_is_used(tmp_path, caplog):
    eng = _sqlite(tmp_path / "ops.db")
    _upgraded_by_newer(eng, oldest="op_0101")
    with caplog.at_level("WARNING", logger="hubzoid.migrations"):
        migrations.upgrade(eng, "operational")
    assert migrations.current(eng, "operational") == "op_9999"  # left as it is
    assert "newer than this Hubzoid" in caplog.text
    assert migrations.state(eng, "operational") == "newer"


def test_a_newer_database_is_used_without_the_lock_or_a_write(tmp_path):
    """An older server on a newer database never migrates it, so it needs no
    lock file and no write: it starts in a read-only folder too."""
    folder = tmp_path / "gw"
    folder.mkdir()
    _upgraded_by_newer(_sqlite(folder / "ops.db"))
    for lock in folder.glob("*.lock"):  # left by the newer Hubzoid's migration
        lock.unlink()
    files = list(folder.iterdir())
    try:
        for f in files:
            f.chmod(0o444)
        folder.chmod(0o555)
        read_only = _sqlite(folder / "ops.db")
        migrations.upgrade(read_only, "operational")
        read_only.dispose()
        assert not list(folder.glob("*.lock"))
    finally:
        folder.chmod(0o755)
        for f in files:
            f.chmod(0o644)


def test_a_newer_database_without_a_record_is_refused(tmp_path):
    """Upgraded by a Hubzoid that did not record it: nothing says older code
    keeps working, so it is refused, as before the record existed."""
    eng = _sqlite(tmp_path / "ops.db")
    _upgraded_by_newer(eng, oldest=None)
    with pytest.raises(SchemaError, match="newer Hubzoid, and that version did not record"):
        migrations.upgrade(eng, "operational")
    assert migrations.state(eng, "operational") == "incompatible"


def test_a_newer_database_that_needs_a_newer_hubzoid_is_refused(tmp_path):
    eng = _sqlite(tmp_path / "ops.db")
    _upgraded_by_newer(eng, oldest="op_0200")
    with pytest.raises(SchemaError, match="needs a Hubzoid that knows schema revision op_0200"):
        migrations.upgrade(eng, "operational")
    assert migrations.state(eng, "operational") == "incompatible"


def test_a_record_for_another_revision_vouches_for_nothing(tmp_path):
    """Stamped by hand, or left between two revisions: the record names the
    head its Hubzoid migrated to, and is trusted for that revision only."""
    eng = _sqlite(tmp_path / "ops.db")
    _upgraded_by_newer(eng, revision="op_9999", record_head="op_9998")
    with pytest.raises(SchemaError, match="names another revision"):
        migrations.upgrade(eng, "operational")
    assert migrations.state(eng, "operational") == "incompatible"


def test_two_heads_one_unknown_is_refused(tmp_path):
    eng = _sqlite(tmp_path / "ops.db")
    _upgraded_by_newer(eng)
    with eng.begin() as c:
        c.execute(text("INSERT INTO hz_alembic_operational (version_num) VALUES ('op_0102')"))
    with pytest.raises(SchemaError, match="more than one schema head"):
        migrations.upgrade(eng, "operational")


def test_a_newer_hubzoid_migrating_while_this_one_waits_for_the_lock(tmp_path, monkeypatch, caplog):
    """This version found the database behind and waited for the lock; a newer
    one migrated it meanwhile. It checks again and uses it, without migrating."""
    import contextlib

    eng = _sqlite(tmp_path / "ops.db")
    migrate_to(eng, "op_0100")
    real_lock = migrations._cross_process_lock

    @contextlib.contextmanager
    def lock_after_a_newer_hubzoid(engine, store):
        # What a newer Hubzoid leaves (its tables don't matter here): its
        # revision and its record. migrate_to would wait for this process's lock.
        with engine.begin() as c:
            c.execute(text("CREATE TABLE hz_alembic_operational_compat (database_head TEXT, oldest_head TEXT, "
                           "written_by TEXT, written_at FLOAT)"))
        _stamp_newer(engine, oldest="op_0102")
        with real_lock(engine, store):
            yield

    monkeypatch.setattr(migrations, "_cross_process_lock", lock_after_a_newer_hubzoid)
    ran = []
    monkeypatch.setattr(migrations, "_run", lambda *a, **k: ran.append(a))
    with caplog.at_level("WARNING", logger="hubzoid.migrations"):
        migrations.upgrade(eng, "operational")
    assert ran == [] and migrations.current(eng, "operational") == "op_9999"
    assert "newer than this Hubzoid" in caplog.text


def test_a_mismatch_seen_mid_migration_is_read_again(tmp_path, monkeypatch):
    """A newer Hubzoid committing between the revision read and the record
    read looks incompatible for a moment: read again before refusing."""
    eng = _sqlite(tmp_path / "ops.db")
    _upgraded_by_newer(eng, oldest="op_0102")
    real, calls = migrations._classify, []

    def first_mismatched(*a):
        calls.append(1)
        return ("incompatible", "mid-migration") if len(calls) == 1 else real(*a)

    monkeypatch.setattr(migrations, "_classify", first_mismatched)
    migrations.upgrade(eng, "operational")
    assert len(calls) == 2


def test_an_incompatible_upgrade_while_waiting_for_the_lock_is_refused(tmp_path, monkeypatch):
    import contextlib

    eng = _sqlite(tmp_path / "ops.db")
    migrate_to(eng, "op_0100")
    real_lock = migrations._cross_process_lock

    @contextlib.contextmanager
    def lock_after_an_excluding_hubzoid(engine, store):
        with engine.begin() as c:
            c.execute(text("CREATE TABLE hz_alembic_operational_compat (database_head TEXT, oldest_head TEXT, "
                           "written_by TEXT, written_at FLOAT)"))
        _stamp_newer(engine, oldest="op_0200")
        with real_lock(engine, store):
            yield

    monkeypatch.setattr(migrations, "_cross_process_lock", lock_after_an_excluding_hubzoid)
    with pytest.raises(SchemaError, match="op_0200"):
        migrations.upgrade(eng, "operational")
    assert migrations.current(eng, "operational") == "op_9999"


def test_postgres_a_failed_record_write_rolls_the_migration_back(postgres_url, monkeypatch):
    """On PostgreSQL the record is written in the migration's transaction: a
    database never reaches a new revision without it."""
    from tests.test_migrations import _reset_pg

    _reset_pg(postgres_url)
    eng = create_engine(postgres_url)
    try:
        migrate_to(eng, "op_0101")

        def fail(*a, **k):
            raise RuntimeError("record write failed")

        monkeypatch.setattr(migrations, "_record_compatible", fail)
        with pytest.raises(RuntimeError, match="record write failed"):
            migrations.upgrade(eng, "operational")
        assert migrations.current(eng, "operational") == "op_0101"
        assert "lesson" not in {c["name"] for c in inspect(eng).get_columns("hz_dream_findings")}  # op_0102's
    finally:
        eng.dispose()
        _reset_pg(postgres_url)


@pytest.mark.parametrize("oldest,ok", [("op_0101", True), (None, False), ("op_0200", False)])
def test_a_runner_follows_the_same_rule(tmp_path, monkeypatch, oldest, ok):
    """An AgentCore runner or MCP process never migrates. It used to accept any
    newer database; now it follows the newer Hubzoid's record like a server."""
    eng = _sqlite(tmp_path / "ops.db")
    _upgraded_by_newer(eng, oldest=oldest)
    monkeypatch.setenv("HUBZOID_ROLE", "runner")
    if ok:
        migrations.upgrade(eng, "operational")
    else:
        with pytest.raises(SchemaError, match="newer Hubzoid"):
            migrations.upgrade(eng, "operational")


def test_a_runner_still_refuses_a_database_that_is_behind(tmp_path, monkeypatch):
    eng = _sqlite(tmp_path / "ops.db")
    migrate_to(eng, "op_0100")
    monkeypatch.setenv("HUBZOID_ROLE", "runner")
    with pytest.raises(SchemaError, match="older than this runner needs"):
        migrations.upgrade(eng, "operational")
    assert migrations.current(eng, "operational") == "op_0100"


def test_each_store_keeps_its_own_record_in_one_standalone_file(tmp_path):
    eng = _sqlite(tmp_path / "hub.db")
    migrations.upgrade(eng, "operational")
    migrations.upgrade(eng, "hub")
    assert migrations.recorded_compatible(eng, "operational") == "op_0102"
    assert migrations.recorded_compatible(eng, "hub") == "hub_0001"
    _upgraded_by_newer(eng, store="hub", oldest="hub_0001", revision="hub_9999")
    migrations.upgrade(eng, "hub")
    assert migrations.state(eng, "hub") == "newer"
    assert migrations.state(eng, "operational") == "current"


def test_postgres_records_in_the_migration_and_an_older_hubzoid_starts(postgres_url):
    from tests.test_migrations import _reset_pg

    eng = create_engine(postgres_url)
    try:
        _reset_pg(postgres_url)
        migrations.upgrade(eng, "operational")
        assert migrations.recorded_compatible(eng, "operational") == "op_0102"
        _upgraded_by_newer(eng, oldest="op_0102")
        migrations.upgrade(eng, "operational")
        assert migrations.state(eng, "operational") == "newer"
        migrations._done.clear()
        _upgraded_by_newer(eng, oldest="op_0200")
        with pytest.raises(SchemaError):
            migrations.upgrade(eng, "operational")
    finally:
        eng.dispose()
        _reset_pg(postgres_url)


# --- the rule: a revision that breaks older code says so ---------------------

#: Revisions checked: every one after the 2.0.9 merge. op_0080 (one home)
#: dropped tables before this rule, and nothing older than 2.0.9 can start on a
#: database from this release anyway.
FIRST_CHECKED_AFTER = {"operational": "op_0081", "hub": None}


def _schema(conn) -> dict:
    insp = inspect(conn)
    out = {}
    for t in insp.get_table_names():
        if t.startswith("hz_alembic_"):
            continue
        cols = {c["name"]: (bool(c["nullable"]), c.get("default") is not None) for c in insp.get_columns(t)}
        shape = {c["name"]: (str(c["type"]), str(c.get("default"))) for c in insp.get_columns(t)}
        unique = {tuple(i["column_names"]) for i in insp.get_indexes(t) if i.get("unique")}
        unique |= {tuple(u["column_names"]) for u in insp.get_unique_constraints(t)}
        foreign = {tuple(f["constrained_columns"]) for f in insp.get_foreign_keys(t)}
        checks = {c.get("sqltext") for c in insp.get_check_constraints(t)}
        key = tuple(insp.get_pk_constraint(t).get("constrained_columns") or ())
        out[t] = {"cols": cols, "shape": shape, "key": key, "unique": unique, "foreign": foreign,
                  "checks": checks}
    # SQLAlchemy skips expression and partial indexes when it reflects SQLite;
    # SQLite keeps each index's own SQL, which says UNIQUE.
    for table, sql in conn.execute(text("SELECT tbl_name, sql FROM sqlite_master "
                                        "WHERE type = 'index' AND sql IS NOT NULL")):
        if table in out and "UNIQUE" in sql.upper():
            out[table]["unique"].add(" ".join(sql.split()))
    return out


def _breaks_older_code(before: dict, after: dict) -> list[str]:
    """What a revision did that an older Hubzoid's reads or writes may trip on.
    New tables are not checked: older code never uses them."""
    out = []
    for t, old in before.items():
        new = after.get(t)
        if new is None:
            out.append(f"dropped table {t}")
            continue
        for col, (nullable, _default) in old["cols"].items():
            if col not in new["cols"]:
                out.append(f"dropped column {t}.{col}")
            elif nullable and not new["cols"][col][0]:
                out.append(f"made {t}.{col} NOT NULL")
            elif not nullable and new["cols"][col][0]:
                out.append(f"made {t}.{col} nullable")  # an older reader may not expect NULL
        for col, (nullable, default) in new["cols"].items():
            if col not in old["cols"] and not nullable and not default:
                out.append(f"added NOT NULL column {t}.{col} without a default")
        for col, (kind, default) in old.get("shape", {}).items():
            now = new.get("shape", {}).get(col)
            if now is not None and now[0] != kind:
                out.append(f"changed the type of {t}.{col} ({kind} to {now[0]})")
            if now is not None and now[1] != default:
                out.append(f"changed the default of {t}.{col}")
        if old.get("key", ()) != new.get("key", ()):
            out.append(f"changed the primary key of {t}")
        for what in ("unique", "foreign", "checks"):
            for extra in sorted(map(str, new[what] - old[what])):
                out.append(f"added a {what} constraint on {t} {extra}")
    return out


def _checked(store):
    script = migrations._script(store)[1]
    order = [r.revision for r in script.walk_revisions()][::-1]  # base first
    first = FIRST_CHECKED_AFTER[store]
    start = order.index(first) + 1 if first else 1
    return order, order[start - 1], order[start:]


@pytest.mark.parametrize("store", ["operational", "hub"])
def test_each_revision_that_breaks_older_code_says_so(tmp_path, store):
    """Walk the chain one revision at a time and compare the schema. Every
    revision since 2.0.9 only adds; a future one that drops, renames or adds a
    NOT NULL column without a default, a unique index or a constraint to an
    existing table must set ``oldest_compatible_head``, so an older Hubzoid
    refuses the database instead of failing on it later."""
    script = migrations._script(store)[1]
    order, start, checked = _checked(store)
    eng = _sqlite(tmp_path / "walk.db")
    migrate_to(eng, start, store)
    with eng.connect() as c:
        before = _schema(c)
    undeclared = {}
    floor = migrations.BASE_COMPATIBLE[store]
    for rev in checked:
        migrate_to(eng, rev, store)
        with eng.connect() as c:
            after = _schema(c)
        broken = _breaks_older_code(before, after)
        declared = getattr(script.get_revision(rev).module, "oldest_compatible_head", None)
        if broken and order.index(rev) > order.index(migrations.BASE_COMPATIBLE[store]):
            # After the base a break must move the oldest head past the last one.
            if not declared or order.index(declared) <= order.index(floor):
                undeclared[rev] = broken
        elif broken and not declared:
            undeclared[rev] = broken
        floor = declared or floor
        before = after
    assert not undeclared, (
        "These revisions change what an older Hubzoid reads or writes, so each must set "
        "oldest_compatible_head to a later revision than the one before it (see "
        f"hubzoid/migrations/__init__.py): {undeclared}")
    if store == "operational":
        assert checked[:2] == ["op_0082", "op_0090"] and checked[-1] == migrations.head(store)


def test_the_guard_sees_a_unique_expression_index_sqlalchemy_does_not_reflect(tmp_path):
    import warnings

    eng = _sqlite(tmp_path / "x.db")
    with eng.begin() as c:
        c.execute(text("CREATE TABLE hz_t (id INTEGER PRIMARY KEY, uid TEXT)"))
    with eng.connect() as c, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        before = _schema(c)
    with eng.begin() as c:
        c.execute(text("CREATE UNIQUE INDEX hz_t_uid ON hz_t (lower(uid))"))
    with eng.connect() as c, warnings.catch_warnings():
        warnings.simplefilter("ignore")
        found = _breaks_older_code(before, _schema(c))
    assert any("unique" in f and "lower(uid)" in f for f in found), found


def test_the_guard_sees_a_breaking_change():
    before = {"hz_x": {"cols": {"a": (True, False), "b": (True, False)}, "unique": set(),
                       "foreign": set(), "checks": set()}}
    after = {"hz_x": {"cols": {"a": (False, False), "c": (False, False), "d": (False, True)},
                      "unique": {("a",)}, "foreign": set(), "checks": set()}}
    found = _breaks_older_code(before, after)
    assert "dropped column hz_x.b" in found
    assert "made hz_x.a NOT NULL" in found
    assert "added NOT NULL column hz_x.c without a default" in found
    assert not any("hz_x.d" in f for f in found)  # NOT NULL with a default is fine
    assert any(f.startswith("added a unique constraint on hz_x") for f in found)
    assert _breaks_older_code(before, {}) == ["dropped table hz_x"]
    typed = {"hz_x": {**before["hz_x"], "shape": {"a": ("TEXT", "None")}, "key": ("a",)}}
    retyped = {"hz_x": {**before["hz_x"], "shape": {"a": ("INTEGER", "'0'")}, "key": ()}}
    loosened = {"hz_x": {**before["hz_x"], "cols": {"a": (True, False), "b": (True, False)}}}
    assert "made hz_x.a nullable" in _breaks_older_code(after, {"hz_x": {**after["hz_x"], **loosened["hz_x"],
                                                                        "cols": {**after["hz_x"]["cols"],
                                                                                 "a": (True, False)}}})
    found = _breaks_older_code(typed, retyped)
    assert "changed the type of hz_x.a (TEXT to INTEGER)" in found
    assert "changed the default of hz_x.a" in found and "changed the primary key of hz_x" in found


@pytest.mark.parametrize("store", ["operational", "hub"])
def test_every_revision_after_the_base_decides_and_the_history_stays_linear(store):
    """Each revision after the base says which older Hubzoid keeps working
    (the previous value when it only adds), names itself or an ancestor, never
    moves back, and has one parent and one child: the record's oldest head is
    only meaningful along one line."""
    script = migrations._script(store)[1]
    order = [r.revision for r in script.walk_revisions()][::-1]
    base = migrations.BASE_COMPATIBLE[store]
    assert base in order
    floor = base
    for rev in order[order.index(base) + 1:]:
        r = script.get_revision(rev)
        declared = getattr(r.module, "oldest_compatible_head", None)
        assert declared, f"{rev} must set oldest_compatible_head (the previous value, {floor}, if it only adds)"
        assert isinstance(r.down_revision, str), f"{rev}: the history after {base} stays linear"
        assert len(r.nextrev) <= 1, f"{rev} has more than one child"
        ancestors = {x.revision for x in script.iterate_revisions(rev, "base")}
        assert declared in ancestors, f"{rev}: oldest_compatible_head {declared} is not {rev} or before it"
        assert order.index(declared) >= order.index(floor), f"{rev} moves the oldest head back"
        floor = declared
    assert migrations.oldest_compatible(store) == floor
    assert script.get_current_head() in order[order.index(base):]


def test_a_backup_rehearsal_reports_each_store(tmp_path):
    """Rehearsing a restore with an older Hubzoid: a newer operational store it
    may use is reported as used as it is, and a hub store it may not use is a
    problem, as the bridge would refuse it."""
    from hubzoid import backup

    eng = _sqlite(tmp_path / "hub.db")
    migrations.upgrade(eng, "operational")
    migrations.upgrade(eng, "hub")
    _stamp_newer(eng, oldest="op_0102")
    _stamp_newer(eng, store="hub", oldest="hub_0002", revision="hub_9999")
    migrations._done.clear()
    out = backup._upgrade_and_count(eng, migrations, inspect, text)
    assert out["schema"] == "newer" and out["upgraded"] is False and out["revision"] == "op_9999"
    assert out["hub_schema"] == "incompatible" and out["problems"]
