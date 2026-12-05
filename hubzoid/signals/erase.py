"""Erase one person's data on this agent, with a preview first.

What goes: the chats they own (messages, search entries, shared copies and
links, ratings in them, their files folder), their words in chats others own,
their ratings, their memories, signals and offers, the record of what their
runs read, their personal prompts, and the text of learnings they suggested
that were never approved.

What stays: their account (removing access is a separate step in People),
approved learnings (that text is the team's knowledge now, and no name is ever
written into a file), the activity log's small rows (who did what and when,
no content), and usage records.

It stays erased. An erasure list holding the account, the email and the date,
and no content, is kept outside the database in ``.hubzoid/erasures.json``. It
goes into every later backup. When a backup taken before the erasure is
restored, the restore keeps the newer list and the hub applies it at start,
before it serves anyone or runs a job.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

import sqlalchemy as sa

log = logging.getLogger(__name__)

LEDGER = "erasures.json"


class EraseError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_erase", status: int = 400):
        super().__init__(message)
        self.message, self.code, self.status = message, code, status


# -- the erasure list ------------------------------------------------------------------------
def ledger_path(hub_dir: Path) -> Path:
    from .. import datadir

    return datadir.state(Path(hub_dir)) / LEDGER


def read_ledger(path: Path, *, strict: bool = False) -> list[dict]:
    """The list. ``strict`` (at start): a list that exists but can't be read
    raises, so the hub doesn't serve data an erasure should have removed."""
    path = Path(path)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as exc:
        if strict:
            raise EraseError(f"Can't read the erase list at {path} ({exc}). Fix it and try again.",
                             code="ledger_unreadable", status=500) from exc
        return []
    return [e for e in (data.get("erased") or []) if isinstance(e, dict) and e.get("account_id")]


def _write_ledger(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps({"version": 1, "erased": entries}, indent=2, sort_keys=True), "utf-8")
    os.replace(tmp, path)


def merge_ledgers(*lists: list[dict]) -> list[dict]:
    """One list, newest erasure of each account kept."""
    best: dict[str, dict] = {}
    for entries in lists:
        for e in entries:
            cur = best.get(e["account_id"])
            if cur is None or float(e.get("at") or 0) > float(cur.get("at") or 0):
                best[e["account_id"]] = e
    return sorted(best.values(), key=lambda e: float(e.get("at") or 0))


def keep_newer_ledger(previous_state: Path, restored_state: Path) -> int:
    """Called by a restore: the list in the folder it replaced joins the restored one."""
    old = read_ledger(Path(previous_state) / LEDGER)
    if not old:
        return 0
    new = read_ledger(Path(restored_state) / LEDGER)
    merged = merge_ledgers(new, old)
    _write_ledger(Path(restored_state) / LEDGER, merged)
    return len(merged)


# -- what goes ------------------------------------------------------------------------------
def _person(hub_dir: Path, who: str) -> tuple[str, str]:
    """(account_id, email) for an email or account id on this hub."""
    from ..auth import users

    who = str(who or "").strip()
    if not who:
        raise EraseError("Enter the person's email.", code="missing_person")
    u = None
    try:
        u = users.find_by_email(Path(hub_dir), who.lower()) if "@" in who else users.get(Path(hub_dir), who)
    except Exception:  # noqa: BLE001
        u = None
    if u:
        return str(u.get("id") or u.get("account_id")), str(u.get("email") or who).lower()
    if "@" in who:   # someone whose account is gone, or who only ever chatted: found by their own data
        from ..chat.store import conversations
        from ..learnings.store import ensure, hub_id, memories

        email = who.lower()
        with ensure(hub_dir).connect() as c:
            acct = c.execute(sa.select(conversations.c.owner_id).where(
                sa.func.lower(conversations.c.owner_email) == email).limit(1)).scalar() or \
                c.execute(sa.select(memories.c.account_id).where(memories.c.hub_id == hub_id(hub_dir),
                                                                  memories.c.email == email).limit(1)).scalar()
        if acct:
            return str(acct), email
    raise EraseError("Nobody with that email uses this agent.", code="not_found", status=404)


