"""Two copies of one hub on PostgreSQL, as during a deploy that starts the new
copy before stopping the old one: one Dreaming run starts, and only an
abandoned publish attempt is taken over, by one copy. Starts a local
PostgreSQL, so it is marked slow."""
from __future__ import annotations

import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

pytestmark = pytest.mark.slow


@pytest.fixture
def pg_hub(tmp_path, monkeypatch, fresh_postgres_url):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("HUBZOID_OPERATIONAL_DB", fresh_postgres_url)
    monkeypatch.setenv("HUBZOID_LEARNINGS_PUBLISH_SYNC", "1")
    hub = tmp_path / "pghub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("---\nname: Desk\nmodel: claude-local\n---\nA desk.\n")
    from hubzoid import migrations
    from hubzoid.db import operational_engine

    eng = operational_engine(hub)
    assert eng.dialect.name == "postgresql"
    migrations.upgrade(eng, "operational")
    return hub


def test_two_copies_start_one_dreaming_run(pg_hub):
    from hubzoid.dreaming import service as dream

    gate = threading.Barrier(2)

    def start(_):
        gate.wait(10)
        try:
            return dream.start(pg_hub, requested_by="owner@example.org")
        except dream.DreamError as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        out = list(pool.map(start, range(2)))
    assert out.count("busy") == 1, out
    assert len(dream.list_runs(pg_hub)) == 1


def test_only_an_abandoned_publish_attempt_is_taken_and_by_one_copy(pg_hub):
    from hubzoid.learnings import publisher
    from hubzoid.learnings.store import ensure, hub_id, now, publishes

    # A Git folder, so the follow-up is a real attempt (a hub with no Git
    # folder keeps learnings in the agent and records no attempt at all).
    subprocess.run(["git", "init", "-q", str(pg_hub)], check=True)

    def running(started):
        with ensure(pg_hub).begin() as c:
            return c.execute(publishes.insert().values(hub_id=hub_id(pg_hub), state="running", created_at=now(),
                                                       started_at=started)).inserted_primary_key[0]

    live = running(now() - 30)
    gone = running(now() - publisher.ABANDONED_AFTER - 30)
    gate = threading.Barrier(2)

    def recover(_):
        gate.wait(10)
        publisher.recover(pg_hub)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(recover, range(2)))
    by_id = {a["id"]: a for a in publisher.attempts(pg_hub)}
    assert by_id[live]["state"] == "running"
    assert by_id[gone]["state"] == "failed" and "Interrupted" in by_id[gone]["problem"]
    # Taken once: one follow-up attempt was queued and ran (nothing approved to publish).
    assert sorted(a["state"] for a in by_id.values()) == ["failed", "nothing", "running"], by_id
