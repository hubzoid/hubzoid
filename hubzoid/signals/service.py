"""Record, list and remove signals, each person's opt-out, and what a run read.

A signal is a hint for reviewers and Dreaming, never an instruction: it never
changes what the agent knows by itself. It is recorded only while the
Signals switch is on, never for a person who opted out, never in a channel the
hub excluded, and its note is cleaned (no secrets, no invisible characters).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import sqlalchemy as sa

from ..learnings import log as activity
from ..learnings.store import ensure, exists, hub_id, now, optouts, run_reads, signals

log = logging.getLogger(__name__)

KINDS = ("correction", "rating_down", "rating_up", "regenerate", "undo", "rejected")
MAX_NOTE = 1000


class SignalError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_signal", status: int = 400):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


def _on(hub_dir: Path) -> bool:
    from ..learnings import settings as switches

    return switches.on(hub_dir, "signals")


def _clean(note: str | None) -> str | None:
    from ..learnings import checks

    note = " ".join(str(note or "").split())[:MAX_NOTE]
    if not note:
        return None
    try:
        return checks.clean_text(note, field="note", max_len=MAX_NOTE).strip() or None
    except checks.CheckError:
        return None      # a note holding a secret or hidden characters is dropped, the signal kept


# -- opt-out -----------------------------------------------------------------------------------
def optout(hub_dir: Path, account_id: str) -> dict:
    with ensure(hub_dir).connect() as c:
        r = c.execute(sa.select(optouts).where(optouts.c.hub_id == hub_id(hub_dir),
                                               optouts.c.account_id == account_id)).first()
    return {"signals": bool(r and r.signals), "offers": bool(r and r.offers)}


def set_optout(hub_dir: Path, account_id: str, email: str, *, signals_off: bool | None = None,
               offers_off: bool | None = None) -> dict:
    cur = optout(hub_dir, account_id)
    new = {"signals": cur["signals"] if signals_off is None else bool(signals_off),
           "offers": cur["offers"] if offers_off is None else bool(offers_off)}
    hid = hub_id(hub_dir)
    with ensure(hub_dir).begin() as c:
        c.execute(optouts.delete().where(optouts.c.hub_id == hid, optouts.c.account_id == account_id))
        c.execute(optouts.insert().values(hub_id=hid, account_id=account_id, signals=int(new["signals"]),
                                          offers=int(new["offers"]), updated_at=now()))
        activity.record(hub_dir, actor=email, via="app", action="signals_optout", kind="signal",
                        target=account_id[:120], detail={"before": cur, "after": new}, conn=c)
    return new


def _excluded(hub_dir: Path, surface: str | None, channel: str | None) -> bool:
    from ..learnings import settings as switches

    lim = switches.limits(hub_dir)
    return bool(channel and channel in lim.exclude_channels) or bool(surface and surface in lim.exclude_channels)


# -- record ------------------------------------------------------------------------------------
def record(hub_dir: Path, kind: str, *, account_id: str | None, email: str | None, conversation_id: str | None,
           message_id: str | None, run_id: str | None = None, surface: str = "chat", note: str | None = None,
           channel: str | None = None, topic: str | None = None, target_path: str | None = None) -> dict | None:
    """One signal, or None when it is not recorded (switch off, opted out, excluded).

    ``target_path``: "this is wrong" on one passage under Based on. The signal
    then points only at that file, which the answer must have read."""
    if kind not in KINDS:
        raise SignalError(f"Unknown feedback type {kind!r}.")
    if not _on(hub_dir):
        return None
    if account_id and optout(hub_dir, account_id)["signals"]:
        return None
    if _excluded(hub_dir, surface, channel):
        return None
    targets = reads_for(hub_dir, message_id) if message_id else []
    if target_path is not None:
        targets = [t for t in targets if t["path"] == target_path]
        if not targets:
            raise SignalError("The agent didn't use that file for this answer.", code="not_read", status=400)
    hid = hub_id(hub_dir)
    with ensure(hub_dir).begin() as c:
        sid = c.execute(signals.insert().values(
            hub_id=hid, kind=kind, account_id=account_id, email=(email or "").lower() or None,
            conversation_id=conversation_id, message_id=message_id, run_id=run_id, surface=surface,
            note=_clean(note), targets_json=json.dumps(targets) if targets else None,
            topic=(topic or "")[:200] or None, status="active", created_at=now())).inserted_primary_key[0]
        r = c.execute(sa.select(signals).where(signals.c.id == sid)).first()
    return _public(r)


def _public(r, *, viewer_is_reviewer: bool = True) -> dict:
    out = {"id": r.id, "kind": r.kind, "conversation_id": r.conversation_id, "message_id": r.message_id,
           "run_id": r.run_id, "surface": r.surface, "note": r.note, "topic": r.topic, "status": r.status,
           "created_at": r.created_at, "targets": json.loads(r.targets_json) if r.targets_json else [],
           "email": r.email}
    if not viewer_is_reviewer:
        out["email"] = None
    return out


def get(hub_dir: Path, sid: int) -> dict | None:
    with ensure(hub_dir).connect() as c:
        r = c.execute(sa.select(signals).where(signals.c.hub_id == hub_id(hub_dir), signals.c.id == int(sid))).first()
    return _public(r) if r else None


def list_(hub_dir: Path, *, viewer_email: str, reviewer: bool, kind: str | None = None,
          conversation_id: str | None = None, message_id: str | None = None, mine: bool = False,
          limit: int = 200) -> list[dict]:
    """Reviewers see every active signal (with who); everyone else only their own.
    A reviewer never sees the person's chat link unless they may open it."""
    q = sa.select(signals).where(signals.c.hub_id == hub_id(hub_dir), signals.c.status == "active")
    if not reviewer or mine:
        q = q.where(signals.c.email == viewer_email.lower())
    if kind:
        q = q.where(signals.c.kind == kind)
    if conversation_id:
        q = q.where(signals.c.conversation_id == conversation_id)
    if message_id:
        q = q.where(signals.c.message_id == message_id)
    q = q.order_by(signals.c.id.desc()).limit(max(1, min(int(limit), 1000)))
    with ensure(hub_dir).connect() as c:
        rows = c.execute(q).all()
    out = [_public(r) for r in rows]
    if reviewer and not mine:
        from ..learnings import service as ls

        may_open = ls._can(hub_dir, viewer_email, "review_conversations")
        manager = ls.is_manager(hub_dir, viewer_email)
        for s in out:
            if s["email"] != viewer_email.lower() and not may_open:
                s["conversation_id"] = None
                if not manager:
                    # A person's words from their chat, and who they are, stay with
                    # people allowed to read chats (or who manage the agent).
                    s["note"] = None
                    s["email"] = None
    return out