def _counts(conn, hid: str, account_id: str, email: str) -> dict:
    from ..chat import search
    from ..chat.authoring import personal_prompts
    from ..chat.feedback import feedback
    from ..chat.store import conversations, messages, shares
    from ..learnings.store import learnings, memories, message_origin, offers, run_reads, signals

    here = sa.select(conversations.c.id).where(conversations.c.hub == hid)   # this agent's chats only
    owned = sa.select(conversations.c.id).where(conversations.c.owner_id == account_id, conversations.c.hub == hid,
                                                conversations.c.deleted_at.is_(None))

    def n(q) -> int:
        return int(conn.execute(sa.select(sa.func.count()).select_from(q.subquery())).scalar() or 0)

    return {
        "chats": n(owned),
        "messages_in_their_chats": n(sa.select(messages.c.id).where(messages.c.conversation_id.in_(owned))),
        "their_words_in_other_chats": n(sa.select(messages.c.id).where(
            messages.c.author_id == account_id, messages.c.role == "user", messages.c.conversation_id.in_(here),
            messages.c.conversation_id.not_in(owned), messages.c.deleted_at.is_(None))),
        "search_entries": n(sa.select(search.documents.c.id).where(search.documents.c.conversation_id.in_(owned))),
        "shared_links": n(sa.select(shares.c.conversation_id).where(sa.or_(
            shares.c.owner_id == account_id, shares.c.conversation_id.in_(owned)))),
        "ratings": n(sa.select(feedback.c.id).where(feedback.c.author_id == account_id, feedback.c.hub_id == hid,
                                                    feedback.c.deleted_at.is_(None))),
        "memories": n(sa.select(memories.c.id).where(memories.c.hub_id == hid, memories.c.account_id == account_id,
                                                     memories.c.status != "deleted")),
        "signals": n(sa.select(signals.c.id).where(signals.c.hub_id == hid, sa.or_(
            signals.c.account_id == account_id, signals.c.email == email))),
        "offers": n(sa.select(offers.c.id).where(offers.c.hub_id == hid, sa.or_(
            offers.c.account_id == account_id, offers.c.email == email))),
        "run_records": n(sa.select(run_reads.c.id).where(run_reads.c.hub_id == hid,
                                                        run_reads.c.account_id == account_id)),
        "personal_prompts": n(sa.select(personal_prompts.c.id).where(personal_prompts.c.owner_id == account_id,
                                                                      personal_prompts.c.hub_id == hid)),
        "unapproved_learnings": n(sa.select(learnings.c.id).where(
            learnings.c.hub_id == hid, learnings.c.proposed_by == email,
            learnings.c.status.in_(("pending", "rejected", "withdrawn", "expired")))),
        "message_origins": n(sa.select(message_origin.c.message_id).where(message_origin.c.hub_id == hid,
                                                                          message_origin.c.author == email)),
    }


STAYS = ["Their account and access (remove it in People).",
         "Approved learnings: that text is the team's knowledge, and no name is written into a file.",
         "The activity log's small rows: who did what and when, with no content.",
         "Usage records."]


def preview(hub_dir: Path, who: str) -> dict:
    from ..learnings.store import ensure, hub_id

    account_id, email = _person(hub_dir, who)
    with ensure(hub_dir).connect() as c:
        goes = _counts(c, hub_id(hub_dir), account_id, email)
    return {"account_id": account_id, "email": email, "goes": goes, "stays": STAYS,
            "confirm": f"erase {email}"}


def _marker(account_id: str) -> str:
    return f"erased:{account_id}"[:200]


