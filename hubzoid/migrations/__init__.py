"""Versioned schema for Hubzoid's own tables, run with Alembic.

Two stores, two migration sets, each with its own version table so they never
collide with each other, with Open WebUI's migrations or with DBOS's:

  * ``operational`` (``hz_alembic_operational``): the shared deployment store:
    access, identities, audit, workflow catalog and state, usage.
  * ``hub`` (``hz_alembic_hub``): each hub's own database: inbound history.

In a standalone hub both live in the same SQLite file. ``upgrade()`` runs once per
engine per process, under a cross-process lock (a Postgres advisory lock, or a
file lock next to a SQLite database) so bridges starting together don't race.
A database already at the latest revision is left alone, without the lock.

Existing installs predate versioning and may hold any subset of today's tables.
The baseline revisions therefore create only what is missing and then verify the
columns of what already exists; a table that doesn't match is refused rather
than stamped.

A database stamped by a newer Hubzoid is used as it is when that Hubzoid says
this one keeps working on it, so an older server can restart during a rolling
upgrade. Each migration run records, next to the store's version table
(``<version table>_compat``, one row), the head it migrated the database to
and the oldest schema head whose Hubzoid keeps working on it. A Hubzoid that
does not know the database's revision uses it only when that record names
exactly this revision and an oldest head it knows; otherwise it refuses, as
before the record existed.

Every revision after ``BASE_COMPATIBLE`` sets ``oldest_compatible_head``: the
previous revision's value when it only adds tables, nullable columns or
columns with a server default, or the head of the first release that works
with it when it breaks older code (drops or renames a table or column an
older release uses, changes a column's type, default or nullability, adds a
NOT NULL column without a default, a key, a unique index or a constraint to a
table an older release writes, or rewrites data into a form older code
misreads). Such a revision needs every older process stopped before it runs:
the record keeps an older one from starting, not one that already runs. The
history after the base stays linear. tests/test_migration_compat.py checks
the schema side of these rules.
"""
from __future__ import annotations

import contextlib
import functools
import logging
import threading
import time
from pathlib import Path
from weakref import WeakKeyDictionary

from sqlalchemy import inspect
from sqlalchemy.engine import Engine

log = logging.getLogger("hubzoid.migrations")

STORES = {
    "operational": "hz_alembic_operational",
    "hub": "hz_alembic_hub",
}
#: The oldest head a store's record names when no revision sets
#: ``oldest_compatible_head``: the heads when the record was introduced. Every
#: revision since 2.0.9 only adds, and a Hubzoid older than the record never
#: reads it, so nothing older needs excluding.
BASE_COMPATIBLE = {
    "operational": "op_0102",
    "hub": "hub_0001",
}
_ROOT = Path(__file__).parent
#: How often, and how far apart, an apparently incompatible store is read
#: again before it is refused (a newer Hubzoid may be mid-migration).
_SETTLE_TRIES, _SETTLE_SECONDS = 3, 1.0
_done: "WeakKeyDictionary[Engine, set[str]]" = WeakKeyDictionary()
_lock = threading.Lock()


class SchemaError(RuntimeError):
    """The database schema can't be used by this version of Hubzoid."""


@functools.lru_cache(maxsize=None)
def _script(store: str):
    """The store's Alembic config and scripts, read once per process: the
    revision files don't change while it runs, and /readyz asks on every probe."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config()
    cfg.set_main_option("script_location", str(_ROOT / store))
    return cfg, ScriptDirectory.from_config(cfg)


@contextlib.contextmanager
def _cross_process_lock(engine: Engine, store: str):
    """Serialize migrations of one database across processes."""
    if engine.dialect.name == "postgresql":
        from sqlalchemy import text

        key = 726104900 + list(STORES).index(store)
        with engine.connect() as conn:
            conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": key})
            conn.commit()
            try:
                yield
            finally:
                conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": key})
                conn.commit()
        return
    db = engine.url.database
    if engine.dialect.name == "sqlite" and db and db != ":memory:":
        from .. import _file_lock

        lock_path = Path(db).with_name(Path(db).name + f".{store}.migrate.lock")
        with open(lock_path, "a") as fh:
            _file_lock.lock(fh)
            try:
                yield
            finally:
                _file_lock.unlock(fh)
        return
    yield


def compat_table(store: str) -> str:
    """The one-row table that records how old a Hubzoid may be and still use
    this store, next to its version table."""
    return STORES[store] + "_compat"


def oldest_compatible(store: str, script=None) -> str:
    """The oldest schema head whose Hubzoid keeps working on a database at this
    version's head: the latest ``oldest_compatible_head`` along the chain, else
    the store's base."""
    script = script or _script(store)[1]
    for rev in script.walk_revisions():  # head first
        declared = getattr(rev.module, "oldest_compatible_head", None)
        if declared:
            return declared
    return BASE_COMPATIBLE[store]