def remove(hub_dir: Path, sid: int, *, actor: str, manager: bool = False) -> dict:
    """Take back your own signal (a manager may remove any). Its note goes too."""
    s = get(hub_dir, sid)
    if s is None or s["status"] != "active":
        raise SignalError("Feedback not found.", code="not_found", status=404)
    if s["email"] != actor.lower() and not manager:
        raise SignalError("You can remove only your own feedback.", code="permission_denied", status=403)
    with ensure(hub_dir).begin() as c:
        c.execute(signals.update().where(signals.c.id == int(sid))
                  .values(status="removed", note=None, targets_json=None))
        activity.record(hub_dir, actor=actor, via="app", action="signal_removed", kind="signal", target=sid, conn=c)
    return {**s, "status": "removed", "note": None}


def remove_for_message(hub_dir: Path, message_id: str, *, actor: str, kind: str | None = None) -> int:
    """Removing a rating or a correction from the chat removes its signals."""
    n = 0
    for s in list_(hub_dir, viewer_email=actor, reviewer=False, message_id=message_id, kind=kind):
        remove(hub_dir, s["id"], actor=actor)
        n += 1
    return n


def counts(hub_dir: Path, *, since: float | None = None) -> dict[str, int]:
    q = sa.select(signals.c.kind, sa.func.count()).where(signals.c.hub_id == hub_id(hub_dir),
                                                         signals.c.status == "active")
    if since:
        q = q.where(signals.c.created_at >= since)
    with ensure(hub_dir).connect() as c:
        return {k: int(n) for k, n in c.execute(q.group_by(signals.c.kind)).all()}


# -- what a run read -----------------------------------------------------------------------------
def save_reads(hub_dir: Path, *, conversation_id: str, message_id: str, account_id: str | None,
               reads: list[dict]) -> int:
    if not reads:
        return 0
    hid = hub_id(hub_dir)
    with ensure(hub_dir).begin() as c:
        c.execute(run_reads.delete().where(run_reads.c.hub_id == hid, run_reads.c.message_id == message_id))
        for r in reads[:50]:
            c.execute(run_reads.insert().values(hub_id=hid, conversation_id=conversation_id, message_id=message_id,
                                                account_id=account_id, path=str(r.get("path"))[:500],
                                                sha=r.get("sha"), learnings_json=json.dumps(r.get("learnings") or []),
                                                at=now()))
    return len(reads[:50])


