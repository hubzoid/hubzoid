"""Offers: one line in the chat when something is worth keeping.

The agent proposes the exact text and where it goes. The person sees it on a
card and taps once. The tap is tied to that exact text (its digest), to the
person the offer was made to and to the message. No extra model call.

What one tap does depends on who taps:
* for me (Memory): saved to the person's own memory;
* for everyone (a learning): a reviewer's tap approves it at once (they are
  present and decide on the exact text shown); anyone else's tap suggests it,
  and a reviewer decides.

No offer is made in a scheduled run, to a person who muted offers, while the
Offers switch is off, or beyond the hub's limit per chat.
"""
from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

import sqlalchemy as sa

from ..learnings import log as activity
from ..learnings.store import ensure, hub_id, now, offers

log = logging.getLogger(__name__)

MOMENTS = ("correction", "preference", "new_fact", "repeated", "gap")


class OfferError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_offer", status: int = 400):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


def _digest(d: dict) -> str:
    raw = json.dumps({k: d.get(k) for k in ("target", "path", "kind", "find_text", "new_text")}, sort_keys=True)
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def why_not(hub_dir: Path, *, account_id: str | None, conversation_id: str | None, present: bool) -> str | None:
    """Why no offer may be made now, or None."""
    from ..learnings import settings as switches
    from . import service

    if not present:
        return "nobody is in the chat"
    if not switches.on(hub_dir, "offers"):
        return "offers are off"
    if account_id and service.optout(hub_dir, account_id)["offers"]:
        return "this person turned offers off"
    limit = switches.limits(hub_dir).offers_per_chat
    if conversation_id and limit is not None:
        with ensure(hub_dir).connect() as c:
            n = c.execute(sa.select(sa.func.count()).where(offers.c.hub_id == hub_id(hub_dir),
                                                           offers.c.conversation_id == conversation_id)).scalar()
        if int(n or 0) >= limit:
            return f"this chat already had {limit} offers"
    return None


def make(hub_dir: Path, *, account_id: str, email: str, conversation_id: str | None, message_id: str | None,
         moment: str, target: str, text: str, path: str | None = None, find_text: str | None = None,
         why: str | None = None, origin: str = "context") -> dict:
    """Record an offer the person can accept with one tap. Checks the text the
    same way a suggestion or a memory is checked, before it is shown."""
    from ..learnings import checks

    if moment not in MOMENTS:
        raise OfferError(f"Unknown offer type {moment!r}.")
    if target not in ("me", "everyone"):
        raise OfferError("Choose \"me\" or \"everyone\".")
    from ..learnings import settings as switches

    # Nothing to offer when the tap could not save it.
    if target == "me" and not switches.on(hub_dir, "memory"):
        raise OfferError("Memory is off for this agent.", code="memory_off")
    if target == "everyone" and not switches.on(hub_dir, "learnings"):
        raise OfferError("Learnings are off for this agent.", code="learnings_off")
    if target == "everyone":
        from ..learnings import service as ls

        # The tap files a suggestion: only for someone who may suggest.
        if not ls.can_suggest(hub_dir, email):
            raise OfferError("This needs a permission you don't have.", code="permission_denied", status=403)
    kind = None
    if target == "everyone":
        if not path:
            raise OfferError("Pick a file.", code="missing_path")
        kind = "correct" if find_text else "add"
        lim = switches.limits(hub_dir)
        v = checks.validate(path=path, kind=kind, title=checks.title_from(text) or "Learning", find_text=find_text, new_text=text, why=why,
                            max_text=lim.max_text, locked=lim.locked)
        path, text, find_text = v["path"], v["new_text"], v.get("find_text")
    else:
        text = checks.clean_text(text, field="memory", max_len=500).strip()
        path = None
    row = {"target": target, "path": path, "kind": kind, "find_text": find_text, "new_text": text}
    dg = _digest(row)
    with ensure(hub_dir).begin() as c:
        oid = c.execute(offers.insert().values(
            hub_id=hub_id(hub_dir), account_id=account_id, email=email.lower(), conversation_id=conversation_id,
            message_id=message_id, moment=moment, path=path if target == "everyone" else "memory",
            kind=kind or "memory", find_text=find_text, new_text=text, why=(why or "")[:1000] or None,
            origin="own_words" if origin == "own_words" else "context", digest=dg, status="offered", created_at=now())).inserted_primary_key[0]
        activity.record(hub_dir, actor=email, via="chat", action="offer_made", kind="offer", target=oid,
                        detail={"moment": moment, "target": target}, conn=c)
    return get(hub_dir, oid)


