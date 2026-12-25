"""Two edges on one PostgreSQL deployment, as during a deploy that starts the
new edge before stopping the old one: one edge at a time records a hub's
engine alerts, a lost lock connection can never write, and the other edge
takes over. Starts a local PostgreSQL, so it is marked slow."""
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy import exc as sa_exc

from hubzoid import access
from hubzoid.workflows import events, monitor

pytestmark = pytest.mark.slow


class _Store:
    def runtime_health(self, _):
        return {"enabled": True}


@pytest.fixture
def pg_hub(tmp_path, monkeypatch, fresh_postgres_url):
    for key in ("DATABASE_URL", "HUBZOID_DBOS_DB", "HUBZOID_DEPLOYMENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HUBZOID_OPERATIONAL_DB", fresh_postgres_url)
    hub = tmp_path / "desk"
    (hub / "workflows").mkdir(parents=True)
    (hub / "AGENTS.md").write_text("---\nname: Desk\nmodel: claude-local\n---\nA desk.\n")
    (hub / "workflows" / "settings.yaml").write_text("alerts:\n  to:\n    - webhook: TEST_ALERT_URL\n")
    monkeypatch.setattr(access, "store_for", lambda _: _Store())
    assert events._engine(hub).dialect.name == "postgresql"
    return hub


def _kinds(hub):
    with events._engine(hub).connect() as conn:
        return sorted(r[0] for r in conn.execute(text("SELECT kind FROM hz_workflow_alerts")))


def _kill(hub, owner: monitor.Alerts) -> None:
    """End an edge's lock connection from the server side, as when its task
    vanished and the database noticed."""
    conn = next(iter(owner._conns.values()))
    pid = conn.execute(text("SELECT pg_backend_pid()")).scalar()
    conn.commit()
    admin = create_engine(events._engine(hub).url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        assert c.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid}).scalar()
    admin.dispose()


def test_one_edge_records_and_the_other_takes_over_at_a_clean_stop(pg_hub):
    old, new = monitor.Alerts(), monitor.Alerts()
    try:
        assert old.transition(pg_hub, False) == "engine_stale"
        # The new edge sees the same outage, and records nothing: not its hub.
        for _ in range(3):
            assert new.transition(pg_hub, False) is None
        assert old.owns(pg_hub) and not new.owns(pg_hub)
        old.release()                            # the old edge stops
        assert new.transition(pg_hub, True) == "engine_recovered"
        assert new.owns(pg_hub)
        assert _kinds(pg_hub) == ["engine_recovered", "engine_stale"]
    finally:
        old.release()
        new.release()


def test_an_edge_that_takes_over_looks_again_before_it_records(pg_hub):
    """The new edge saw the outage, then waited for the lock. Meanwhile the
    engine recovered and the old edge recorded that and stopped. What the new
    edge saw is older than that record: it looks again, and records nothing."""
    old, new = monitor.Alerts(), monitor.Alerts()
    try:
        assert old.transition(pg_hub, False) == "engine_stale"
        assert new.transition(pg_hub, False, again=lambda _: False) is None     # not its hub
        assert old.transition(pg_hub, True) == "engine_recovered"
        old.release()
        assert new.transition(pg_hub, False, again=lambda _: True) is None
        assert new.owns(pg_hub)
        assert _kinds(pg_hub) == ["engine_recovered", "engine_stale"]
        # Its own hub now: what it sees is recorded as it sees it.
        assert new.transition(pg_hub, False, again=lambda _: True) == "engine_stale"
    finally:
        old.release()
        new.release()


def test_two_versions_that_disagree_never_take_turns(pg_hub):
    """One judges the engine stale, the other healthy: only the owner speaks."""
    stale_one, healthy_one = monitor.Alerts(), monitor.Alerts()
    try:
        for _ in range(4):
            stale_one.transition(pg_hub, False)
            healthy_one.transition(pg_hub, True)
        assert _kinds(pg_hub) == ["engine_stale"]
    finally:
        stale_one.release()
        healthy_one.release()


