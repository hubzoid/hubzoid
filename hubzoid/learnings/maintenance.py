"""The bridge's background loop for learnings, memory, signals and Dreaming.

* At start: finish a publish attempt a restart interrupted (by its trailer in
  the remote, so a push that landed is recorded once).
* Every minute: when an approved learning about the main instructions, a
  sub-agent or a prompt changed (approved from Slack, the CLI, MCP or another
  bridge), rebuild the chat's runtime so new replies use it.
* Every hour: close suggestions nobody decided in time, prepare the retire of a
  learning whose end date passed, purge signals past retention, and start a
  due Dreaming run when the owner turned Dreaming on.
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

log = logging.getLogger(__name__)


def manager_revision(hub_dir: Path) -> tuple:
    from . import view

    items = view.all_approved(hub_dir)
    learned = tuple(sorted((i.id, i.revision) for rel, its in items.items() if not rel.startswith("knowledge/")
                           for i in its))
    try:   # a published hub change to instructions or skills arrives in the files later
        from ..hub_changes import service as hc

        published = tuple(sorted(ch["id"] for ch in hc.list_(hub_dir, status="applied")
                                 if ch.get("publish_state") == "pushed" and hc.needs_reload(ch)))
    except Exception:  # noqa: BLE001
        published = ()
    return learned, published


def hourly(hub_dir: Path) -> None:
    from . import service

    for name, fn in (("expire", service.expire), ("end dates", service.due_end_dates)):
        try:
            fn(hub_dir)
        except Exception:  # noqa: BLE001
            log.exception("learnings: %s failed", name)
    try:
        from . import slack_notices

        slack_notices.digest(hub_dir)
    except Exception:  # noqa: BLE001
        log.exception("learnings: Slack digest failed")
    try:
        from ..signals import retention

        retention.purge(hub_dir)
    except ImportError:
        pass
    except Exception:  # noqa: BLE001
        log.exception("signals: retention purge failed")
    try:
        from ..dreaming import scheduler

        scheduler.tick(hub_dir)
    except ImportError:
        pass
    except Exception:  # noqa: BLE001
        log.exception("dreaming: schedule check failed")


async def loop(hub_dir: Path, chat_ctx=None, *, every: float = 60.0) -> None:
    from . import publisher

    try:
        await asyncio.to_thread(publisher.recover, hub_dir)
        # A start is when a deploy brings merged files: a hub change that was
        # waiting for its pull request is checked now, not hours later.
        await asyncio.to_thread(publisher.retry_waiting, hub_dir, every=0)
    except Exception:  # noqa: BLE001
        log.exception("learnings: publish recovery failed")
    try:
        seen = await asyncio.to_thread(manager_revision, hub_dir)
    except Exception:  # noqa: BLE001
        seen = ()
    last_hourly = 0.0
    last_publish_check = time.monotonic()
    while True:
        try:
            await asyncio.sleep(every)
            if time.monotonic() - last_publish_check > 300:
                # A publish another copy of the hub left behind, and a hub change
                # still waiting for its pull request to merge.
                last_publish_check = time.monotonic()
                await asyncio.to_thread(publisher.recover, hub_dir)
                await asyncio.to_thread(publisher.retry_waiting, hub_dir)
            cur = await asyncio.to_thread(manager_revision, hub_dir)
            if cur != seen:
                seen = cur
                reload = getattr(chat_ctx, "reload_runtime", None) if chat_ctx is not None else None
                if reload is not None:
                    await reload()
            if time.monotonic() - last_hourly > 3600:
                last_hourly = time.monotonic()
                await asyncio.to_thread(hourly, hub_dir)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("learnings: maintenance loop step failed")
