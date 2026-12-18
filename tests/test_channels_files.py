"""A file sent in a channel message reaches the chat through the real file store.

The router's other tests stand the file store in with a mock. These use the
store the server builds, so its record's shape and the chat's attachment step
are the ones a hub runs with."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from hubzoid.channels import router
from tests.chat_helpers import ORIGIN, PEOPLE, build_app, make_hub
from tests.test_chat_operations import new_conv


@pytest.fixture
def client(tmp_path, monkeypatch):
    import dataclasses

    from hubzoid.auth import users
    from tests.chat_helpers import as_people

    hub = make_hub(tmp_path, monkeypatch)
    for key, p in list(PEOPLE.items()):
        u = users.create(hub, email=p.email, name=p.name)
        monkeypatch.setitem(PEOPLE, key, dataclasses.replace(p, id=u["id"]))
    as_people(monkeypatch)
    with TestClient(build_app()) as c:
        yield c


def _channel(fetch):
    adapter = SimpleNamespace(context=lambda *a, **k: None, fetch_file=fetch)
    return SimpleNamespace(id="slack-main", adapter=adapter)


def test_a_channel_file_is_stored_and_attached_to_the_message(client):
    chat = client.app.state.chat
    person = PEOPLE["ana"]
    actor = chat.engine.actor(person)
    cid, branch = new_conv(client, {**ORIGIN, "X-Test-User": "ana"})
    conn = _channel(lambda conn, event, ref: (ref["name"], "text/csv", b"id,qty\n1,2\n"))
    event = SimpleNamespace(text="please check this", files=[{"name": "orders.csv"}])

    parts = router._content(conn, event, person, chat, cid)

    assert parts[0] == {"type": "text", "text": "please check this"}
    assert len(parts) == 2 and parts[1]["type"] == "file"
    stored = chat.files.get(actor, parts[1]["file_id"])
    assert stored["name"] == "orders.csv" and stored["origin"] == "channel" and stored["owned"]

    # The chat engine accepts the part and attaches the file to the conversation.
    body = {"content": parts, "lane": "queue", "branch_id": branch["id"]}
    out, _plan = chat.engine.enqueue(cid, actor, body, key="channel:d1")
    assert out.status < 300, out.body
    listed = chat.files.list(actor, conversation_id=cid)["items"]
    assert [f["file_id"] for f in listed] == [parts[1]["file_id"]]


def test_a_file_that_cannot_be_stored_keeps_the_message_and_says_so(client, monkeypatch):
    chat = client.app.state.chat
    person = PEOPLE["ana"]
    cid, _ = new_conv(client, {**ORIGIN, "X-Test-User": "ana"})
    conn = _channel(lambda conn, event, ref: (ref["name"], "text/csv", b"id\n1\n"))
    event = SimpleNamespace(text="hello", files=[{"name": "orders.csv"}])

    def broken(*a, **k):
        raise RuntimeError("storage is down")

    monkeypatch.setattr(chat.files, "register_bytes", broken)
    parts = router._content(conn, event, person, chat, cid)

    # The message still goes on (no endless retry of the delivery), with a note.
    assert len(parts) == 1
    assert parts[0]["text"].startswith("hello")
    assert "orders.csv was not added: it could not be stored" in parts[0]["text"]


def test_files_the_chat_refuses_for_good_send_the_message_without_them(client, monkeypatch):
    # Codex round 5: a refusal at attach time (here, too many files for one
    # message) used to send the delivery back for another pass, downloading
    # the files again without end. The message now goes on with a note.
    from hubzoid.chat import routes as chat_routes

    monkeypatch.setattr(chat_routes, "_max_files", lambda: 1)
    chat = client.app.state.chat
    person = PEOPLE["ana"]
    actor = chat.engine.actor(person)
    cid, branch = new_conv(client, {**ORIGIN, "X-Test-User": "ana"})
    conn = _channel(lambda conn, event, ref: (ref["name"], "text/csv", b"id\n1\n"))
    event = SimpleNamespace(text="two files", files=[{"name": "a.csv"}, {"name": "b.csv"}])
    parts = router._content(conn, event, person, chat, cid)
    assert [p["type"] for p in parts] == ["text", "file", "file"]

    sent = []
    real = chat.engine.enqueue
    monkeypatch.setattr(chat.engine, "enqueue", lambda c, a, body, key: (sent.append(body), real(c, a, body, key=key))[1])
    out, _plan = router._enqueue(conn, chat.engine, cid, actor, parts, branch["id"], key="channel:d2")
    assert out.status < 300, out.body
    content = sent[-1]["content"]
    assert [p["type"] for p in content] == ["text"]
    assert content[0]["text"].startswith("two files\n\n(2 attachments not added: Attach at most 1 files")
    # The same delivery routed again replays the message, never a second copy.
    again, _ = router._enqueue(conn, chat.engine, cid, actor, parts, branch["id"], key="channel:d2")
    assert again.replayed


def test_a_passing_refusal_still_sends_the_delivery_back(client, monkeypatch):
    chat = client.app.state.chat
    person = PEOPLE["ana"]
    actor = chat.engine.actor(person)
    cid, branch = new_conv(client, {**ORIGIN, "X-Test-User": "ana"})
    parts = [{"type": "text", "text": "hi"}, {"type": "file", "file_id": "f1"}]

    def busy(*a, **k):
        from hubzoid.chat import graph
        raise graph.GraphError(429, "queue_full", "full", retry_after=5)

    monkeypatch.setattr(chat.engine, "enqueue", busy)
    with pytest.raises(Exception) as err:
        router._enqueue(SimpleNamespace(id="slack-main"), chat.engine, cid, actor, parts, branch["id"], key="k")
    assert getattr(err.value, "status", None) == 429


def test_a_delivery_routed_again_replays_what_was_queued(client):
    # Codex round 6: once a delivery's message is queued, a later pass (after
    # its bookkeeping failed) finds it by key instead of storing the files
    # again and queueing a second message, or looping on a changed body.
    chat = client.app.state.chat
    person = PEOPLE["ana"]
    actor = chat.engine.actor(person)
    cid, branch = new_conv(client, {**ORIGIN, "X-Test-User": "ana"})
    assert chat.engine.queued_by_key(cid, actor, "channel:d3") is None
    first, _ = chat.engine.enqueue(cid, actor, {"content": [{"type": "text", "text": "hi"}], "lane": "queue",
                                               "branch_id": branch["id"]}, key="channel:d3")
    again = chat.engine.queued_by_key(cid, actor, "channel:d3")
    assert again.replayed and again.body == first.body and again.status == first.status
