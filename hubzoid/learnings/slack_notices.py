"""Learnings in Slack, for a hub with a Slack connection.

* A daily digest: at most one direct message per reviewer per day, only when
  something waits for them. Each knowledge learning has Approve and Reject
  buttons. A learning about skills, sub-agents or instructions links to the
  web app, where a manager decides it.
* Approve or Reject from Slack: the click is honoured only for the linked
  account of the Slack user who clicked, only if that person can review it
  right now, and only for the exact revision and digest on the button.
* The outcome goes back to the person who suggested it, in a direct message.

Slack is a convenience: the web app's inbox is always the record, and a Slack
failure never stops a decision.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import sqlalchemy as sa

log = logging.getLogger(__name__)

ACTION = "hz_learning"
MAX_ITEMS = 5
MAX_DIFF = 2200


# -- where to send ---------------------------------------------------------------------------
def _connections(hub_dir: Path) -> list:
    try:
        from ..channels import config as config_lib

        return [c for c in config_lib.active_all(hub_dir) if c.provider == "slack" and c.enabled]
    except Exception:  # noqa: BLE001 - no channels set up
        return []


def _slack_user(hub_dir: Path, conn, email: str) -> str | None:
    """The Slack user linked to this account in this workspace, if any."""
    from ..channels import store

    team = getattr(conn.settings, "installation_team_id", "")
    for link in store.list_links(hub_dir, conn.hub, "slack"):
        if (link.get("account_email") or "").lower() == email.lower() and link.get("workspace_id") == team:
            return link["external_id"]
    return None


def _dm(conn, user_id: str, text: str, blocks: list | None = None) -> None:
    from ..channels.slack.adapter import client

    web = client(conn, writes=True)
    channel = web.conversations_open(users=user_id)["channel"]["id"]
    kwargs = {"channel": channel, "text": text[:3000]}
    if blocks:
        kwargs["blocks"] = blocks
    web.chat_postMessage(**kwargs)


def _page(hub_dir: Path, lid: int | None = None) -> str:
    try:
        from ..artifacts import public_base_url

        base = public_base_url(hub_dir)
    except Exception:  # noqa: BLE001
        base = ""
    return f"{base}/settings?section=learnings" + (f"&learning={lid}" if lid else "")


# -- blocks ----------------------------------------------------------------------------------
def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def note_name(path: str) -> str:
    """``knowledge/delivery-times.md`` reads as "Delivery times" (as in the web app)."""
    parts = [x for x in str(path or "").split("/") if x]
    base = (parts[-1] if parts else str(path or "")).removesuffix(".md")
    if base.upper() == "AGENTS":
        return "Instructions"
    if base.upper() == "SKILL" and len(parts) > 1:
        return note_name("/".join(parts[:-1]))
    words = base.replace("-", " ").replace("_", " ").strip()
    return words[:1].upper() + words[1:]


def _person(email: str | None, source: str | None = None) -> str:
    if source == "dreaming" or (email or "").startswith("hubzoid-dreaming"):
        return "Dreaming"
    return (email or "someone").split("@")[0]


def change_text(ch: dict) -> str:
    """The change in plain text, "Now:" and "After:", never a diff."""
    def quote(t: str | None) -> str:
        return "\n".join("> " + _esc(line) for line in (t or "").strip().splitlines()) or "> "

    if ch["kind"] == "add":
        return "*Adds:*\n" + quote(ch.get("new_text"))
    if ch["kind"] == "remove":
        return "*Removes:*\n" + quote(ch.get("find_text"))
    return "*Now:*\n" + quote(ch.get("find_text")) + "\n*After:*\n" + quote(ch.get("new_text"))


def blocks_for(hub_dir: Path, ch: dict) -> list[dict]:
    """One learning: what, where, who, why, the change, and the buttons."""
    diff = change_text(ch)
    shown = diff if len(diff) <= MAX_DIFF else diff[:MAX_DIFF] + "\n…"
    head = (f"*{_esc(ch['title'])}*\n{_esc(note_name(ch['path']))} · suggested by "
            f"{_esc(_person(ch.get('proposed_by'), ch.get('source')))}")
    if ch.get("why"):
        head += f"\nWhy: {_esc(ch['why'][:400])}"
    flags = ch.get("flags") or []
    if flags:
        head += "\n:warning: " + ", ".join(_esc(str((f.get("detail") or f.get("kind")) if isinstance(f, dict) else f)) for f in flags)
    out = [{"type": "section", "text": {"type": "mrkdwn", "text": head}},
           {"type": "section", "text": {"type": "mrkdwn", "text": shown}}]
    link = {"type": "button", "text": {"type": "plain_text", "text": "Open"}, "url": _page(hub_dir, ch["id"]),
            "action_id": f"{ACTION}:open:{ch['id']}"}
    if ch["level"] == "knowledge" and len(diff) <= MAX_DIFF:
        value = json.dumps({"id": ch["id"], "revision": ch["revision"], "digest": ch["digest"]})
        out.append({"type": "actions", "block_id": f"{ACTION}:{ch['id']}", "elements": [
            {"type": "button", "style": "primary", "text": {"type": "plain_text", "text": "Approve"},
             "action_id": f"{ACTION}:approve", "value": value},
            {"type": "button", "text": {"type": "plain_text", "text": "Reject"},
             "action_id": f"{ACTION}:reject", "value": value}, link]})
    else:
        why = ("A manager decides changes to skills, sub-agents and instructions in the web app."
               if ch["level"] != "knowledge" else "The whole change is too long for Slack.")
        out.append({"type": "context", "elements": [{"type": "mrkdwn", "text": why}]})
        out.append({"type": "actions", "block_id": f"{ACTION}:{ch['id']}", "elements": [link]})
    return out


# -- the digest --------------------------------------------------------------------------------
def _sent_today(hub_dir: Path, email: str) -> bool:
    from .store import ensure, hub_id, settings as kv

    key = f"digest:{email}"[:64]
    day = time.strftime("%Y-%m-%d", time.gmtime())
    with ensure(hub_dir).connect() as c:
        r = c.execute(sa.select(kv.c.value).where(kv.c.hub_id == hub_id(hub_dir), kv.c.key == key)).first()
    return bool(r and r.value == day)


def _mark_sent(hub_dir: Path, email: str) -> None:
    from .store import ensure, hub_id, now, settings as kv

    key = f"digest:{email}"[:64]
    with ensure(hub_dir).begin() as c:
        c.execute(kv.delete().where(kv.c.hub_id == hub_id(hub_dir), kv.c.key == key))
        c.execute(kv.insert().values(hub_id=hub_id(hub_dir), key=key, value=time.strftime("%Y-%m-%d", time.gmtime()),
                                     updated_by="hubzoid", updated_at=now()))


def digest(hub_dir: Path) -> int:
    """Send today's digest to each linked reviewer with something waiting.
    Returns how many messages went out."""
    from . import service, settings as switches

    if not switches.on(hub_dir, "learnings"):
        return 0
    conns = _connections(hub_dir)
    if not conns:
        return 0
    pending = service.list_(hub_dir, status="pending")
    if not pending:
        return 0
    from ..channels import store

    sent = 0
    for conn in conns:
        emails = {(lk.get("account_email") or "").lower() for lk in store.list_links(hub_dir, conn.hub, "slack")}
        for email in sorted(e for e in emails if e):
            mine = [c for c in pending if c["proposed_by"] != email and service.can_review(hub_dir, email, c["level"])]
            if not mine or _sent_today(hub_dir, email):
                continue
            user = _slack_user(hub_dir, conn, email)
            if not user:
                continue
            n = len(mine)
            waits = "1 learning waits for your review" if n == 1 else f"{n} learnings wait for your review"
            blocks = [{"type": "header", "text": {"type": "plain_text", "text": waits}}]
            for ch in mine[:MAX_ITEMS]:
                blocks.extend(blocks_for(hub_dir, ch))
                blocks.append({"type": "divider"})
            if n > MAX_ITEMS:
                blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                               "text": f"And {n - MAX_ITEMS} more in <{_page(hub_dir)}|Settings, Learnings>."}]})
            try:
                _dm(conn, user, waits, blocks[:50])
                _mark_sent(hub_dir, email)
                sent += 1
            except Exception:  # noqa: BLE001 - tomorrow's digest tries again
                log.warning("learnings: could not send the Slack digest to a reviewer", exc_info=True)
    return sent


# -- notices -----------------------------------------------------------------------------------
def new_suggestion(hub_dir: Path, ch: dict) -> None:
    """Reviewers hear about it in the daily digest, never one message per suggestion."""
    return None


def outcome(hub_dir: Path, ch: dict) -> None:
    """Tell the person who suggested it what happened."""
    who = (ch.get("proposed_by") or "").lower()
    if not who or ch.get("source") == "dreaming" or ch["status"] not in ("approved", "rejected"):
        return
    if who == (ch.get("decided_by") or "").lower():
        return
    if ch["status"] == "approved":
        text = (f"Your suggestion #{ch['id']} \"{ch['title']}\" was approved by {ch.get('decided_by')}. "
                "The agent uses it from the next answer.")
    else:
        text = (f"Your suggestion #{ch['id']} \"{ch['title']}\" was not approved by {ch.get('decided_by')}."
                + (f" Note: {ch['note']}" if ch.get("note") else ""))
    for conn in _connections(hub_dir):
        user = _slack_user(hub_dir, conn, who)
        if user:
            try:
                _dm(conn, user, text)
            except Exception:  # noqa: BLE001
                log.warning("learnings: could not tell the person the outcome in Slack", exc_info=True)
            return


# -- a click on Approve or Reject ----------------------------------------------------------------
def parse_action(payload: dict) -> dict | None:
    """The learning decision in a Slack block_actions payload, or None."""
    action = next((a for a in payload.get("actions") or [] if str(a.get("action_id") or "")
                   .startswith(ACTION + ":")), None)
    if action is None:
        return None
    kind = str(action["action_id"]).split(":", 2)[1]
    base = {"block_id": str(action.get("block_id") or ""), "action_ts": str(action.get("action_ts") or "")}
    if kind not in ("approve", "reject"):
        return {**base, "decision": ""}
    try:
        value = json.loads(action.get("value") or "{}")
        return {**base, "decision": kind, "id": int(value["id"]), "revision": int(value["revision"]),
                "digest": str(value["digest"])}
    except (ValueError, KeyError, TypeError):
        return {**base, "decision": ""}


def route(hub_dir: Path, conn, row: dict, event) -> tuple[str, None]:
    """Decide from Slack as the linked account of the person who clicked."""
    from . import service
    from ..channels import router

    data = event.data
    if not data.get("decision"):
        router._finish(hub_dir, row["id"], "ignored", "not_a_decision")
        return "ignored", None
    person, reason = router.person_for(conn, event)
    if person is None:
        _ephemeral(conn, data, "Link your Slack account to Hubzoid to decide learnings here.")
        router._finish(hub_dir, row["id"], "denied", reason)
        return "denied", None
    try:
        ch = service.decide(hub_dir, data["id"], actor=person.email, decision=data["decision"],
                            revision=data["revision"], digest=data["digest"], via="slack",
                            credential=f"slack:{event.actor.external_id}"[:40], human=True)
    except service.LearningError as exc:
        _ephemeral(conn, data, f"Nothing was decided: {exc.message}")
        router._finish(hub_dir, row["id"], "denied", exc.code)
        return "denied", None
    word = "Approved" if ch["status"] == "approved" else "Rejected"
    _update(conn, data, f"{word} #{ch['id']} \"{ch['title']}\" by {person.email}.")
    router._finish(hub_dir, row["id"], "done", None)
    return "done", None


def _ephemeral(conn, data: dict, message: str) -> None:
    from ..channels.slack.adapter import client

    try:
        client(conn, writes=True).chat_postEphemeral(channel=data["channel"], user=data["user"], text=message)
    except Exception:  # noqa: BLE001
        log.info("learnings: could not answer the click privately", exc_info=True)


def _update(conn, data: dict, line: str) -> None:
    """Replace the clicked learning's buttons with what happened."""
    from ..channels.slack.adapter import client

    blocks = data.get("blocks") or []
    block_id = data.get("block_id") or ""
    idx = next((i for i, b in enumerate(blocks) if b.get("block_id") == block_id), None)
    out = list(blocks)
    note = {"type": "context", "elements": [{"type": "mrkdwn", "text": line}]}
    if idx is None:
        out.append(note)
    else:
        out[idx] = note
    try:
        client(conn, writes=True).chat_update(channel=data["channel"], ts=data["message_ts"], text=line,
                                              blocks=out[:50])
    except Exception:  # noqa: BLE001
        _ephemeral(conn, data, line)
