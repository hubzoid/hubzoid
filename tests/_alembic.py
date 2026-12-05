"""Bring a store to one revision, as an older database is, for tests of a
later migration.

Alembic keeps its running migration in process-wide proxies (`alembic.op`,
`alembic.context`), so two migrations at once in one process mix their steps:
a thread left by an earlier test that migrates its own database could run its
CREATE TABLE on this one ("table hz_usage already exists"). This holds the
same lock as `hubzoid.migrations.upgrade`, so they take turns.
"""
from __future__ import annotations

from sqlalchemy.engine import Engine

from hubzoid import migrations


def migrate_to(engine: Engine, revision: str, store: str = "operational") -> None:
    # Alembic's modules are first imported under the lock too, as upgrade() does.
    with migrations._lock:
        from alembic.runtime.environment import EnvironmentContext

        cfg, script = migrations._script(store)
        with EnvironmentContext(cfg, script, fn=lambda rev, ctx: script._upgrade_revs(revision, rev),
                                destination_rev=revision) as env:
            with engine.connect() as conn:
                env.configure(connection=conn, version_table=migrations.STORES[store])
                with env.begin_transaction():
                    env.run_migrations()
                conn.commit()