def recorded_compatible(engine: Engine, store: str) -> str | None:
    """The oldest head the database's record names, or None without one."""
    rows = _record(engine, store)
    return rows[0][1] if len(rows) == 1 else None


def _record(engine: Engine, store: str) -> list[tuple[str, str]]:
    """The record's rows: ``(database_head, oldest_head)``."""
    table = compat_table(store)
    if not inspect(engine).has_table(table):
        return []
    from sqlalchemy import text

    with engine.connect() as conn:
        return [tuple(r) for r in conn.execute(text(f"SELECT database_head, oldest_head FROM {table}"))]


def _versions(engine: Engine, store: str) -> list[str]:
    """Every revision in the store's version table: one, except for a database
    with two heads (none of Hubzoid's own; a hand-made one)."""
    table = STORES[store]
    if not inspect(engine).has_table(table):
        return []
    from sqlalchemy import text

    with engine.connect() as conn:
        return [r[0] for r in conn.execute(text(f"SELECT version_num FROM {table}"))]


def _known(script) -> set[str]:
    return {r.revision for r in script.walk_revisions()}


def _classify(engine: Engine, store: str, script) -> tuple[str, str]:
    """``(state, why)`` for ``state()``; ``why`` explains ``incompatible``."""
    versions = _versions(engine, store)
    head = script.get_current_head()
    if versions == [head]:
        return "current", ""
    known = _known(script)
    unknown = [v for v in versions if v not in known]
    if not unknown:
        return "behind", ""
    if len(versions) > 1:
        return "incompatible", (f"it has more than one schema head ({', '.join(sorted(versions))}), "
                                "so this version can't tell what it holds")
    at = versions[0]
    rows = _record(engine, store)
    if not rows:
        return "incompatible", "and that version did not record whether an older Hubzoid keeps working on it"
    if len(rows) != 1 or rows[0][0] != at:
        return "incompatible", ("and its record of which older versions keep working names another "
                                "revision, so it does not vouch for this one")
    oldest = rows[0][1]
    if oldest not in known:
        return "incompatible", f"and it needs a Hubzoid that knows schema revision {oldest}, newer than this one ({head})"
    return "newer", ""


def state(engine: Engine, store: str) -> str:
    """Whether this version of Hubzoid can use the database's ``store``:

    * ``current``: at this version's head;
    * ``newer``: a newer Hubzoid migrated it and recorded, for that very
      revision, that this one keeps working on it;
    * ``incompatible``: a newer Hubzoid migrated it and this one may not run;
    * ``behind``: older than this version (or not versioned yet), so it still
      has to be upgraded.

    Reads only, every time (never the per-process cache). Raises when the
    database can't be read."""
    return _classify(engine, store, _script(store)[1])[0]


def current(engine: Engine, store: str) -> str | None:
    """The revision this database is at for `store`, or None if unversioned."""
    versions = _versions(engine, store)
    return versions[0] if versions else None


def head(store: str) -> str:
    return _script(store)[1].get_current_head()


def upgrade(engine: Engine, store: str) -> None:
    """Bring `store`'s tables in this database to the latest revision."""
    if store not in STORES:
        raise ValueError(f"unknown store {store!r}")
    with _lock:
        if store in _done.get(engine, set()):
            return
        cfg, script = _script(store)
        # Already current, as on most starts, or migrated by a newer Hubzoid
        # that says this one keeps working on it: no lock, no write. A process
        # that may only read the store (a sandboxed service) can still use it.
        # A revision never moves back, so a state read here cannot go stale.
        if _usable(engine, store, script):
            _done.setdefault(engine, set()).add(store)
            return
        if _remote_role():
            _check_only(current(engine, store), store)
        with _cross_process_lock(engine, store):
            # Classified again: a newer Hubzoid may have migrated it while this
            # process waited for the lock.
            if not _usable(engine, store, script):
                _run(engine, cfg, script, store)
        _done.setdefault(engine, set()).add(store)


