"""Learnings, switches, history and Memory over HTTP (hubzoid.learnings.routes).

* Only an administrator flips the six switches, in their own session, and
  every change and refusal is in the history.
* Anyone who uses the agent suggests. A reviewer decides, never with a key,
  and only with the revision and digest they saw.
* Someone who only uses the agent sees their own suggestions and approved
  learnings, never others' waiting ones, and never the history.
* Each person's Memory entries are their own.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from hubzoid.auth import AuthUser
from tests import chat_helpers
from tests.chat_helpers import as_people, build_app, make_hub, who

OWNER = "owner@example.org"
REV = "rev@example.org"
PRICE = "Orders over 10,000 need a second check."


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("HUBZOID_LEARNINGS_PUBLISH_SYNC", "1")
    hub = make_hub(tmp_path, monkeypatch)
    (hub / "knowledge").mkdir(exist_ok=True)
    (hub / "knowledge" / "pricing.md").write_text(f"---\nname: pricing\ndescription: Prices\n---\n\n# Pricing\n\n{PRICE}\n")
    from hubzoid import access

    gs = access.store_for(hub)
    for email in (OWNER, REV):
        gs.grant(email, hub.name, "use_hub", actor="t")
    gs.grant(OWNER, hub.name, "manage_access", actor="t")
    gs.grant(REV, hub.name, "review_learnings", actor="t")
    gs.grant("ana@example.org", hub.name, "suggest_learnings", actor="t")
    monkeypatch.setitem(chat_helpers.PEOPLE, "owner", AuthUser(id="u_owner", email=OWNER, name="Owner", role="admin",
                                                               method="password"))
    monkeypatch.setitem(chat_helpers.PEOPLE, "rev", AuthUser(id="u_rev", email=REV, name="Rev", role="user",
                                                             method="password"))
    as_people(monkeypatch)
    with TestClient(build_app()) as c:
        c.hub = hub
        yield c


def _suggest(client, who_, text="Orders over 5,000 need a second check."):
    return client.post("/api/learnings", headers=who_, json={"file": "knowledge/pricing.md", "replace": PRICE,
                                                             "text": text, "title": "Second check",
                                                             "why": "Finance changed it"})


def test_switches_owner_only_and_logged(client):
    owner, ana = who("owner"), who("ana")
    s = client.get("/api/learning/settings", headers=ana).json()
    vals = {x["key"]: x["on"] for x in s["switches"]}
    assert vals == {"memory": True, "learnings": True, "offers": True, "signals": True, "publishing": True,
                    "dreaming": False}
    assert s["can_change"] is False and s["database"].startswith(("SQLite", "Postgres", "postgres"))
    r = client.put("/api/learning/settings", headers=ana, json={"key": "dreaming", "on": True})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "owner_only"
    keyed = {**owner, "authorization": "Bearer hzk_test"}
    assert client.put("/api/learning/settings", headers=keyed, json={"key": "dreaming", "on": True}).status_code == 403
    ok = client.put("/api/learning/settings", headers=owner, json={"key": "offers", "on": False}).json()
    assert ok == {"key": "offers", "on": False, "before": True}
    bad = client.put("/api/learning/settings", headers=owner, json={"key": "nope", "on": True})
    assert bad.status_code == 400 and bad.json()["detail"]["code"] == "unknown_setting"
    hist = client.get("/api/learnings/history", headers=owner).json()["items"]
    actions = [h["action"] for h in hist]
    assert "setting_changed" in actions and actions.count("setting_refused") == 2
    assert client.get("/api/learnings/history", headers=ana).status_code == 403
    csv = client.get("/api/learnings/history/export", headers=owner)
    assert csv.status_code == 200 and "setting_changed" in csv.text


def test_suggest_review_and_visibility(client):
    ana, ben, rev, owner = who("ana"), who("ben"), who("rev"), who("owner")
    made = _suggest(client, ana)
    assert made.status_code == 200, made.text
    lid = made.json()["id"]
    assert made.json()["status"] == "pending"
    # Ben only uses the agent: Ana's waiting suggestion is not his to see.
    assert lid not in [x["id"] for x in client.get("/api/learnings", headers=ben).json()["items"]]
    assert client.get(f"/api/learnings/{lid}", headers=ben).status_code == 404
    mine = client.get(f"/api/learnings/{lid}", headers=ana).json()
    assert "5,000" in mine["diff"]
    # The reviewer's inbox has it.
    assert lid in [x["id"] for x in client.get("/api/learnings/inbox", headers=rev).json()["items"]
                   if x.get("type", "learning") == "learning"]
    one = client.get(f"/api/learnings/{lid}", headers=rev).json()
    # Never with a key, never by someone without review, never on a stale digest.
    keyed = {**rev, "authorization": "Bearer hzk_test"}
    r = client.post(f"/api/learnings/{lid}/decision", headers=keyed,
                    json={"decision": "approve", "revision": one["revision"], "digest": one["digest"]})
    assert r.status_code == 403
    r = client.post(f"/api/learnings/{lid}/decision", headers=ben,
                    json={"decision": "approve", "revision": one["revision"], "digest": one["digest"]})
    assert r.status_code == 403
    r = client.post(f"/api/learnings/{lid}/decision", headers=rev,
                    json={"decision": "approve", "revision": one["revision"], "digest": "sha256:wrong"})
    assert r.status_code == 409
    ok = client.post(f"/api/learnings/{lid}/decision", headers=rev,
                     json={"decision": "approve", "revision": one["revision"], "digest": one["digest"]})
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    # Approved: everyone sees it, and the agent reads the corrected text.
    assert lid in [x["id"] for x in client.get("/api/learnings", headers=ben).json()["items"]]
    from hubzoid.learnings import view

    body = view.body(client.hub, "knowledge/pricing.md", (client.hub / "knowledge/pricing.md").read_text())
    assert "5,000" in body and "10,000" not in body
    # Publishing status is for reviewers, running it for managers.
    assert client.get("/api/learnings/publish", headers=ben).status_code == 403
    assert client.get("/api/learnings/publish", headers=rev).status_code == 200
    assert client.post("/api/learnings/publish", headers=rev, json={"dry_run": True}).status_code == 403
    dry = client.post("/api/learnings/publish", headers=owner, json={"dry_run": True})
    assert dry.status_code == 200


def test_switch_off_refuses_suggestions(client):
    owner, ana = who("owner"), who("ana")
    client.put("/api/learning/settings", headers=owner, json={"key": "learnings", "on": False})
    from hubzoid.learnings import settings as sw

    sw._cache.clear()
    r = _suggest(client, ana)
    assert r.status_code in (403, 409) and r.json()["detail"]["code"] in ("learnings_off", "switched_off", "off")


def test_withdraw_own_suggestion(client):
    ana, ben = who("ana"), who("ben")
    lid = _suggest(client, ana).json()["id"]
    assert client.post(f"/api/learnings/{lid}/change", headers=ben, json={"action": "withdraw"}).status_code in (403, 404)
    r = client.post(f"/api/learnings/{lid}/change", headers=ana, json={"action": "withdraw"})
    assert r.status_code == 200 and r.json()["status"] == "withdrawn"


def test_memory_entries_are_each_persons_own(client):
    ana, ben = who("ana"), who("ben")
    a = client.post("/api/memories", headers=ana, json={"text": "I prefer tables."})
    assert a.status_code == 200, a.text
    mid = a.json()["id"]
    assert [m["text"] for m in client.get("/api/memories", headers=ana).json()["items"]] == ["I prefer tables."]
    assert client.get("/api/memories", headers=ben).json()["items"] == []
    assert client.delete(f"/api/memories/{mid}", headers=ben).status_code == 404
    assert client.patch(f"/api/memories/{mid}", headers=ben, json={"text": "x"}).status_code == 404
    ed = client.patch(f"/api/memories/{mid}", headers=ana, json={"text": "I prefer short tables."})
    assert ed.status_code == 200 and ed.json()["text"] == "I prefer short tables."
    bad = client.post("/api/memories", headers=ana, json={"text": "my key is sk-ant-api03-" + "a" * 40})
    assert bad.status_code == 400
    md = client.get("/api/memories/export", headers=ana)
    assert md.status_code == 200 and "short tables" in md.text
    assert client.delete("/api/memories", headers=ana).json()["deleted"] == 1
    assert client.get("/api/memories", headers=ana).json()["items"] == []


def test_suggesting_needs_the_grant_unless_the_hub_opens_it(client):
    """2.2.1: Suggest learnings is a grant. Ben only uses the agent, so he gets no
    Suggest button and the server refuses. ``learning.suggest: everyone`` opens it."""
    ben = who("ben")
    assert client.get("/api/learnings", headers=ben).json()["can_suggest"] is False
    r = _suggest(client, ben)
    assert r.status_code == 403
    assert "Suggest learnings" in r.json()["detail"]["message"]
    assert client.get("/api/learnings", headers=who("rev")).json()["can_suggest"] is True   # a reviewer can
    yaml = client.hub / "hubzoid.yaml"
    yaml.write_text((yaml.read_text() if yaml.exists() else "") + "\nlearning:\n  suggest: everyone\n")
    assert _suggest(client, ben).status_code == 200


def test_stop_using_from_the_page(client):
    """HUB-216: a reviewer who confirms Stop using on the page stops it at once;
    someone without review rights files a stop that waits on the same learning."""
    ana, rev = who("ana"), who("rev")
    made = _suggest(client, ana).json()
    client.post(f"/api/learnings/{made['id']}/decision", headers=rev,
                json={"decision": "approve", "revision": made["revision"], "digest": made["digest"]})
    cur = client.get(f"/api/learnings/{made['id']}", headers=rev).json()
    bind = {"revision": cur["revision"], "digest": cur["digest"]}
    asked = client.post(f"/api/learnings/{made['id']}/change", headers=ana,
                        json={"action": "retire", "now": True, **bind}).json()
    assert asked["status"] == "pending" and asked["undoes"] == made["id"] and asked["change"] == "retire"
    assert client.get(f"/api/learnings/{made['id']}", headers=rev).json()["status"] == "approved"
    client.post(f"/api/learnings/{asked['id']}/change", headers=ana, json={"action": "withdraw"})
    # Stop now names the version on screen: none, or an older one, is refused and nothing is filed.
    for stale in ({}, {"revision": cur["revision"], "digest": "0" * 64}):
        r = client.post(f"/api/learnings/{made['id']}/change", headers=rev, json={"action": "retire", "now": True, **stale})
        assert r.status_code == 409, r.text
    assert client.get(f"/api/learnings/{made['id']}", headers=rev).json()["status"] == "approved"
    done = client.post(f"/api/learnings/{made['id']}/change", headers=rev,
                       json={"action": "retire", "now": True, "why": "Prices moved to the ERP", **bind}).json()
    assert done["status"] == "approved" and done["note"] == "Prices moved to the ERP"
    assert client.get(f"/api/learnings/{made['id']}", headers=rev).json()["status"] == "retired"


def test_stop_using_now_never_stops_a_newer_version(client, monkeypatch):
    """An edit approved between the page's check and the stop: the stop is
    refused and taken back, and the learning stays in use with its new text."""
    from hubzoid.learnings import service

    ana, rev = who("ana"), who("rev")
    lid = _suggest(client, ana).json()["id"]
    _approve(client, lid)
    edit = client.post(f"/api/learnings/{lid}/change", headers=ana,
                       json={"action": "edit", "text": "Orders over 6,000 need a second check."}).json()
    cur = client.get(f"/api/learnings/{lid}", headers=rev).json()
    real = service.change

    def edited_first(hub_dir, target, **kw):
        out = real(hub_dir, target, **kw)
        if kw["action"] == "retire":
            service.decide(hub_dir, edit["id"], actor=cur["decided_by"], decision="approve")
        return out

    monkeypatch.setattr(service, "change", edited_first)
    r = client.post(f"/api/learnings/{lid}/change", headers=rev, json={
        "action": "retire", "now": True, "revision": cur["revision"], "digest": cur["digest"]})
    assert r.status_code == 409, r.text
    now = client.get(f"/api/learnings/{lid}", headers=rev).json()
    assert now["status"] == "approved" and now["new_text"] == "Orders over 6,000 need a second check."
    assert client.get("/api/learnings/inbox", headers=rev).json()["items"] == []


def _approve(client, lid):
    one = client.get(f"/api/learnings/{lid}", headers=who("rev")).json()
    r = client.post(f"/api/learnings/{lid}/decision", headers=who("rev"),
                    json={"decision": "approve", "revision": one["revision"], "digest": one["digest"]})
    assert r.status_code == 200, r.text
    return r.json()


def test_a_stopped_learning_is_not_in_use_through_an_old_edit(client):
    """An approved edit outlives the learning it edited. It never makes a
    stopped learning look in use to someone who sees only learnings in use."""
    ana, ben, rev = who("ana"), who("ben"), who("rev")
    lid = _suggest(client, ana).json()["id"]
    _approve(client, lid)
    edit = client.post(f"/api/learnings/{lid}/change", headers=ana,
                       json={"action": "edit", "text": "Orders over 6,000 need a second check."}).json()
    assert edit["target_status"] == "approved"
    _approve(client, edit["id"])
    ids = lambda h, q="": {x["id"]: x for x in client.get(f"/api/learnings{q}", headers=h).json()["items"]}  # noqa: E731
    assert set(ids(ben)) == {lid, edit["id"]}
    cur = client.get(f"/api/learnings/{lid}", headers=rev).json()
    stop = client.post(f"/api/learnings/{lid}/change", headers=rev,
                       json={"action": "retire", "now": True, "revision": cur["revision"], "digest": cur["digest"]})
    assert stop.status_code == 200, stop.text
    assert ids(ben) == {} and ids(ben, "?status=approved") == {}
    seen = ids(ana)      # hers: the learning, stopped, and her edit, which says so
    assert seen[lid]["status"] == "retired" and seen[edit["id"]]["target_status"] == "retired"
    assert client.get(f"/api/learnings/{edit['id']}", headers=ana).json()["target_status"] == "retired"
    assert client.get(f"/api/learnings/{edit['id']}", headers=ben).status_code == 404   # as in the list
    assert {lid, edit["id"], stop.json()["id"]} <= set(ids(rev))


def test_a_change_brings_its_learning_past_the_list_limit(client, monkeypatch):
    from hubzoid.learnings import service

    lid = _suggest(client, who("ana")).json()["id"]
    _approve(client, lid)
    edit = client.post(f"/api/learnings/{lid}/change", headers=who("ana"),
                       json={"action": "edit", "text": "Orders over 6,000 need a second check."}).json()
    full = service.list_
    monkeypatch.setattr(service, "list_", lambda hub, **kw: full(hub, **{**kw, "limit": 1}))
    items = client.get("/api/learnings", headers=who("rev")).json()["items"]
    assert [x["id"] for x in items] == [edit["id"], lid]


def test_a_topics_chat_needs_the_right_to_read_chats(client, monkeypatch):
    import copy

    from hubzoid import access
    from hubzoid.dreaming import service as dream

    run = {"id": 1, "state": "done", "kind": "manual", "summary": {"topics": [{"topic": "pricing", "chat": "c1"}]}}
    monkeypatch.setattr(dream, "list_runs", lambda *a: [copy.deepcopy(run)])
    monkeypatch.setattr(dream, "get_run", lambda *a: copy.deepcopy(run))
    chat = lambda r: r["summary"]["topics"][0]["chat"]  # noqa: E731
    rev = who("rev")
    assert chat(client.get("/api/dreaming/runs", headers=rev).json()["runs"][0]) is None
    assert chat(client.get("/api/dreaming/runs/1", headers=rev).json()) is None
    access.store_for(client.hub).grant(REV, client.hub.name, "review_conversations", actor="t")
    assert chat(client.get("/api/dreaming/runs", headers=rev).json()["runs"][0]) == "c1"


def test_try_it_says_a_spending_limit_in_plain_words(client, monkeypatch):
    from hubzoid import runtime
    from hubzoid.budgets import BudgetError

    lid = _suggest(client, who("ana")).json()["id"]

    def refuse(*_a, **_k):
        raise BudgetError("budget_exceeded", "This agent has reached its daily limit.", status=429)

    monkeypatch.setattr(runtime, "complete_once", refuse)
    r = client.post(f"/api/learnings/{lid}/try", headers=who("rev"), json={"question": "Who checks 5,000?"})
    assert r.status_code == 429 and r.json()["detail"]["message"] == "This agent has reached its daily limit."


def test_people_gives_full_names_to_those_who_may_see_them(client):
    from hubzoid import access

    gs = access.store_for(client.hub)
    gs.upsert_identity(email="ana@example.org", display="Ana Smith")
    gs.upsert_identity(email=REV, display="Rev Iewer")
    gs.upsert_identity(email="ben@example.org", display="ben@example.org")
    ana, rev = who("ana"), who("rev")
    asked = "ana@example.org,REV@example.org,ben@example.org,nobody@example.org,not-an-address"
    # A reviewer gets every name the organization knows; an address as its own name is no name.
    r = client.get("/api/learnings/people", headers=rev, params={"who": asked}).json()
    assert r == {"names": {"ana@example.org": "Ana Smith", REV: "Rev Iewer"}}
    # Someone who only uses the agent gets their own name, and no one else's yet.
    r = client.get("/api/learnings/people", headers=ana, params={"who": asked}).json()
    assert r == {"names": {"ana@example.org": "Ana Smith"}}
    # Once a learning of theirs is decided, they get its reviewer's name too.
    made = _suggest(client, ana).json()
    full = client.get(f"/api/learnings/{made['id']}", headers=rev).json()
    client.post(f"/api/learnings/{made['id']}/decision", headers=rev,
                json={"decision": "approve", "revision": full["revision"], "digest": full["digest"]})
    r = client.get("/api/learnings/people", headers=ana, params={"who": asked}).json()
    assert r == {"names": {"ana@example.org": "Ana Smith", REV: "Rev Iewer"}}
    assert client.get("/api/learnings/people", headers=ana).json() == {"names": {}}


def test_history_says_who_may_download_it(client):
    # A reviewer sees the history but isn't offered a download that refuses them.
    assert client.get("/api/learnings/history", headers=who("rev")).json()["can_export"] is False
    assert client.get("/api/learnings/history/export", headers=who("rev")).status_code == 403
    assert client.get("/api/learnings/history", headers=who("owner")).json()["can_export"] is True
