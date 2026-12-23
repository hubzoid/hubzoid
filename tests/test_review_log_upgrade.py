"""Migration op_0101 on a store that 2.2.6 wrote: chat reads logged before it
stay listed to the person whose chats were read, and a writer that doesn't
know the new column (2.2.6, still running during a deploy) keeps logging."""
from __future__ import annotations

import json
import time

import pytest
from sqlalchemy import create_engine, inspect, text

from hubzoid import migrations
from hubzoid.review import service as review
from tests._alembic import migrate_to


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.slow)])
def store(request, tmp_path, monkeypatch):
    for key in ("DATABASE_URL", "HUBZOID_OPERATIONAL_DB", "HUBZOID_DEPLOYMENT_FILE", "HUBZOID_DATA_DIR"):
        monkeypatch.delenv(key, raising=False)
    if request.param == "postgres":
        url = request.getfixturevalue("fresh_postgres_url")
    else:
        url = f"sqlite:///{tmp_path / 'ops.db'}"
    monkeypatch.setenv("HUBZOID_OPERATIONAL_DB", url)
    hub = tmp_path / "sales"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("---\nname: Sales\n---\nHelp.\n")
    engine = create_engine(url)
    migrate_to(engine, "op_0100")  # as 2.2.6 left it
    yield hub, engine
    engine.dispose()


def _old_read(engine, reviewer: str, owner: str, conversation: str) -> None:
    """A read logged the way 2.2.6 writes it: no reviewer_admin column named."""
    with engine.begin() as c:
        c.execute(text(
            "INSERT INTO hz_review_log (hub_id, at, reviewer, via, action, conversation_ids_json, "
            "owner_ids_json, message_count) VALUES ('sales', :at, :r, 'app', 'read', :c, :o, 2)"),
            {"at": time.time(), "r": reviewer, "c": json.dumps([conversation]), "o": json.dumps([owner])})


def test_reads_logged_before_the_upgrade_stay_listed(store):
    hub, engine = store
    _old_read(engine, "owner@example.org", "u_ana", "c1")  # an administrator, before 2.2.7
    assert "reviewer_admin" not in {c["name"] for c in inspect(engine).get_columns("hz_review_log")}

    migrations.upgrade(engine, "operational")
    assert migrations.current(engine, "operational") == migrations.head("operational")
    assert "reviewer_admin" in {c["name"] for c in inspect(engine).get_columns("hz_review_log")}

    log = review.read_log(hub, viewer="", owner_only=True)
    assert [(r["reviewer"], r["admin"]) for r in log] == [("owner@example.org", False)]
    assert [r["reviewer"] for r in review.my_reads(hub, "u_ana")] == ["owner@example.org"]
    assert review.export_log(hub).splitlines()[1].endswith(",no")


def test_an_older_writer_keeps_logging_after_the_upgrade(store):
    hub, engine = store
    migrations.upgrade(engine, "operational")
    _old_read(engine, "rev@example.org", "u_ben", "c2")  # 2.2.6 still running during the deploy
    rows = review.read_log(hub, viewer="", owner_only=True)
    assert [(r["reviewer"], r["admin"]) for r in rows] == [("rev@example.org", False)]
    assert [r["reviewer"] for r in review.my_reads(hub, "u_ben")] == ["rev@example.org"]
