"""Learnings in Slack with a fake Slack: the daily digest reaches a linked
reviewer once a day, Approve works only for that reviewer's own linked account
and the exact version on the button, and the person who suggested it hears
the outcome. Real admission and router, nothing sent to Slack."""
from __future__ import annotations

import json
import time
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from hubzoid.learnings import service as ls, slack_notices
from tests.chat_helpers import build_app
from tests.test_channels_slack import SIGNING
from tests.test_feedback_channels import Slack, slack_hub, wait_for, webhook  # noqa: F401

PRICE = "Orders over 10,000 need a second check."


class DmSlack(Slack):
    def conversations_open(self, users):
        return {"ok": True, "channel": {"id": "D" + users[1:]}}

    updates: list = []

    def chat_update(self, **kw):
        self.updates.append(kw)
        return {"ok": True}


@pytest.fixture
def slack_web(monkeypatch):
    from hubzoid.channels.slack import adapter as slack

    fake = DmSlack()
    fake.updates = []
    monkeypatch.setattr(slack, "client", lambda conn, writes=False: fake)
    return fake


def click(post: dict, decision: str, user: str, value: str | None = None):
    actions = next(b for b in post["blocks"] if b["type"] == "actions" and len(b["elements"]) == 3)
    button = next(e for e in actions["elements"] if e["action_id"].endswith(decision))
    payload = {"type": "block_actions", "api_app_id": "A0APP", "team": {"id": "T0TEAM"}, "trigger_id": f"trig-{time.time_ns()}",
               "user": {"id": user, "team_id": "T0TEAM"}, "channel": {"id": post["channel"]},
               "container": {"type": "message", "message_ts": post["ts"], "channel_id": post["channel"]},
               "message": {"ts": post["ts"], "blocks": post["blocks"]},
               "actions": [{"type": "button", "action_id": button["action_id"], "block_id": actions["block_id"],
                            "value": value or button["value"], "action_ts": str(time.time())}]}
    raw = urlencode({"payload": json.dumps(payload)}).encode()
    from slack_sdk.signature import SignatureVerifier

    ts = str(int(time.time()))
    return raw, {"x-slack-request-timestamp": ts, "content-type": "application/x-www-form-urlencoded",
                 "x-slack-signature": SignatureVerifier(SIGNING).generate_signature(timestamp=ts, body=raw)}


@pytest.mark.slow
def test_digest_approve_from_slack_and_outcome(slack_web, slack_hub, monkeypatch):  # noqa: F811
    web = slack_web
    hub = slack_hub
    monkeypatch.setenv("HUBZOID_LEARNINGS_PUBLISH_SYNC", "1")
    (hub / "knowledge").mkdir(exist_ok=True)
    (hub / "knowledge" / "pricing.md").write_text(f"---\nname: pricing\ndescription: P\n---\n\n{PRICE}\n")
    from hubzoid.access import store_for

    store_for(hub).grant("ben@example.org", hub.name, "review_learnings", actor="t")
    store_for(hub).grant("ana@example.org", hub.name, "suggest_learnings", actor="t")
    ch = ls.suggest(hub, actor="ana@example.org", via="chat", path="knowledge/pricing.md", kind="correct",
                    title="Second check", find_text=PRICE, new_text="Orders over 5,000 need a second check.",
                    origin="own_words")
    assert slack_notices.digest(hub) == 1                      # Ben only: Ana suggested it
    assert slack_notices.digest(hub) == 0                      # once a day
    [dm] = [p for p in web.posts if p["channel"] == "D0BEN"]
    assert "1 learning wait" in dm["blocks"][0]["text"]["text"] and "5,000" in json.dumps(dm["blocks"])

    with TestClient(build_app()) as client:
        # Ana has no right to review: her click (in her own DM) decides nothing.
        mine = {**dm, "channel": "D0ANA"}
        raw, headers = click(mine, "approve", "U0ANA")
        assert webhook(client, hub, raw, headers).status_code == 200
        wait_for(lambda: web.ephemeral)
        assert ls.get(hub, ch["id"])["status"] == "pending"
        # A button for an older version decides nothing.
        stale = json.dumps({"id": ch["id"], "revision": ch["revision"], "digest": "sha256:old"})
        raw, headers = click(dm, "approve", "U0BEN", value=stale)
        webhook(client, hub, raw, headers)
        wait_for(lambda: len(web.ephemeral) >= 2)
        assert "Nothing was decided" in web.ephemeral[-1]["text"]
        assert ls.get(hub, ch["id"])["status"] == "pending"
        # Ben approves: decided as Ben, the message shows it, Ana hears back.
        raw, headers = click(dm, "approve", "U0BEN")
        webhook(client, hub, raw, headers)
        done = wait_for(lambda: ls.get(hub, ch["id"])["status"] == "approved" and ls.get(hub, ch["id"]))
        assert done["decided_by"] == "ben@example.org"
        # The status is saved before the Slack message is updated: wait for the update too.
        wait_for(lambda: any("Approved #" in u["text"] for u in web.updates))
        told = wait_for(lambda: [p for p in web.posts if p["channel"] == "D0ANA"])
        assert "was approved by ben@example.org" in told[0]["text"]
    from hubzoid.learnings import log as activity

    approved = [h for h in activity.history(hub, kind="learning") if h["action"] == "approved"]
    assert approved and approved[0]["via"] == "slack"