def _erase_db(hub_dir: Path, account_id: str, email: str, at: float) -> dict:
    """Everything in the database, in one transaction. Safe to run again. It
    also writes a marker with the erasure's time into the same database, so the
    check at start can tell a database that already reflects the erasure (leave
    whatever the person made since alone) from one restored from before it."""
    from ..chat import search
    from ..chat.authoring import personal_prompts
    from ..chat.feedback import feedback, tombstone_conversation
    from ..chat.sharing import manifests
    from ..chat.store import chat_key, conversations, messages, shares
    from ..learnings.store import (dream_findings, ensure, hub_id, learning_revisions, learnings, memories,
                                   message_origin, now, offers, run_reads, settings as kv, signals)

    hid = hub_id(hub_dir)
    t = now()
    keys: list[str] = []
    with ensure(hub_dir).begin() as c:
        goes = _counts(c, hid, account_id, email)
        here = sa.select(conversations.c.id).where(conversations.c.hub == hid)   # this agent's chats only
        owned_rows = c.execute(sa.select(conversations).where(conversations.c.owner_id == account_id,
                                                              conversations.c.hub == hid)).all()
        owned = [r.id for r in owned_rows]
        for r in owned_rows:
            try:
                keys.append(chat_key(dict(r._mapping)))
            except Exception:  # noqa: BLE001
                pass
        if owned:
            c.execute(conversations.update().where(conversations.c.id.in_(owned))
                      .values(deleted_at=t, title=None))
            c.execute(messages.update().where(messages.c.conversation_id.in_(owned))
                      .values(content="[]", text="", deleted_at=t))
            c.execute(search.documents.delete().where(search.documents.c.conversation_id.in_(owned)))
            for cid in owned:
                tombstone_conversation(c, cid, t)
        c.execute(shares.delete().where(shares.c.conversation_id.in_(here), sa.or_(
            shares.c.owner_id == account_id, shares.c.conversation_id.in_(owned or [""]))))
        # A published snapshot holds a copy of what they wrote: its link stops.
        touched = sa.select(messages.c.conversation_id).where(messages.c.author_id == account_id,
                                                              messages.c.conversation_id.in_(here))
        c.execute(manifests.update().where(manifests.c.status == "active", sa.or_(
            manifests.c.conversation_id.in_(owned or [""]), manifests.c.conversation_id.in_(touched)))
            .values(status="revoked", revoked_at=t, revision=manifests.c.revision + 1))
        c.execute(search.documents.delete().where(search.documents.c.message_id.in_(
            sa.select(messages.c.id).where(messages.c.author_id == account_id, messages.c.conversation_id.in_(here)))))
        c.execute(messages.update().where(messages.c.author_id == account_id, messages.c.role == "user",
                                          messages.c.conversation_id.in_(here))
                  .values(content="[]", text="", deleted_at=t))
        c.execute(feedback.update().where(feedback.c.author_id == account_id, feedback.c.hub_id == hid,
                                          feedback.c.deleted_at.is_(None))
                  .values(comment=None, tags="[]", reason_ids="[]", source_metadata=None, deleted_at=t,
                          updated_at=t, revision=feedback.c.revision + 1))
        c.execute(memories.delete().where(memories.c.hub_id == hid, sa.or_(
            memories.c.account_id == account_id, memories.c.account_id == email, memories.c.email == email)))
        c.execute(dream_findings.update().where(dream_findings.c.hub_id == hid,
                                                dream_findings.c.conversation_id.in_(owned or [""]))
                  .values(summary="", status="purged"))
        c.execute(signals.delete().where(signals.c.hub_id == hid, sa.or_(signals.c.account_id == account_id,
                                                                        signals.c.email == email)))
        c.execute(offers.delete().where(offers.c.hub_id == hid, sa.or_(offers.c.account_id == account_id,
                                                                      offers.c.email == email)))
        c.execute(run_reads.delete().where(run_reads.c.hub_id == hid, run_reads.c.account_id == account_id))
        c.execute(personal_prompts.delete().where(personal_prompts.c.owner_id == account_id,
                                                  personal_prompts.c.hub_id == hid))
        theirs = sa.select(learnings.c.id).where(learnings.c.hub_id == hid, learnings.c.proposed_by == email,
                                                 learnings.c.status.in_(("pending", "rejected", "withdrawn", "expired")))
        c.execute(learning_revisions.update().where(learning_revisions.c.learning_id.in_(theirs))
                  .values(find_text=None, new_text=None, why=None))
        c.execute(learnings.update().where(
            learnings.c.hub_id == hid, learnings.c.proposed_by == email,
            learnings.c.status.in_(("pending", "rejected", "withdrawn", "expired")))
            .values(status="withdrawn", title="(erased)", find_text=None, new_text=None, why=None, note=None,
                    conversation_id=None, message_id=None, proposed_by="erased", updated_at=t))
        c.execute(message_origin.delete().where(message_origin.c.hub_id == hid, message_origin.c.author == email))
        c.execute(kv.delete().where(kv.c.hub_id == hid, kv.c.key == _marker(account_id)))
        c.execute(kv.insert().values(hub_id=hid, key=_marker(account_id), value=repr(float(at)), updated_by="hubzoid",
                                     updated_at=t))
    from ..chat.store import remove_chat_files

    for key in keys:
        try:
            remove_chat_files(Path(hub_dir), key)
        except Exception:  # noqa: BLE001
            log.warning("erase: could not remove a chat's files", exc_info=True)
    try:
        from ..learnings import view

        view.invalidate(hub_dir)
    except Exception:  # noqa: BLE001
        pass
    return goes


def erase(hub_dir: Path, who: str, *, actor: str, confirm: str, via: str = "app") -> dict:
    """Erase after the preview. ``confirm`` must be the preview's confirm text."""
    from ..learnings import log as activity

    account_id, email = _person(hub_dir, who)
    if str(confirm or "").strip().lower() != f"erase {email}":
        raise EraseError(f'Type "erase {email}" to confirm.', code="confirm_required")
    path = ledger_path(hub_dir)
    entry = {"account_id": account_id, "email": email, "at": time.time()}
    _write_ledger(path, merge_ledgers(read_ledger(path), [entry]))  # first: a crash after this still erases at start
    goes = _erase_db(hub_dir, account_id, email, entry["at"])
    activity.record(hub_dir, actor=actor, via=via, action="person_erased", kind="person", target=account_id[:120],
                    detail={"counts": goes})
    return {"account_id": account_id, "email": email, "erased": goes, "stays": STAYS}


def apply_ledger(hub_dir: Path) -> int:
    """At start, before the hub serves anyone: erase again whoever the list
    holds when the database does not carry that erasure's marker (it was
    restored from a backup taken before the erasure). A database that has the
    marker already reflects it, and what the person made since stays. Returns
    how many people were erased again."""
    from ..learnings.store import ensure, hub_id, settings as kv

    entries = read_ledger(ledger_path(hub_dir), strict=True)
    if not entries:
        return 0
    again = 0
    hid = hub_id(hub_dir)
    for e in entries:
        email = str(e.get("email") or "").lower()
        at = float(e.get("at") or 0)
        with ensure(hub_dir).connect() as c:
            mark = c.execute(sa.select(kv.c.value).where(kv.c.hub_id == hid,
                                                         kv.c.key == _marker(e["account_id"]))).scalar()
            try:
                if mark is not None and float(mark) >= at:
                    continue
            except ValueError:
                pass
            found = _counts(c, hid, e["account_id"], email)
        if any(found.values()):
            _erase_db(hub_dir, e["account_id"], email, at)
            again += 1
            log.warning("erase: data for an erased person came back (a restore?) and was erased again")
    return again