def reads_for(hub_dir: Path, message_id: str) -> list[dict]:
    if not exists(hub_dir):
        return []
    with ensure(hub_dir).connect() as c:
        rows = c.execute(sa.select(run_reads).where(run_reads.c.hub_id == hub_id(hub_dir),
                                                    run_reads.c.message_id == message_id)
                         .order_by(run_reads.c.id)).all()
    return [{"path": r.path, "sha": r.sha, "learnings": json.loads(r.learnings_json or "[]")} for r in rows]


def based_on(hub_dir: Path, message_id: str) -> list[dict]:
    """What an answer read, for the line under it: each file, whether it changed
    since, and the approved learnings that applied (a hint, not proof)."""
    import hashlib

    from ..learnings import service as ls

    out = []
    for r in reads_for(hub_dir, message_id):
        changed = None
        try:
            body = ls.file_body(hub_dir, r["path"])
            if body is not None:
                from ..learnings import view

                now_text = view.body(hub_dir, r["path"], body)
                changed = hashlib.sha256(now_text.strip().encode("utf-8")).hexdigest() != r["sha"]
        except Exception:  # noqa: BLE001
            changed = None
        out.append({"path": r["path"], "learnings": r["learnings"], "changed_since": changed})
    return out


def forget_conversation(hub_dir: Path, conversation_id: str) -> dict:
    """A deleted or expired chat takes its evidence along: its signals (and
    their notes), open offers, the record of what its answers read, Dreaming's
    findings about it, and learnings still waiting that came from it.
    Approved learnings stay (that text is the team's knowledge now), without
    the link to the chat."""
    from ..learnings.store import dream_findings, learnings, offers

    if not conversation_id or not exists(hub_dir):
        return {}
    hid = hub_id(hub_dir)
    t = now()
    with ensure(hub_dir).begin() as c:
        out = {
            "signals": c.execute(signals.update().where(signals.c.hub_id == hid,
                                                        signals.c.conversation_id == conversation_id,
                                                        signals.c.status == "active")
                                 .values(status="removed", note=None, targets_json=None)).rowcount,
            "offers": c.execute(offers.update().where(offers.c.hub_id == hid,
                                                      offers.c.conversation_id == conversation_id,
                                                      offers.c.status == "offered")
                                .values(status="expired", decided_at=t)).rowcount,
            "reads": c.execute(run_reads.delete().where(run_reads.c.hub_id == hid,
                                                        run_reads.c.conversation_id == conversation_id)).rowcount,
            "findings": c.execute(dream_findings.update().where(dream_findings.c.hub_id == hid,
                                                                dream_findings.c.conversation_id == conversation_id)
                                  .values(summary="", status="purged")).rowcount,
            "learnings_withdrawn": c.execute(learnings.update().where(
                learnings.c.hub_id == hid, learnings.c.conversation_id == conversation_id,
                learnings.c.status == "pending").values(status="withdrawn", updated_at=t)).rowcount,
        }
        c.execute(learnings.update().where(learnings.c.hub_id == hid, learnings.c.conversation_id == conversation_id)
                  .values(conversation_id=None, message_id=None))
        if any(out.values()):
            activity.record(hub_dir, actor="hubzoid", via="system", action="evidence_forgotten_with_chat",
                            kind="conversation", target=conversation_id[:120], detail=out, conn=c)
    return out


def line_states(hub_dir: Path, *, account_id: str, email: str, memory_ids: list[int], signal_ids: list[int],
                offer_ids: list[int]) -> dict:
    """What the chat's quiet lines show now, for this person's own rows only:
    a note undone or a correction removed earlier reads that way when the chat
    is opened again."""
    from ..learnings.store import memories, offers
    from . import offers as offers_mod

    out: dict = {"memories": {}, "signals": {}, "offers": {}}
    if not exists(hub_dir):
        return out
    hid, email = hub_id(hub_dir), (email or "").lower()
    with ensure(hub_dir).connect() as c:
        if memory_ids:
            for r in c.execute(sa.select(memories.c.id, memories.c.status).where(
                    memories.c.hub_id == hid, memories.c.account_id == account_id, memories.c.id.in_(memory_ids))):
                out["memories"][r.id] = r.status
        if signal_ids:
            for r in c.execute(sa.select(signals.c.id, signals.c.status).where(
                    signals.c.hub_id == hid, sa.func.lower(signals.c.email) == email, signals.c.id.in_(signal_ids))):
                out["signals"][r.id] = r.status
        mine = []
        if offer_ids:
            mine = [r.id for r in c.execute(sa.select(offers.c.id).where(
                offers.c.hub_id == hid, offers.c.account_id == account_id, offers.c.id.in_(offer_ids)))]
    for oid in mine:
        o = offers_mod.get(hub_dir, oid)
        if o is not None:
            out["offers"][oid] = offers_mod.card(hub_dir, o, email)
    return out
