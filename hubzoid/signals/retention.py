"""Retention: after ``learning.retention_days`` (180 by default) a signal, an
offer and the record of what a run read keep only what kind and when. Their
text, targets and links to the chat are gone."""
from __future__ import annotations

import logging
from pathlib import Path

import sqlalchemy as sa

from ..learnings.store import ensure, exists, hub_id, now, offers, run_reads, signals

log = logging.getLogger(__name__)


def purge(hub_dir: Path, *, at: float | None = None) -> dict:
    if not exists(hub_dir):
        return {"signals": 0, "offers": 0, "reads": 0, "findings": 0}
    from ..learnings import settings as switches

    cutoff = (at or now()) - switches.limits(hub_dir).retention_days * 86400
    hid = hub_id(hub_dir)
    with ensure(hub_dir).begin() as c:
        s = c.execute(signals.update().where(signals.c.hub_id == hid, signals.c.created_at < cutoff,
                                             signals.c.status != "purged")
                      .values(status="purged", note=None, targets_json=None, conversation_id=None,
                              message_id=None, run_id=None, email=None, account_id=None)).rowcount
        o = c.execute(offers.update().where(offers.c.hub_id == hid, offers.c.created_at < cutoff,
                                            offers.c.status != "purged")
                      .values(status="purged", find_text=None, new_text=None, why=None, conversation_id=None,
                              message_id=None, email=None, account_id=None)).rowcount
        r = c.execute(run_reads.delete().where(run_reads.c.hub_id == hid, run_reads.c.at < cutoff)).rowcount
        from ..learnings.store import dream_findings

        f = c.execute(dream_findings.update().where(dream_findings.c.hub_id == hid,
                                                    dream_findings.c.created_at < cutoff,
                                                    dream_findings.c.status != "purged")
                      .values(status="purged", summary="", conversation_id=None, message_ids_json="[]",
                              account_hash=None)).rowcount
    if s or o or r or f:
        log.info("signals: purged %d signals, %d offers, %d read records and %d findings past retention",
                 s, o, r, f)
    return {"signals": s, "offers": o, "reads": r, "findings": f}