def test_an_edge_whose_lock_connection_died_never_writes_again(pg_hub):
    """The old edge read the engine as stale and paused (a long GC, a frozen
    task) before writing; meanwhile its connection ended and the new edge took
    over and recorded. When it resumes, its write fails: one alert."""
    old, new = monitor.Alerts(), monitor.Alerts()
    try:
        assert old.transition(pg_hub, True) is None          # owns the hub, nothing to say
        _kill(pg_hub, old)
        assert new.transition(pg_hub, False) == "engine_stale"
        with pytest.raises(sa_exc.DBAPIError):
            old.transition(pg_hub, False)
        assert not old.owns(pg_hub)
        # On its next pass it connects afresh and finds the hub taken.
        assert old.transition(pg_hub, False) is None
        assert _kinds(pg_hub) == ["engine_stale"]
    finally:
        old.release()
        new.release()


def test_a_marker_left_by_an_older_release_is_read_as_no_outage(pg_hub):
    with events._engine(pg_hub).begin() as conn:
        conn.execute(text("INSERT INTO hz_workflow_kv (hub, workflow, owner, k, v) VALUES (:h,:w,'',:k,'null')"),
                     {"h": pg_hub.name, "w": monitor.OBSERVER, "k": monitor.MARKER})
    edge = monitor.Alerts()
    try:
        assert edge.transition(pg_hub, False) == "engine_stale"
        assert edge.transition(pg_hub, True) == "engine_recovered"
        assert edge.transition(pg_hub, False) == "engine_stale"
        assert _kinds(pg_hub) == ["engine_recovered", "engine_stale", "engine_stale"]
    finally:
        edge.release()


def _poison(owner: monitor.Alerts) -> None:
    """A database error that does not end the connection (a cancelled
    statement, a timeout) leaves its transaction aborted on the server."""
    conn = next(iter(owner._conns.values()))
    with pytest.raises(sa_exc.DBAPIError):
        conn.execute(text("SELECT 1/0"))
    assert not conn.invalidated


def test_a_database_error_on_the_lock_connection_does_not_stop_alerts(pg_hub):
    """The lock connection hits an error that leaves it open. The edge must
    not keep the hub (and stay silent) until a restart: it drops that
    connection and, on its next pass, records again."""
    edge = monitor.Alerts()
    try:
        assert edge.transition(pg_hub, True) is None          # owns the hub
        _poison(edge)
        try:
            edge.transition(pg_hub, False)
        except Exception:  # noqa: BLE001 - this pass may fail; the next must not
            pass
        assert edge.transition(pg_hub, False, again=lambda _: False) == "engine_stale"
        assert edge.transition(pg_hub, True) == "engine_recovered"
        assert _kinds(pg_hub) == ["engine_recovered", "engine_stale"]
    finally:
        edge.release()


def test_an_error_while_taking_a_hub_does_not_keep_the_others_silent(pg_hub, monkeypatch):
    """Taking a second hub fails with a database error on the shared lock
    connection: the hub it already owned still gets its alerts."""
    edge = monitor.Alerts()
    try:
        assert edge.transition(pg_hub, True) is None
        real = monitor._lock_key
        conn = next(iter(edge._conns.values()))

        def failing(hub):
            if hub == "other":
                with pytest.raises(sa_exc.DBAPIError):
                    conn.execute(text("SELECT 1/0"))
                conn.execute(text("SELECT 1"))                 # raises: transaction aborted
            return real(hub)

        monkeypatch.setattr(monitor, "_lock_key", failing)
        other = pg_hub.parent / "other"
        other.mkdir()
        with pytest.raises(Exception):
            edge._claim(events._engine(pg_hub), edge._key(events._engine(pg_hub)), "other")
        monkeypatch.setattr(monitor, "_lock_key", real)
        try:
            edge.transition(pg_hub, False)
        except Exception:  # noqa: BLE001
            pass
        assert edge.transition(pg_hub, False, again=lambda _: False) == "engine_stale"
    finally:
        edge.release()