def get(hub_dir: Path, oid: int) -> dict | None:
    with ensure(hub_dir).connect() as c:
        r = c.execute(sa.select(offers).where(offers.c.hub_id == hub_id(hub_dir), offers.c.id == int(oid))).first()
    if r is None:
        return None
    d = dict(r._mapping)
    d["target"] = "me" if d["path"] == "memory" else "everyone"
    return d


def public(o: dict) -> dict:
    return {k: o.get(k) for k in ("id", "moment", "target", "path", "kind", "find_text", "new_text", "why",
                                  "digest", "status", "learning_id", "conversation_id", "message_id")}


def approves_now(hub_dir: Path, o: dict, email: str) -> bool:
    """Whether this person's tap on a team offer approves it at once: a
    knowledge change, offered on the person's own words, tapped by a reviewer."""
    if o.get("target") != "everyone" or not o.get("path"):
        return False
    from ..learnings import service as ls

    return o["path"].startswith("knowledge/") and o.get("origin") == "own_words" and ls.can_review(hub_dir, email, "knowledge")


def card(hub_dir: Path, o: dict, email: str) -> dict:
    """The offer as the chat shows it, with what one tap would do."""
    return {**public(o), "approves": approves_now(hub_dir, o, email)}


def accept(hub_dir: Path, oid: int, *, account_id: str, email: str, digest: str, credential: str = "") -> dict:
    """One tap. Only the person the offer was made to, only for the exact text."""
    o = get(hub_dir, oid)
    if o is None or o["account_id"] != account_id:
        raise OfferError("Offer not found.", code="not_found", status=404)
    if o["status"] != "offered":
        raise OfferError("You already answered this.", code="already_answered", status=409)
    if digest != o["digest"]:
        raise OfferError("This changed. Reload the page.", code="digest_mismatch", status=409)
    # Claim it first, so a double tap saves once.
    with ensure(hub_dir).begin() as c:
        n = c.execute(offers.update().where(offers.c.id == o["id"], offers.c.status == "offered")
                      .values(status="accepted", decided_at=now())).rowcount
    if n != 1:
        raise OfferError("You already answered this.", code="already_answered", status=409)
    result: dict = {}
    try:
        if o["target"] == "me":
            from .. import memories

            m = memories.save(hub_dir, account_id, email, o["new_text"], origin="chat",
                              conversation_id=o["conversation_id"], message_id=o["message_id"])
            result = {"memory": {"id": m["id"], "text": m["text"]}}
            learning_id = None
        else:
            from ..learnings import checks, service as ls

            own = o.get("origin") == "own_words"
            # A reviewer's tap approves at once only a knowledge change offered
            # while nothing from outside the hub was in the chat's turn.
            approve_now = approves_now(hub_dir, o, email)
            ch = ls.suggest(hub_dir, actor=email, via="chat", path=o["path"], kind=o["kind"],
                            title=checks.title_from(o["new_text"]) or "Learning", find_text=o["find_text"], new_text=o["new_text"],
                            why=o["why"], present=True, origin="own_words" if own else "context",
                            conversation_id=o["conversation_id"], message_id=o["message_id"],
                            credential=credential, approve_now=approve_now)
            result = {"learning": {"id": ch["id"], "status": ch["status"]}}
            learning_id = ch["id"]
    except BaseException:
        with ensure(hub_dir).begin() as c:   # nothing was kept: the offer stands
            c.execute(offers.update().where(offers.c.id == o["id"]).values(status="offered", decided_at=None))
        raise
    with ensure(hub_dir).begin() as c:
        c.execute(offers.update().where(offers.c.id == o["id"]).values(learning_id=learning_id))
        activity.record(hub_dir, actor=email, via="chat", action="offer_accepted", kind="offer", target=o["id"],
                        detail={"target": o["target"], **({"learning": learning_id} if learning_id else {})}, conn=c)
    return {**public(get(hub_dir, oid)), **result}


def decline(hub_dir: Path, oid: int, *, account_id: str, email: str) -> dict:
    o = get(hub_dir, oid)
    if o is None or o["account_id"] != account_id:
        raise OfferError("Offer not found.", code="not_found", status=404)
    if o["status"] != "offered":
        raise OfferError("You already answered this.", code="already_answered", status=409)
    with ensure(hub_dir).begin() as c:
        n = c.execute(offers.update().where(offers.c.id == o["id"], offers.c.status == "offered")
                      .values(status="declined", decided_at=now())).rowcount
        if n != 1:
            raise OfferError("You already answered this.", code="already_answered", status=409)
        activity.record(hub_dir, actor=email, via="chat", action="offer_declined", kind="offer", target=o["id"],
                        conn=c)
    return public(get(hub_dir, oid))
