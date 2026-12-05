"""Where each chat message came from.

One row per user message (``hz_message_origin``): who wrote it, by which way in,
whether the text is the person's own words (``own_words``), whether outside
content had entered it (``outside``: a file, a tool result, thread history a
channel merged in) and whether it was said in a shared channel (``shared``).

Old messages have no row and read as unknown. Text supplied through MCP is
unknown too: an assistant passes it on, and nothing proves who typed it. Only a
team member's own words let the local owner rule approve in the turn, or count
as an incident for Dreaming.
"""
from __future__ import annotations

import logging
from pathlib import Path

import sqlalchemy as sa

from .store import ensure, hub_id, message_origin, now

log = logging.getLogger(__name__)


def record(hub_dir: Path, message_id: str, *, conversation_id: str | None, author: str | None, via: str,
           own_words: bool, outside: bool, shared: bool = False, replace: bool = False) -> None:
    if not message_id:
        return
    try:
        with ensure(hub_dir).begin() as c:
            have = c.execute(sa.select(message_origin.c.message_id)
                             .where(message_origin.c.message_id == message_id)).first()
            if have is not None:
                if not replace:
                    return
                c.execute(message_origin.delete().where(message_origin.c.message_id == message_id))
            c.execute(message_origin.insert().values(
                message_id=message_id, hub_id=hub_id(hub_dir), conversation_id=conversation_id,
                author=(author or "")[:320] or None, via=via[:24], own_words=1 if own_words else 0,
                outside=1 if outside else 0, shared=1 if shared else 0, at=now()))
    except Exception:  # noqa: BLE001 - a missing origin reads as unknown, never blocks a reply
        log.warning("origin: could not record message %s", message_id, exc_info=True)


def get(hub_dir: Path, message_id: str | None) -> dict | None:
    if not message_id:
        return None
    try:
        with ensure(hub_dir).connect() as c:
            r = c.execute(sa.select(message_origin).where(message_origin.c.message_id == message_id)).first()
    except Exception:  # noqa: BLE001
        return None
    return dict(r._mapping) if r is not None else None


def label(row: dict | None) -> str:
    """own_words | context | outside | unknown."""
    if row is None:
        return "unknown"
    if row.get("outside"):
        return "outside"
    if not row.get("own_words"):
        return "context"
    return "own_words"


def conversation_shared(hub_dir: Path, conversation_id: str | None) -> bool:
    """Any message of this conversation came from a shared channel."""
    if not conversation_id:
        return False
    try:
        with ensure(hub_dir).connect() as c:
            r = c.execute(sa.select(message_origin.c.message_id).where(
                message_origin.c.conversation_id == conversation_id, message_origin.c.shared == 1).limit(1)).first()
    except Exception:  # noqa: BLE001 - unknown: treat as shared, so Memory stays private
        return True
    return r is not None


def record_latest_user(hub_dir: Path, conversation_id: str, *, author: str, via: str, own_words: bool,
                       outside: bool, shared: bool) -> None:
    """A channel delivery: the newest user message of the conversation is the one
    just enqueued (the router holds the thread's claim)."""
    try:
        from ..chat.store import messages

        with ensure(hub_dir).connect() as c:
            r = c.execute(sa.select(messages.c.id).where(messages.c.conversation_id == conversation_id,
                                                         messages.c.role == "user")
                          .order_by(messages.c.created_at.desc()).limit(1)).first()
    except Exception:  # noqa: BLE001
        log.warning("origin: could not find the channel message in %s", conversation_id, exc_info=True)
        return
    if r is not None:
        record(hub_dir, r.id, conversation_id=conversation_id, author=author, via=via, own_words=own_words,
               outside=outside, shared=shared, replace=True)


def is_shared_event(event) -> bool:
    """A channel event in a shared place (a Slack channel, a group), not a direct message."""
    data = getattr(event, "data", None) or {}
    ctype = str(data.get("channel_type") or data.get("chat_type") or "").lower()
    if ctype in ("im", "dm", "direct", "private"):
        return False
    if ctype:
        return True
    coords = getattr(getattr(event, "origin", None), "coordinates", None) or {}
    channel = str(coords.get("channel") or "")
    if channel.startswith("D"):
        return False
    return getattr(getattr(event, "origin", None), "provider", "") in ("slack", "teams", "telegram", "discord") \
        and bool(channel)
