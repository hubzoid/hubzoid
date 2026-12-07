"""The People list reads everyone in a few queries (hubzoid/hubzoid#183).

* Parity: every row equals what the store's own per-person reads give
  (``permissions_for``, ``can``, ``is_reader``, ``_account_state``,
  ``deleted_by_console``) on a mixed fixture: blocked, unavailable, a reader,
  everyone-signed-in grants, organization-wide grants, a ``*`` permission, a
  directory-disabled account and a Console-deleted one.
* Cost: the number of queries for one page does not grow with the number of
  people or agents.
"""
from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text

import hubzoid.access as access
import hubzoid.db as db
from hubzoid.access.service import DELETED_PREFIX, PeopleSnapshot, _account_state, deleted_by_console
from hubzoid.access.store import MANAGE_ACCESS, ORG
from hubzoid.portal import PortalAdmin, build_router


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path / 'hub.db'}")
    monkeypatch.setattr(db, "engine_for", lambda *a, **k: eng)
    monkeypatch.setattr(db, "operational_engine", lambda *a, **k: eng)
    access._stores.clear()
    gs = access.store_for(tmp_path)
    gs.grant("root@x.org", ORG, MANAGE_ACCESS, actor="test")
    app = FastAPI()
    app.include_router(build_router(tmp_path, admin_resolver=lambda _r: PortalAdmin(
        subject="root@x.org", is_org_admin=True, manageable=[])))
    c = TestClient(app)
    c.headers.update({"origin": "http://testserver"})
    return c, gs, eng


def _mixed(gs, eng, hubs=("sales", "ops")):
    people = {
        "ana@x.org": dict(owui_id="u-ana"),
        "ben@x.org": dict(owui_id="u-ben"),
        "cy@x.org": dict(owui_id="u-cy"),
        "dee@x.org": dict(owui_id="u-dee", pending=True),
        "eve@x.org": dict(owui_id="u-eve"),
        "fin@x.org": dict(),
        "gus@x.org": dict(owui_id="u-gus"),
        "hal@x.org": dict(owui_id="u-hal"),
    }
    for email, kw in people.items():
        gs.upsert_identity(email=email, **kw)
    gs.grant("ana@x.org", hubs[0], "use_hub", actor="t")
    gs.grant("ana@x.org", hubs[0], "suggest_learnings", actor="t")
    gs.grant("ben@x.org", ORG, MANAGE_ACCESS, actor="t")          # organization-wide
    gs.grant("dee@x.org", hubs[0], "use_hub", actor="t")
    gs.grant("eve@x.org", hubs[0], "use_hub", actor="t")
    gs.grant("gus@x.org", hubs[1], "review_learnings", actor="t")
    with eng.begin() as conn:
        # Rows the API no longer writes but an older store may hold: "*" as a
        # permission, which the enforcer reads as every permission.
        # The same for a grant to everyone signed in (from before 1.1).
        for sub, hub, perm in (("cy@x.org", hubs[1], "*"), ("hal@x.org", hubs[0], "*"), ("*", hubs[1], "use_hub")):
            conn.execute(text("INSERT INTO hz_grants(subject, hub, permission, created) VALUES (:s, :h, :p, 0)"),
                         {"s": sub, "h": hub, "p": perm})
        gs._bump_revision(conn)                                     # noqa: SLF001
        gs._meta_set(conn, "suspended:eve@x.org", "1")             # noqa: SLF001 - an admin block
        gs._meta_set(conn, "account_unavailable:dee@x.org", "1")   # noqa: SLF001
        gs._meta_set(conn, "reader_only:gus@x.org", "1")           # noqa: SLF001 - no "everyone" grants
        gs._meta_set(conn, "suspended:ana@x.org", "0")             # noqa: SLF001 - cleared marker
        gs._meta_set(conn, DELETED_PREFIX + "fin@x.org", json.dumps("u-old"))  # noqa: SLF001 - an old account
    from hubzoid.auth.schema import users

    users.create(eng, checkfirst=True)
    with eng.begin() as conn:
        for i, (email, status) in enumerate((("cy@x.org", "disabled"), ("ana@x.org", "active"))):
            conn.execute(users.insert().values(id=f"a{i}", email=email, role="user", status=status, password_enabled=1,
                                               source="local", created_at=0, updated_at=0))
    return people


def test_snapshot_matches_the_store_person_by_person(setup):
    _client, gs, eng = setup
    _mixed(gs, eng)
    snap = PeopleSnapshot(gs)
    for person in gs.identities():
        sub = person["subject"]
        for hub in ("sales", "ops", "nowhere"):
            assert snap.permissions(sub, hub) == gs.permissions_for(sub, hub), (sub, hub)
            for perm in ("use_hub", "suggest_learnings", "review_learnings", MANAGE_ACCESS):
                assert snap.can(sub, hub, perm) == gs.can(sub, hub, perm), (sub, hub, perm)
        assert snap.can(sub, ORG, MANAGE_ACCESS) == gs.can(sub, ORG, MANAGE_ACCESS), sub
        assert snap.is_reader(sub) == gs.is_reader(sub), sub
        assert snap.state(sub, person) == _account_state(gs, sub, person), sub
        for owui in (person.get("owui_id"), "u-old", None):
            assert snap.deleted_by_console(sub, owui) == deleted_by_console(gs, sub, owui), (sub, owui)


def test_people_page_queries_stay_flat(setup):
    client, gs, eng = setup
    count = [0]

    @event.listens_for(eng, "before_cursor_execute")
    def _count(*_a, **_k):
        count[0] += 1

    def page() -> int:
        count[0] = 0
        r = client.get("/portal/api/people", params={"limit": 200})
        assert r.status_code == 200, r.text
        return count[0]

    _mixed(gs, eng)
    small = page()
    for i in range(60):
        email = f"p{i}@x.org"
        gs.upsert_identity(email=email, owui_id=f"u-{i}")
        for h in ("sales", "ops", "hr", "it", "legal"):
            gs.grant(email, h, "use_hub", actor="t")
    big = page()
    assert big <= small + 2, (small, big)


def test_people_rows_keep_their_values(setup):
    client, gs, eng = setup
    _mixed(gs, eng)
    rows = {p["subject"]: p for p in client.get("/portal/api/people", params={"limit": 200}).json()["people"]}
    assert rows["eve@x.org"]["status"] == "blocked" and rows["eve@x.org"]["suspended"] is True
    assert rows["dee@x.org"]["status"] == "pending-approval"
    assert rows["cy@x.org"]["status"] == "disabled"
    assert rows["gus@x.org"]["reader"] is True
    assert rows["ben@x.org"]["organization_admin"] is True and rows["hal@x.org"]["organization_admin"] is False
    assert "fin@x.org" in rows                     # no account id, so not the deleted one
