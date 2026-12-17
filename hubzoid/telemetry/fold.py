"""Repeats are folded, so a loop sends a few events and an exact count
(docs/telemetry.md, "Loops and repeats").

Two events are the same kind when everything but their numbers matches: a
``status`` command that worked, a scheduled workflow run on one model that
failed at one place, a hub started with the same setup. Each kind is sent as
it happens the first ``FIRST`` times in a UTC day. Later ones are counted and
go out together, at most once an hour per kind, as one event of the same name
with ``count`` (how many it stands for), the numbers added up (``seconds``,
``tool_calls``, ``uptime``, ``runs``) and ``seconds_max``.

Counts are kept where the install id is kept (the config file, or the hub's
store when hosted), so short CLI commands and restarts are counted too. When
that cannot be written they are kept in memory for this process. Nothing is
lost when a process ends: what it held goes out with the next event, the
next command or the hub's next hourly check.
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path

FIRST = 3          # sent one by one, per kind, per install, per UTC day
EVERY = 3600.0     # held repeats of a kind go out at most this often
MAX_KINDS = 100    # kinds per event per day; past this, one kind per event name
KEEP_DAYS = 8      # held counts older than this are dropped (sending was off)
FOLDED = ("cli_command", "run_finished", "hub_started", "hub_stopped", "page_opened", "message_sent")
_NUMBERS = ("seconds", "duration", "tool_calls", "error_line", "uptime", "runs")
_SUMS = ("seconds", "tool_calls", "uptime", "runs")


def day_of(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def kind_of(event: str, props: dict, hub_dir: Path | None, store: bool) -> tuple[str, dict]:
    """(a short hash naming the kind, the props that define it)."""
    labels = {k: v for k, v in props.items() if k not in _NUMBERS and v is not None}
    text = json.dumps([event, str(hub_dir) if hub_dir else None, bool(store), labels],
                      sort_keys=True, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], labels


def note(where, event: str, props: dict, hub_dir: Path | None, store: bool, ts: float) -> bool:
    """Count one event. True: send it now. False: it is held in a fold."""
    key, labels = kind_of(event, props, hub_dir, store)
    day = day_of(ts)
    verdict: dict = {}

    def change(folds: dict) -> dict:
        nonlocal key, labels
        today = folds.setdefault(day, {})
        if key not in today and sum(1 for r in today.values() if r.get("e") == event) >= MAX_KINDS:
            key, labels = f"{event}:more", {}
        rec = today.setdefault(key, {"e": event, "n": 0})
        rec["n"] += 1
        if rec["n"] <= FIRST:
            verdict["send"] = True
            return folds
        held = rec.get("held")
        if held is None:
            held = rec["held"] = {"event": event, "props": labels, "hub": str(hub_dir) if hub_dir else None,
                                  "store": bool(store), "count": 0, "since": ts, "last": ts, "sums": {}}
        held["count"] += 1
        held["last"] = max(held["last"], ts)
        for name in _SUMS:
            value = props.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                held["sums"][name] = held["sums"].get(name, 0) + value
        seconds = props.get("seconds")
        if isinstance(seconds, (int, float)) and not isinstance(seconds, bool):
            held["max"] = max(held.get("max") or 0, seconds)
        return folds

    if _update(where, change) is None:
        return True  # nowhere to count, not even memory: send it as before
    return bool(verdict)


def due(where, now: float, accept, *, force: bool = False) -> list[dict]:
    """Take the held folds that are due (an hour old, or from a closed day)
    and that ``accept(held)`` allows here. Each comes back as
    ``{"event", "props", "hub", "store", "ts"}`` with its count and sums in
    ``props``; it is no longer held."""
    out: list[dict] = []
    today = day_of(now)
    oldest = day_of(now - KEEP_DAYS * 86400)

    def change(folds: dict) -> dict:
        out.clear()
        for day in sorted(folds):
            recs = folds[day]
            if not isinstance(recs, dict) or day < oldest:
                folds.pop(day, None)
                continue
            for rec in recs.values():
                held = rec.get("held")
                if not held or not (force or day != today or now - held.get("since", now) >= EVERY):
                    continue
                if not accept(held):
                    continue
                props = dict(held.get("props") or {})
                props["count"] = held.get("count", 0)
                props.update({k: round(v, 1) if k in ("seconds", "uptime") else int(v)
                              for k, v in (held.get("sums") or {}).items()})
                if held.get("max") is not None:
                    props["seconds_max"] = held["max"]
                out.append({"event": held["event"], "props": props, "hub": held.get("hub"),
                            "store": bool(held.get("store")), "ts": held.get("last", now)})
                rec.pop("held", None)
            if day != today and not any("held" in r for r in recs.values()):
                folds.pop(day, None)
        return folds

    if _update(where, change) is None:
        return []
    return list(out)


# ---- where the counts are kept ----------------------------------------------------

_memory: dict = {}
_memory_lock = threading.Lock()


def _update(where, change):
    """Apply ``change`` to the folds kept by ``where``, else to this
    process's memory. The new folds, or None."""
    try:
        found = where.update_folds(change)
        if found is not None:
            return found
    except Exception:  # noqa: BLE001
        pass
    try:
        with _memory_lock:
            new = change(_memory.get("folds") or {})
            _memory["folds"] = new
            return new
    except Exception:  # noqa: BLE001
        return None


def reset() -> None:
    """Tests: forget the in-memory folds."""
    with _memory_lock:
        _memory.clear()
