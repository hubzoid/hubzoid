"""The activity log: one small row per suggestion, decision, publish, offer,
setting change, memory change, erase and read of another person's chat.

Rows are inserted and never edited. The text of a learning or a memory stays on
the item, where retention and erasing can remove it, so the log holds who, what
kind, which item and when. Written synchronously: a decision that can't be
logged is not made (``record`` raises).
"""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import sqlalchemy as sa

from .store import ensure, events, hub_id, now


def record(hub_dir: Path, *, actor: str | None, via: str | None, action: str, kind: str,
           target: str | int | None = None, credential: str = "", refused: bool = False,
           detail: dict | None = None, conn=None) -> None:
    row = dict(hub_id=hub_id(hub_dir), at=now(), actor=(actor or "")[:320] or None, via=(via or "")[:24] or None,
               credential=(credential or "")[:120] or None, action=action[:48], kind=kind[:24],
               target=None if target is None else str(target)[:120], refused=1 if refused else 0,
               detail_json=json.dumps(detail, default=str, sort_keys=True) if detail else None)
    if conn is not None:
        conn.execute(events.insert().values(**row))
        return
    with ensure(hub_dir).begin() as c:
        c.execute(events.insert().values(**row))


def refused(hub_dir: Path, *, actor: str | None, via: str | None, action: str, kind: str,
            target=None, credential: str = "", reason: str = "") -> None:
    """Log a refused attempt. Never raises: the refusal itself must still reach the caller."""
    try:
        record(hub_dir, actor=actor, via=via, action=action, kind=kind, target=target, credential=credential,
               refused=True, detail={"reason": reason} if reason else None)
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).exception("activity log: could not record a refusal")


#: A person's own memory is private: that they saved or forgot something, and
#: when, is not part of what reviewers and managers read here.
PRIVATE_KINDS = ("memory",)


def history(hub_dir: Path, *, kind: str | None = None, target: str | None = None, limit: int = 200,
            before_id: int | None = None) -> list[dict]:
    q = sa.select(events).where(events.c.hub_id == hub_id(hub_dir), events.c.kind.not_in(PRIVATE_KINDS))
    if kind:
        q = q.where(events.c.kind == kind)
    if target is not None:
        q = q.where(events.c.target == str(target))
    if before_id:
        q = q.where(events.c.id < before_id)
    q = q.order_by(events.c.id.desc()).limit(max(1, min(int(limit), 1000)))
    with ensure(hub_dir).connect() as c:
        rows = c.execute(q).all()
    return [public(r) for r in rows]


def public(r) -> dict:
    return {"id": r.id, "at": r.at, "actor": r.actor, "via": r.via, "credential": r.credential,
            "action": r.action, "kind": r.kind, "target": r.target, "refused": bool(r.refused),
            "detail": json.loads(r.detail_json) if r.detail_json else None}


def export_csv(hub_dir: Path) -> str:
    """The hub's learning events as CSV. Text cells that a spreadsheet would
    read as a formula (``=``, ``+``, ``-``, ``@`` ...) get a leading quote,
    as the feedback export does: actors, targets and details come from
    people and agents."""
    from ..chat.feedback import safe_csv_cell as cell

    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["id", "at", "actor", "via", "credential", "action", "kind", "target", "refused", "detail"])
    q = sa.select(events).where(events.c.hub_id == hub_id(hub_dir),
                                events.c.kind.not_in(PRIVATE_KINDS)).order_by(events.c.id)
    with ensure(hub_dir).connect() as c:
        for r in c.execute(q):
            w.writerow([r.id, r.at, cell(r.actor), cell(r.via), cell(r.credential), cell(r.action),
                        cell(r.kind), cell(r.target), r.refused, cell(r.detail_json)])
    return out.getvalue()