def _usable(engine: Engine, store: str, script) -> bool:
    """True when the store can be used as it is, False when it is behind and
    must be upgraded. Raises ``SchemaError`` when a newer Hubzoid made it
    incompatible with this one."""
    found, why = _classify(engine, store, script)
    for _ in range(_SETTLE_TRIES):
        # The revision and the record are two reads: a newer Hubzoid migrating
        # between them (or, on SQLite, between its last revision and its
        # record) looks like a mismatch for a moment. Read again before
        # refusing; a database that stays that way is refused.
        if found != "incompatible":
            break
        time.sleep(_SETTLE_SECONDS)
        found, why = _classify(engine, store, script)
    if found == "current":
        return True
    if found == "behind":
        return False
    at = ", ".join(sorted(_versions(engine, store)))
    if found == "newer":
        log.warning("migrations: the %s store is at %s, newer than this Hubzoid (%s). The newer "
                    "Hubzoid recorded that a Hubzoid from %s on keeps working on it, so it is used "
                    "as it is. Finish the upgrade on every server.", store, at,
                    script.get_current_head(), recorded_compatible(engine, store))
        return True
    raise SchemaError(
        f"The {store} database is at schema revision {at}, which this version of Hubzoid does "
        f"not know. It was upgraded by a newer Hubzoid, {why}. Install that version "
        "(or restore a backup)."
    )


def _remote_role() -> bool:
    """An AgentCore runner or MCP process (``HUBZOID_ROLE``, see
    ``hubzoid.runner.role``). Read here directly so an ordinary process never
    imports the runner package."""
    import os

    return (os.environ.get("HUBZOID_ROLE") or "").strip().lower() in ("runner", "mcp")


def _check_only(at: str | None, store: str) -> None:
    """An AgentCore runner or MCP process never migrates or takes the migration
    lock: the hub service owns the schema. A database a newer Hubzoid upgraded
    is checked by ``_usable`` first, as for any process. One that is behind is
    refused: the hub service has not upgraded it yet."""
    raise SchemaError(
        f"The {store} database is at schema revision {at or 'none'}, older than this runner "
        "needs. The hub service upgrades it when it starts: deploy the hub service first, "
        "then the AgentCore runtime."
    )


def _run(engine: Engine, cfg, script, store: str) -> None:
    from alembic.runtime.environment import EnvironmentContext

    def do_upgrade(rev, context):
        return script._upgrade_revs("head", rev)

    with EnvironmentContext(cfg, script, fn=do_upgrade, destination_rev="head") as env:
        with engine.connect() as conn:
            env.configure(connection=conn, version_table=STORES[store])
            with env.begin_transaction():
                env.run_migrations()
                _record_compatible(conn, store, script)
            conn.commit()
    log.info("migrations: %s store at %s", store, current(engine, store))


def _record_compatible(conn, store: str, script) -> None:
    """Record, in the migration's own transaction (one transaction on
    PostgreSQL), which database head this is and the oldest schema head whose
    Hubzoid keeps working on it. A reader trusts the record only for the
    revision it names, so a database stamped by hand or left between two
    revisions is refused, never vouched for."""
    from sqlalchemy import text

    from .. import __version__

    table = compat_table(store)
    conn.execute(text(f"CREATE TABLE IF NOT EXISTS {table} (database_head VARCHAR(64) NOT NULL, "
                      "oldest_head VARCHAR(64) NOT NULL, written_by VARCHAR(64), written_at FLOAT)"))
    conn.execute(text(f"DELETE FROM {table}"))
    conn.execute(text(f"INSERT INTO {table} (database_head, oldest_head, written_by, written_at) "
                      "VALUES (:h, :o, :v, :t)"),
                 {"h": script.get_current_head(), "o": oldest_compatible(store, script),
                  "v": str(__version__)[:64], "t": time.time()})


def verify_columns(conn, table: str, expected: set[str]) -> None:
    """Refuse a pre-existing table whose columns don't include `expected`."""
    insp = inspect(conn)
    if not insp.has_table(table):
        return
    have = {c["name"] for c in insp.get_columns(table)}
    missing = expected - have
    if missing:
        raise SchemaError(
            f"Existing table {table} is missing columns {sorted(missing)}; it was "
            "not created by a Hubzoid version this upgrade supports."
        )
