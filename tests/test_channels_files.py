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
