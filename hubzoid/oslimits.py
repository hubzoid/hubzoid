"""Raise this process's open-file limit at start.

Every chat that streams through the edge holds two sockets (the browser's and
the agent's), and an agent holds more for its own work. Linux's usual soft
limit of 1,024 open files is reached at about 500 chats, well before the
edge's 1,000 connections to agents: past it, new visitors are dropped and
``/healthz`` fails. The soft limit is raised to the hard limit (at most
``TARGET``), which any process may do; child processes inherit it."""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)

#: Enough for the edge's 1,000 agent connections, as many browsers, and files.
TARGET = 65536
#: Below this, a busy deployment runs out: say so once at start.
ENOUGH = 4096


def raise_open_files(target: int = TARGET) -> tuple[int, int] | None:
    """Raise the soft open-file limit towards ``target`` (never above the hard
    limit, never lowered). Returns (before, after), or None where the system
    has no such limit (Windows)."""
    try:
        import resource
    except ImportError:
        return None
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    ceiling = target if hard == resource.RLIM_INFINITY else min(hard, target)
    after = soft
    if soft != resource.RLIM_INFINITY and soft < ceiling:
        # macOS refuses a soft limit above its own per-process maximum even
        # when the hard limit is unlimited: step down until one is accepted.
        for want in (ceiling, 24576, 10240, 8192, ENOUGH):
            if want <= soft:
                break
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (min(want, ceiling), hard))
                after = min(want, ceiling)
                break
            except (ValueError, OSError):
                continue
    if after != resource.RLIM_INFINITY and after < ENOUGH:
        log.warning("Open files are limited to %s for this process (hard limit %s): a busy deployment "
                    "drops visitors at about %s chats. Raise the limit (ulimit -n, LimitNOFILE, or the "
                    "container's nofile ulimit).", after, hard, after // 2)
    return soft, after
