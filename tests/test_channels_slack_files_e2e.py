"""A Slack message with an image, end to end on a real hub: the signed Slack
event is admitted, the Slack adapter downloads the image over HTTP from a
local Slack double, the router stores it in the server's file store, and the
chat engine saves the message with the image attached."""
from __future__ import annotations

import http.server
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from hubzoid.auth import users
from hubzoid.channels import config, links, router, store
from hubzoid.channels.slack import adapter as slack
from tests.chat_helpers import build_app, make_hub
from tests.test_channels_slack import BOT, SIGNING, FakeWeb, event, receive

PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7\x35\x81\x84\x00\x00\x00\x00IEND\xaeB`\x82")


@pytest.fixture
def slack_files():
    """A local stand-in for files.slack.com that checks the bot token."""
    seen: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append(self.headers.get("Authorization", ""))
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(PNG)))
            self.end_headers()
            self.wfile.write(PNG)

        def log_message(self, *a):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", seen
    server.shutdown()


@pytest.fixture
def hub(tmp_path, monkeypatch, slack_files):
    from hubzoid.access import store_for
    from hubzoid.capabilities import channel_permission

    base, _ = slack_files
    hub = make_hub(tmp_path, monkeypatch)
    monkeypatch.setenv("SLACK_TEST_SIGNING", SIGNING)
    monkeypatch.setenv("SLACK_TEST_BOT", BOT)
    monkeypatch.setenv("HUBZOID_SLACK_API_URL", base)
    users.create(hub, email="ana@example.org", name="Ana Example")
    v = config.load_text(hub, config.render({"version": 1, "id": "slack-main", "provider": "slack", "enabled": True,
                                             "agent": "main", "provider_config": {
                                                 "transport": "http", "installation_team_id": "T0TEAM",
                                                 "app_id": "A0APP", "bot_token_ref": "env:SLACK_TEST_BOT",
                                                 "signing_secret_ref": "env:SLACK_TEST_SIGNING",
                                                 "allowed_channel_ids": ["C0OPS"]}}))
    assert v.valid, v.errors
    config.apply(hub, v.data, expected_revision="absent", actor="test")
    conn = config.active(hub, "slack-main")
    store_for(hub).grant("ana@example.org", hub.name, channel_permission(conn.id), actor="test")
    links.link(conn, external_id="U0ANA", account="ana@example.org", actor="test", workspace_id="T0TEAM")

    web = FakeWeb()
    web.files_info = lambda file: {"ok": True, "file": {
        "id": file, "name": "screenshot.png", "mimetype": "image/png", "size": len(PNG),
        "url_private_download": f"{base}/files-pri/T0TEAM-{file}/download/screenshot.png"}}
    monkeypatch.setattr(slack, "client", lambda conn, writes=False: web)
    return hub, conn


def _wait(hub_dir, did, status, seconds=20.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        row = store.get_delivery(hub_dir, did)
        if row["status"] == status:
            return row
        time.sleep(0.1)
    return store.get_delivery(hub_dir, did)


def test_a_slack_message_with_an_image_reaches_the_conversation(hub, slack_files):
    """The server's own routing loop takes the delivery, as on a running hub."""
    hub_dir, conn = hub
    _, seen = slack_files
    body = event(text="<@UBOT> what is wrong in this screenshot?",
                 files=[{"id": "F0IMG", "name": "screenshot.png", "mimetype": "image/png"}])
    with TestClient(build_app()) as client:
        chat = client.app.state.chat
        did = receive(conn, body).events[0]["id"]
        router.kick()

        done = _wait(hub_dir, did, "routed")
        assert done["status"] == "routed", done
        assert seen == [f"Bearer {BOT}"]           # downloaded once, with the bot token
        cid = done["route_json"]["conversation_id"]

        ana = users.find_by_email(hub_dir, "ana@example.org")
        actor = chat.engine.actor(SimpleNamespace(id=ana["id"], email="ana@example.org", name=""))
        attached = chat.files.list(actor, conversation_id=cid)["items"]
        assert [(f["name"], f["mime_type"], f["origin"]) for f in attached] == \
            [("screenshot.png", "image/png", "channel")]
        _, data = chat.files.content(actor, attached[0]["file_id"])
        assert data == PNG

        # Routed once: later passes of the loop download nothing again.
        router.kick()
        time.sleep(2 * router.TICK_SECONDS)
        assert len(seen) == 1
