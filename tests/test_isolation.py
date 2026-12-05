"""The test harness keeps tests apart: one test's process environment and a
thread's migration never reach another test (tests/conftest.py,
tests/_alembic.py). Both used to make tests fail only in some orders."""
from __future__ import annotations

import os
import threading

from sqlalchemy import create_engine, inspect

from hubzoid import migrations
from tests._alembic import migrate_to


def test_a_hub_setting_loaded_into_the_environment(tmp_path):
    # As settings.load does for a hub's .env: straight into os.environ.
    os.environ["MODEL"] = "claude-local"
    os.environ["HZ_ISOLATION_CHECK"] = "set by the previous test"


def test_the_next_test_starts_with_the_environment_as_it_was():
    # Runs after the test above (same file, same worker, in order).
    assert "HZ_ISOLATION_CHECK" not in os.environ
    assert os.environ.get("MODEL") != "claude-local"


def test_a_migration_in_another_thread_waits_for_a_test_migration(tmp_path):
    errors: list[BaseException] = []
    stop = threading.Event()

    def other_hub():
        i = 0
        while not stop.is_set():
            i += 1
            eng = create_engine(f"sqlite:///{tmp_path / f'other{i}.db'}")
            try:
                migrations.upgrade(eng, "operational")
            except BaseException as e:  # noqa: BLE001 - reported below
                errors.append(e)
            finally:
                eng.dispose()

    thread = threading.Thread(target=other_hub, daemon=True)
    thread.start()
    try:
        for i in range(4):
            eng = create_engine(f"sqlite:///{tmp_path / f'mine{i}.db'}")
            migrate_to(eng, "op_0071")
            assert migrations.current(eng, "operational") == "op_0071"
            assert "hz_usage" in inspect(eng).get_table_names()
            eng.dispose()
    finally:
        stop.set()
        thread.join(timeout=60)
    assert not errors, errors[0]
