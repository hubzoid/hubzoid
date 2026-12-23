"""Reviewing conversations (hubzoid.review).

* Without "Review conversations" nobody reads another person's chats, and the
  refusal is logged.
* A holder lists and reads chats, read only. Each read is logged before it is
  returned, and if the log row can't be written nothing is returned.
* Temporary chats, deleted chats and people who opted out are left out.
  Secrets are masked. Tool results are never shown.
* While anyone holds it, every chat shows the notice. The owner sees and
  exports the log, and each person sees when their own chats were opened.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from hubzoid.auth import AuthUser
from hubzoid.review import service as review
from tests import chat_helpers
from tests.chat_helpers import as_people, build_app, make_hub, who
from tests.test_chat_operations import new_conv, send, wait_run

REV = "rev@example.org"


@pytest.fixture
def client(tmp_path, monkeypatch):
    hub = make_hub(tmp_path, monkeypatch)
    from hubzoid import access
    from hubzoid.learnings.store import ensure

    ensure(hub)
    gs = access.store_for(hub)
    for email in ("ana@example.org", "ben@example.org", REV, "owner@example.org"):
        gs.grant(email, hub.name, "use_hub", actor="t")
    gs.grant("owner@example.org", hub.name, "manage_access", actor="t")
    monkeypatch.setitem(chat_helpers.PEOPLE, "rev", AuthUser(id="u_rev", email=REV, name="Rev", role="user",
                                                             method="password"))
    monkeypatch.setitem(chat_helpers.PEOPLE, "owner", AuthUser(id="u_owner", email="owner@example.org",
                                                               name="Owner", role="admin", method="password"))
    as_people(monkeypatch)
    with TestClient(build_app()) as c:
        c.hub = hub
        yield c


def _chat(client, person, text):
    h = who(person)
    cid, b = new_conv(client, h)
    out = send(client, cid, text, b, h)
    wait_run(client, out["run_id"], h)
    return cid


def test_review_needs_the_permission_and_logs_every_read(client, monkeypatch):
    from hubzoid import access

    cid = _chat(client, "ana", "Our API key is sk-ant-api03-" + "a" * 40 + " and the limit is 5,000.")
    ben_cid = _chat(client, "ben", "Where is the refund policy?")
    rev, ana, owner = who("rev"), who("ana"), who("owner")

    assert client.get("/api/review/notice", headers=ana).json() == {"active": False, "text": None, "can_review": False,
                                                                   "owner": False, "admin": False}
    r = client.get("/api/review/conversations", headers=rev)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "permission_denied"
    assert [x["action"] for x in review.read_log(client.hub, viewer="", owner_only=True)] == ["refused"]

    access.store_for(client.hub).grant(REV, client.hub.name, "review_conversations", actor="owner@example.org")
    assert client.get("/api/review/notice", headers=ana).json()["text"] == review.NOTICE

    page = client.get("/api/review/conversations", headers=rev).json()
    assert {c["id"] for c in page["chats"]} == {cid, ben_cid} and page["notice"] == review.NOTICE
    found = client.get("/api/review/conversations?q=refund", headers=rev).json()["chats"]
    assert [c["id"] for c in found] == [ben_cid]
    one = client.get(f"/api/review/conversations/{cid}", headers=rev).json()
    text = " ".join(m["text"] for m in one["messages"])
    assert "5,000" in text and "sk-ant-api03-" + "a" * 40 not in text
    assert all("result" not in t for m in one["messages"] for t in m["tools"])

    log = client.get("/api/review/log", headers=owner).json()["items"]
    assert [x["action"] for x in log][:3] == ["read", "search", "list"]
    assert log[0]["reviewer"] == REV and log[0]["conversations"] == [cid] and log[0]["messages"] >= 1
    assert client.get("/api/review/log", headers=rev).status_code == 403
    mine = client.get("/api/review/my-reads", headers=ana).json()["items"]
    assert mine and mine[0]["reviewer"] == REV and mine[0]["action"] == "read"
    assert client.get("/api/review/my-reads", headers=who("ben")).json()["items"][0]["action"] == "search"
    csv = client.get("/api/review/log/export", headers=owner)
    assert csv.status_code == 200 and REV in csv.text

    # No log row, no answer.
    def broken(*a, **k):
        raise RuntimeError("log unavailable")

    monkeypatch.setattr(review, "_log", broken)
    with pytest.raises(RuntimeError):
        review.read_chat(client.hub, cid, reviewer=REV)


def test_an_admins_reads_stay_in_the_owners_log_and_out_of_who_opened_your_chats(client):
    from hubzoid import access

    gs = access.store_for(client.hub)
    gs.grant("owner@example.org", "*", "manage_access", actor="t")          # organization administrator
    for email in (REV, "owner@example.org"):
        gs.grant(email, client.hub.name, "review_conversations", actor="owner@example.org")
    cid = _chat(client, "ana", "Where is the refund policy?")
    rev, ana, owner = who("rev"), who("ana"), who("owner")

    assert client.get("/api/review/notice", headers=owner).json()["admin"] is True
    assert client.get("/api/review/notice", headers=rev).json()["admin"] is False
    assert client.get(f"/api/review/conversations/{cid}", headers=owner).status_code == 200
    assert [x["reviewer"] for x in client.get("/api/review/my-reads", headers=ana).json()["items"]] == []
    assert client.get(f"/api/review/conversations/{cid}", headers=rev).status_code == 200

    log = client.get("/api/review/log", headers=owner).json()["items"]
    assert [(x["reviewer"], x["admin"]) for x in log] == [(REV, False), ("owner@example.org", True)]
    mine = client.get("/api/review/my-reads", headers=ana).json()["items"]
    assert [x["reviewer"] for x in mine] == [REV]
    rows = client.get("/api/review/log/export", headers=owner).text.splitlines()
    assert rows[0].endswith(",admin") and rows[1].endswith(",no") and rows[2].endswith(",yes")

    # No longer an administrator: later reads are listed to the person, earlier ones stay as logged.
    gs.revoke("owner@example.org", "*", "manage_access", actor="t")
    assert client.get(f"/api/review/conversations/{cid}", headers=owner).status_code == 200
    mine = client.get("/api/review/my-reads", headers=ana).json()["items"]
    assert [x["reviewer"] for x in mine] == ["owner@example.org", REV]


def test_left_out_temporary_deleted_and_opted_out(client):
    from hubzoid import access
    from hubzoid.signals import service as signals

    access.store_for(client.hub).grant(REV, client.hub.name, "review_conversations", actor="owner@example.org")
    keep = _chat(client, "ana", "Normal chat about stock.")
    gone = _chat(client, "ana", "A chat that will be deleted.")
    assert client.delete(f"/api/conversations/{gone}", headers=who("ana")).status_code == 204
    agent = client.app.state.chat.model_label
    tmp = client.post("/api/conversations", headers=who("ana"), json={"agent": agent, "temporary": True}).json()
    tmp_id = tmp["conversation"]["id"]
    ben = _chat(client, "ben", "Ben's private chat.")
    signals.set_optout(client.hub, "u_ben", "ben@example.org", signals_off=True)
    ids = {c["id"] for c in review.list_chats(client.hub, reviewer=REV)["chats"]}
    assert ids == {keep}
    for cid in (gone, tmp_id, ben):
        with pytest.raises(review.ReviewError) as e:
            review.read_chat(client.hub, cid, reviewer=REV)
        assert e.value.status == 404


def test_a_page_of_chats_reads_the_same_for_3_or_30_chats(client):
    """Each chat's message count and first question come from one statement
    each for the whole page, not two per chat."""
    from hubzoid import access
    from hubzoid.chat import store as cstore
    from tests.api_budget import Meter

    access.store_for(client.hub).grant(REV, client.hub.name, "review_conversations", actor="owner@example.org")
    st = cstore.for_hub(client.hub)

    def chat(i):
        cid = cstore.new_id("c")
        st.create_conversation(conv_id=cid, owner_id="u_ana", owner_email="ana@example.org", hub=client.hub.name,
                               agent=client.hub.name, title=f"Chat {i}", now=1000.0 + i)
        parent = None
        for k, (role, text) in enumerate((("user", f"First question {i}"), ("assistant", "An answer"),
                                          ("user", "A second question"))):
            mid = cstore.new_id("m")
            st.insert_message(message_id=mid, conversation_id=cid, parent_id=parent, role=role,
                              content=[{"type": "text", "text": text}], text=text, now=1000.0 + i + k / 10)
            parent = mid
        st.touch(cid, now=1000.0 + i)

    def cost(n):
        for i in range(len(review.list_chats(client.hub, reviewer=REV, limit=100)["chats"]), n):
            chat(i)
        with Meter() as m:
            m.start()
            page = review.list_chats(client.hub, reviewer=REV)
            return page, m.stop()[0]

    _page, few = cost(3)
    page, many = cost(30)
    assert few == many
    assert len(page["chats"]) == review.PAGE and page["next_before"]
    newest = page["chats"][0]
    assert (newest["title"], newest["messages"], newest["preview"]) == ("Chat 29", 3, "First question 29")
