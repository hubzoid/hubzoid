"""When Dreaming runs by itself: weekly (or daily, or a cron line) once the
owner turns it on, only while the hub is idle, and never while paused after a
rate limit. Called from the learnings maintenance loop each hour."""
from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path

import sqlalchemy as sa

log = logging.getLogger(__name__)

_PERIOD = {"weekly": 7 * 86400, "daily": 86400}


def next_due(hub_dir: Path) -> float | None:
    from ..learnings import settings as switches
    from . import service

    if not switches.on(hub_dir, "dreaming"):
        return None
    sched = switches.limits(hub_dir).dreaming_schedule
    last = service._last_done(hub_dir)
    if sched in _PERIOD:
        return (last + _PERIOD[sched]) if last else time.time()
    from .. import scheduling

    try:
        c = scheduling.parse_cron(sched)
    except ValueError:
        return (last + _PERIOD["weekly"]) if last else time.time()
    after = datetime.fromtimestamp(last or (time.time() - 60))
    nxt = scheduling.next_fire(c, after)
    return nxt.timestamp() if nxt else None


def _idle(hub_dir: Path) -> bool:
    """People come first: no reply is being written right now."""
    try:
        from ..chat import graph as g
        from ..learnings.store import ensure

        with ensure(hub_dir).connect() as c:
            busy = c.execute(sa.select(sa.func.count()).where(
                g.runs.c.status.in_(("queued", "running", "starting", "waiting")),
                g.runs.c.updated_at > time.time() - 3600)).scalar()
        return not busy
    except Exception:  # noqa: BLE001
        return True


def tick(hub_dir: Path) -> dict | None:
    """Run Dreaming if it is due. Returns the run, or None."""
    from ..learnings import settings as switches
    from . import service

    try:   # with the schedule off nothing else would close a run that was cut off
        service.reap_stale(hub_dir)
    except Exception:  # noqa: BLE001
        log.warning("dreaming: could not close interrupted runs", exc_info=True)
    if not switches.on(hub_dir, "dreaming"):
        return None
    if service.backoff_until(hub_dir) > time.time():
        return None
    due = next_due(hub_dir)
    if due is None or due > time.time() or not _idle(hub_dir):
        return None
    try:
        return service.run_now(hub_dir, requested_by=service.ACTOR)
    except service.DreamError as exc:
        log.info("dreaming: not started: %s", exc.message)
        return None


def poke(hub_dir: Path) -> None:
    """The switch changed: a paused run may start again at the next check."""
    from . import service

    service._clear_backoff(hub_dir)
