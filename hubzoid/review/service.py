"""Review conversations: read other people's chats with this agent, read only.

Only a person an organization administrator granted "Review conversations"
on this agent. On every call:

* the right is checked again;
* the read is logged before anything is returned, in the same transaction
  that reads it: who, which chats and messages, when, by which way in, and
  the credential's kind (never the secret). If the log row cannot be
  written, nothing is returned. A list or a search result is a read of what
  it shows. Refused attempts are logged too;
* left out, always: temporary chats, deleted chats, chats of anyone who
  opted out, a shared chat when anyone in it opted out, everyone's Memory,
  and chats with other agents;
* secrets are masked by the existing scrubbers.

While anyone holds the permission, every chat with this agent shows a notice.

A read by an organization administrator (``manage_access`` for the whole
organization at the time) is logged like any other and shows in the owner's log, marked. It is
left out of "Who opened your chats": only an administrator can grant the
permission, so administrators see each other's reads instead.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import time
from pathlib import Path

import sqlalchemy as sa

log = logging.getLogger(__name__)

PERMISSION = "review_conversations"
NOTICE = "Reviewers can read chats with this agent."
PAGE = 25
FILTERS = ("correction", "rating_down", "failed", "finding")


class ReviewError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_request", status: int = 400):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


def holders(hub_dir: Path) -> list[str]:
    try:
        from ..access import store_for

        hub = Path(hub_dir).name.lower()
        return sorted({s for s, h, p in store_for(Path(hub_dir)).list_grants(hub) if p == PERMISSION})
    except Exception:  # noqa: BLE001
        log.warning("review: could not list who holds the permission", exc_info=True)
        return []


def notice(hub_dir: Path) -> dict:
    who = holders(hub_dir)
    return {"active": bool(who), "text": NOTICE if who else None}


def may_review(hub_dir: Path, email: str) -> bool:
    from ..learnings import service as ls

    return ls._can(hub_dir, email, PERMISSION)


def is_admin(hub_dir: Path, email: str) -> bool:
    """Whether `email` is an organization administrator now (``manage_access``
    for the whole organization), the only people who can grant the permission.
    If the check fails the read counts as anyone's, so it stays listed to the
    person."""
    from ..access import store_for
    from ..access.store import MANAGE_ACCESS, ORG

    try:
        return bool(email) and store_for(Path(hub_dir)).can(email, ORG, MANAGE_ACCESS)
    except Exception:  # noqa: BLE001
        log.warning("review: could not check whether the reader is an administrator", exc_info=True)
        return False


def _log(conn, hub_dir: Path, *, reviewer: str, via: str, credential: str, action: str, query: str | None = None,
         conversations: list[str] = (), owners: list[str] = (), messages: int = 0, admin: bool = False) -> None:
    from ..learnings.store import hub_id, review_log

    conn.execute(review_log.insert().values(
        hub_id=hub_id(hub_dir), at=time.time(), reviewer=reviewer[:320], via=(via or "app")[:24],
        credential=(credential or "")[:120] or None, action=action, query=(query or "")[:500] or None,
        conversation_ids_json=json.dumps(list(conversations)) if conversations else None,
        owner_ids_json=json.dumps(sorted(set(owners))) if owners else None, message_count=int(messages),
        reviewer_admin=1 if admin else 0))


def _refuse(hub_dir: Path, reviewer: str, via: str, credential: str, why: str) -> None:
    from ..learnings.store import ensure

    try:
        with ensure(hub_dir).begin() as c:
            _log(c, hub_dir, reviewer=reviewer or "unknown", via=via, credential=credential, action="refused",
                 query=why)
    except Exception:  # noqa: BLE001 - the refusal still reaches the caller
        log.exception("review: could not log a refusal")


def _check(hub_dir: Path, reviewer: str, via: str, credential: str) -> None:
    if not reviewer or not may_review(hub_dir, reviewer):
        _refuse(hub_dir, reviewer, via, credential, "permission_denied")
        raise ReviewError("You need permission to read other people's chats. Ask an admin.", code="permission_denied", status=403)


def _eligible(c, hub_dir: Path):
    """Chats with this agent that may be reviewed at all."""
    from ..chat import graph as g
    from ..chat.store import conversations as convs
    from ..learnings.store import hub_id, optouts

    out_people = sa.select(optouts.c.account_id).where(optouts.c.hub_id == hub_id(hub_dir), optouts.c.signals == 1)
    # a shared chat is left out when anyone in it opted out
    shared_with_optout = sa.select(g.members.c.conversation_id).where(g.members.c.principal_type == "user",
                                                                      g.members.c.principal_id.in_(out_people))
    return sa.select(convs).where(convs.c.hub == hub_id(hub_dir), convs.c.deleted_at.is_(None),
                                  sa.or_(convs.c.temporary.is_(None), convs.c.temporary == 0),
                                  convs.c.owner_id.not_in(out_people), convs.c.id.not_in(shared_with_optout))


def _scrub(text: str) -> str:
    from .. import redaction
    from ..chat.sharing import unlink

    try:
        # Signed download links work without signing in: never shown to a reviewer.
        return redaction.scrub_text(unlink(text or "")[0])
    except Exception:  # noqa: BLE001
        return "[hidden: could not be cleaned]"


def _flagged(c, hub_dir: Path, flt: str):
    from ..chat.store import messages as msgs
    from ..learnings.store import dream_findings, hub_id, signals

    hid = hub_id(hub_dir)
    if flt == "correction":
        return sa.select(signals.c.conversation_id).where(signals.c.hub_id == hid, signals.c.kind == "correction",
                                                          signals.c.status == "active")
    if flt == "rating_down":
        return sa.select(signals.c.conversation_id).where(signals.c.hub_id == hid, signals.c.kind == "rating_down",
                                                          signals.c.status == "active")
    if flt == "failed":
        return sa.select(msgs.c.conversation_id).where(msgs.c.role == "assistant",
                                                       sa.or_(msgs.c.status == "failed", msgs.c.error.is_not(None)))
    if flt == "finding":
        return sa.select(dream_findings.c.conversation_id).where(dream_findings.c.hub_id == hid,
                                                                 dream_findings.c.status == "open")
    raise ReviewError(f"Unknown filter. Use one of: {', '.join(FILTERS)}.", code="invalid_filter")


def _page_messages(c, ids: list[str]) -> tuple[dict[str, int], dict[str, str | None]]:
    """For one page of chats, in two statements: how many messages people and
    the agent wrote in each, and the first thing a person asked."""
    from ..chat.store import messages as msgs

    if not ids:
        return {}, {}
    live = (msgs.c.conversation_id.in_(ids), msgs.c.deleted_at.is_(None))
    counts = dict(c.execute(sa.select(msgs.c.conversation_id, sa.func.count()).where(
        *live, msgs.c.role.in_(("user", "assistant"))).group_by(msgs.c.conversation_id)).all())
    ranked = sa.select(msgs.c.conversation_id, msgs.c.text, sa.func.row_number().over(
        partition_by=msgs.c.conversation_id, order_by=msgs.c.created_at).label("n")).where(
        *live, msgs.c.role == "user").subquery()
    firsts = dict(c.execute(sa.select(ranked.c.conversation_id, ranked.c.text).where(ranked.c.n == 1)).all())
    return counts, firsts


def list_chats(hub_dir: Path, *, reviewer: str, via: str = "app", credential: str = "", flt: str | None = None,
               query: str | None = None, before: float | None = None, limit: int = PAGE) -> dict:
    """One page of chats, newest first. Logged as a read of what it shows."""
    from ..chat.store import conversations as convs, messages as msgs
    from ..learnings.store import ensure

    reviewer = (reviewer or "").lower()
    _check(hub_dir, reviewer, via, credential)
    admin = is_admin(hub_dir, reviewer)
    limit = max(1, min(int(limit or PAGE), 100))
    with ensure(hub_dir).begin() as c:
        q = _eligible(c, hub_dir)
        if flt:
            q = q.where(convs.c.id.in_(_flagged(c, hub_dir, flt)))
        if query:
            words = [w for w in str(query).split() if len(w) >= 3][:6]
            for w in words:
                q = q.where(convs.c.id.in_(sa.select(msgs.c.conversation_id).where(
                    msgs.c.deleted_at.is_(None), msgs.c.role.in_(("user", "assistant")),
                    msgs.c.text.ilike("%" + w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",
                                      escape="\\"))))
        if before:
            q = q.where(convs.c.updated_at < float(before))
        rows = c.execute(q.order_by(convs.c.updated_at.desc()).limit(limit + 1)).all()
        page, more = rows[:limit], len(rows) > limit
        counts, firsts = _page_messages(c, [r.id for r in page])
        items = []
        for r in page:
            items.append({"id": r.id, "title": _scrub(r.title or "Untitled chat"), "owner": r.owner_email,
                          "source": r.source, "updated_at": r.updated_at, "messages": int(counts.get(r.id) or 0),
                          "preview": _scrub((firsts.get(r.id) or "")[:200])})
        # Logged before anything is returned, in the same transaction: no log row, no answer.
        _log(c, hub_dir, reviewer=reviewer, via=via, credential=credential, action="search" if query else "list",
             query=" ".join(x for x in (query, f"filter:{flt}" if flt else None) if x) or None,
             conversations=[i["id"] for i in items], owners=[r.owner_id for r in page], admin=admin)
    return {"chats": items, "next_before": page[-1].updated_at if more and page else None, "notice": NOTICE}


def read_chat(hub_dir: Path, conversation_id: str, *, reviewer: str, via: str = "app", credential: str = "") -> dict:
    """One chat: what the people and the agent wrote, which tools ran and
    whether they failed. Never tool arguments or results. Logged first."""
    from ..chat.store import conversations as convs, messages as msgs
    from ..learnings.store import ensure

    reviewer = (reviewer or "").lower()
    _check(hub_dir, reviewer, via, credential)
    admin = is_admin(hub_dir, reviewer)
    with ensure(hub_dir).begin() as c:
        r = c.execute(_eligible(c, hub_dir).where(convs.c.id == conversation_id)).first()
        if r is None:
            raise ReviewError("Chat not found.", code="not_found", status=404)
        ms = c.execute(sa.select(msgs).where(msgs.c.conversation_id == r.id, msgs.c.deleted_at.is_(None),
                                             msgs.c.role.in_(("user", "assistant")))
                       .order_by(msgs.c.created_at)).all()
        out = []
        for m in ms:
            tools = []
            try:
                for part in json.loads(m.content or "[]"):
                    if isinstance(part, dict) and part.get("type") == "tool-call":
                        res = part.get("result") if isinstance(part.get("result"), dict) else {}
                        tools.append({"name": part.get("toolName"),
                                      "failed": res.get("status") in ("error", "failed", "denied")})
            except (ValueError, TypeError):
                pass
            out.append({"id": m.id, "role": m.role, "text": _scrub(m.text or ""), "at": m.created_at,
                        "failed": m.role == "assistant" and (m.status == "failed" or bool(m.error)),
                        "tools": tools})
        _log(c, hub_dir, reviewer=reviewer, via=via, credential=credential, action="read",
             conversations=[r.id], owners=[r.owner_id], messages=len(out), admin=admin)
    return {"id": r.id, "title": _scrub(r.title or "Untitled chat"), "owner": r.owner_email, "source": r.source,
            "messages": out, "notice": NOTICE,
            "note": "Read only. Tool arguments, tool results, attachments and Memory are never shown."}


def read_log(hub_dir: Path, *, viewer: str, owner_only: bool, limit: int = 200) -> list[dict]:
    """The owner sees every row. Anyone else sees when their own chats were opened."""
    from ..learnings.store import ensure, exists, hub_id, review_log

    if not exists(hub_dir):
        return []
    q = sa.select(review_log).where(review_log.c.hub_id == hub_id(hub_dir))
    with ensure(hub_dir).connect() as c:
        rows = c.execute(q.order_by(review_log.c.id.desc()).limit(max(1, min(limit, 5000)))).all()
    out = [{"id": r.id, "at": r.at, "reviewer": r.reviewer, "via": r.via, "credential": r.credential,
            "action": r.action, "query": r.query,
            "conversations": json.loads(r.conversation_ids_json) if r.conversation_ids_json else [],
            "owners": json.loads(r.owner_ids_json) if r.owner_ids_json else [], "messages": r.message_count,
            "admin": bool(r.reviewer_admin)}
           for r in rows]
    return out


def my_reads(hub_dir: Path, account_id: str, limit: int = 200) -> list[dict]:
    """When my own chats were opened, and by whom. A page that showed other
    people's chats too counts only mine. An administrator's reads are left out:
    they are in the owner's log."""
    rows = [r for r in read_log(hub_dir, viewer="", owner_only=True, limit=5000)
            if account_id in r["owners"] and not r["admin"]]
    ids = sorted({cid for r in rows for cid in r["conversations"]})
    own: set[str] = set()
    if ids:
        from ..chat.store import conversations as convs
        from ..learnings.store import ensure

        with ensure(hub_dir).connect() as c:
            for i in range(0, len(ids), 500):
                own.update(x for (x,) in c.execute(sa.select(convs.c.id).where(
                    convs.c.id.in_(ids[i:i + 500]), convs.c.owner_id == account_id)))
    mine = [{"at": r["at"], "reviewer": r["reviewer"], "action": r["action"], "via": r["via"],
             "chats": sum(1 for cid in r["conversations"] if cid in own) or 1}
            for r in rows]
    return mine[:limit]


def export_log(hub_dir: Path) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["id", "at", "reviewer", "via", "credential", "action", "query", "conversations", "messages", "admin"])
    for r in read_log(hub_dir, viewer="", owner_only=True, limit=5000):
        cells = [r["id"], time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(r["at"])), r["reviewer"], r["via"],
                 r["credential"] or "", r["action"], r["query"] or "", " ".join(r["conversations"]), r["messages"],
                 "yes" if r["admin"] else "no"]
        w.writerow([("'" + c) if isinstance(c, str) and c[:1] in ("=", "+", "-", "@") else c for c in cells])
    return out.getvalue()
