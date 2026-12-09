"""Anonymous usage telemetry: counts that show the founders whether installs
run, reach a first useful answer and keep being used.

On by default, the Agno and Mastra way, and easy to turn off (docs/telemetry.md):
``hubzoid telemetry off``, ``HUBZOID_TELEMETRY=0`` or ``DO_NOT_TRACK=1``.
``HUBZOID_TELEMETRY=log`` prints each event instead of sending it.

Every function here returns at once and never raises. Events carry only the
fields in ``schema.py``: counts, booleans, buckets and values from fixed
lists. No prompt, reply, file, path, name, email or secret.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import fold, schema, sender, state, switch

log = logging.getLogger("hubzoid.telemetry")

DOCS_URL = "https://github.com/hubzoid/hubzoid/blob/main/docs/telemetry.md"
_process_runs = [0]  # finished runs in this process, for hub_stopped (never capped)
_claimed: set[str] = set()
_cache: dict = {}
_cache_lock = threading.Lock()


# ---- status -----------------------------------------------------------------------

def status(hub_dir: Path | None = None, *, store: bool = False) -> switch.Status:
    """The full status, a saved off included (reads the config file)."""
    try:
        values = switch.env(None if store else switch.hub_env(hub_dir))
        current = switch.status(values)
        if not current.on:  # the environment decides first: no file or store is read
            return current
        return switch.status(values, saved_off=state.saved_off(hub_dir, store=store))
    except Exception:  # noqa: BLE001
        return switch.Status("off", "could not read the telemetry settings")


def configure(process: str) -> None:
    """``server`` for a long-lived hub process (2 s exit wait), else ``cli``."""
    try:
        sender.set_process(process)
    except Exception:  # noqa: BLE001
        pass


def dependency_env(hub_dir: Path | None = None) -> dict[str, str]:
    """Environment for tools Hubzoid starts (Claude Code). When Hubzoid's own
    usage counts are off, theirs are turned off too, so one switch covers
    both. Empty when ours are on: the tool's own settings then apply."""
    try:
        if hub_dir is None and os.environ.get("HUBZOID_HUB_DIR"):
            hub_dir = Path(os.environ["HUBZOID_HUB_DIR"])
        store = hub_dir is not None and state.hosted()
        values = switch.env(None if store else switch.hub_env(hub_dir))
        if switch.status(values).on and not _known_off(hub_dir, store):
            return {}
    except Exception:  # noqa: BLE001
        pass
    return {"DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}


def flush(wait: float | None = None) -> None:
    try:
        sender.get().flush(wait)
    except Exception:  # noqa: BLE001
        pass


# ---- events -----------------------------------------------------------------------

def capture(event: str, props, hub_dir: Path | None = None, *, store: bool = False) -> None:
    """Queue one event. ``props`` is a dict, or a function returning one that
    runs on the sender thread (for anything that reads files). ``store``:
    this is a hub process, so the operational store and the hub's environment
    apply."""
    try:
        if event not in schema.EVENTS:
            return
        values = switch.env(None if store else switch.hub_env(hub_dir))
        mode = switch.status(values).mode
        if mode == "off":
            return
        item = (event, props, Path(hub_dir) if hub_dir else None, time.time(), store)
        if mode == "log":
            # Printed on the sender thread too: building an event can read
            # files and the store, which a caller never waits for.
            sender.get().put(("log", item, values))
            return
        sender.get().put(item)
    except Exception as exc:  # noqa: BLE001
        log.debug("telemetry: %s not queued (%s)", event, type(exc).__name__)


def cli_command(command: str, *, subcommand: str | None = None, seconds: float | None = None,
                outcome: str = "ok", error: BaseException | None = None, hub_dir: Path | None = None,
                extra: dict | None = None) -> None:
    # Only the class name and the code location are taken here, on the
    # caller's thread: the exception itself is never queued.
    where, line = schema.error_location(error)
    from . import system

    props = {"command": command, "subcommand": subcommand, "duration": schema.duration(seconds),
             "seconds": seconds, "outcome": outcome, "error_type": schema.error_type(error),
             "error_where": where, "error_line": line, "caller": system.caller(), **(extra or {})}
    capture("cli_command", props, hub_dir)


def hub_started(hub_dir: Path) -> None:
    from . import hub

    capture("hub_started", lambda: hub.facts(Path(hub_dir)), hub_dir, store=True)


def run_finished(hub_dir: Path | None, *, kind: str, trigger: str | None = None,
                 surface: str | None = None, model: str | None = None, outcome: str = "ok",
                 seconds: float | None = None, error: BaseException | None = None,
                 error_type: str | None = None, error_where: str | None = None,
                 error_line: int | None = None, tool_calls: int | None = None,
                 **counts: int | None) -> None:
    """``counts``: an eval run's ``cases``, ``cases_failed``, ``cases_errored``
    and ``judge_errors`` (schema.py)."""
    try:
        _process_runs[0] += 1
        if error is not None and error_where is None:
            error_where, error_line = schema.error_location(error)
        props = {"kind": kind, "trigger": trigger, "surface": surface, "_model": model,
                 "outcome": outcome, "duration": schema.duration(seconds), "seconds": seconds,
                 "error_type": error_type or schema.error_type(error),
                 "error_where": error_where, "error_line": error_line, "tool_calls": tool_calls,
                 **{k: v for k, v in counts.items() if k in schema.EVENTS["run_finished"]}}
        capture("run_finished", props, hub_dir, store=hub_dir is not None)
    except Exception:  # noqa: BLE001
        pass


def hub_stopped(hub_dir: Path, uptime: float) -> None:
    """A hub process stopping cleanly: how long it ran and how many runs it
    finished. One per bridge process; a crash sends nothing."""
    capture("hub_stopped", {"uptime": uptime, "runs": _process_runs[0], "reason": "stopped"},
            hub_dir, store=True)


def milestone(name: str, hub_dir: Path | None = None, *, store: bool = False) -> None:
    if name in schema.MILESTONES:
        capture("milestone", {"name": name}, hub_dir, store=store)


def send_held(hub_dir: Path | None = None, *, store: bool = False, force: bool = False) -> None:
    """Send the repeats held for an hour or more (fold.py). The hub calls this
    hourly; every event sent does it too. ``force``: everything held, now."""
    try:
        values = switch.env(None if store else switch.hub_env(hub_dir))
        if switch.status(values).mode != "on":
            return
        sender.get().put(("held", Path(hub_dir) if hub_dir else None, time.time(), store, force))
    except Exception:  # noqa: BLE001
        pass


# ---- the sender thread's side -----------------------------------------------------

def _process(item) -> tuple[tuple[str, str] | None, list[dict]]:
    """Turn a queued item into ((url, key), the events to post); no events
    when off. The destination comes from the same settings as the switch, so
    a hub's own HUBZOID_TELEMETRY_URL is where its events go."""
    if item[0] == "log":
        _print(item[1], item[2])
        return None, []
    force = False
    if item[0] == "held":
        _tag, hub_dir, ts, store, force = item
        event, props = None, None
    else:
        event, props, hub_dir, ts, store = item
    values = switch.env(None if store else switch.hub_env(hub_dir))
    reads_store = store or state.hosted()
    if not switch.status(values).on or _saved_off(hub_dir, reads_store):
        return None, []
    url, key, _ours = switch.destination(values)
    dest = (url, key)
    # One install per deployment: a CLI command on a hosted hub uses the
    # hub's store too, like the hub itself.
    where = state.for_install(hub_dir if reads_store else None)
    install, created = where.install_id(create=True)
    if not install:
        return None, []
    out: list[dict] = []
    if created and _claim(where, "installed"):
        out.append(_envelope("milestone", {"name": "installed"}, install, hub_dir, ts, values, store))
    if event is None:
        out += _held(where, dest, install, ts, force)
        return _last_check(dest, out, hub_dir, reads_store)
    raw = props() if callable(props) else dict(props)
    if event == "milestone":
        if _claim(where, raw.get("name")):
            out.append(_envelope("milestone", raw, install, hub_dir, ts, values, store))
        return _last_check(dest, out, hub_dir, reads_store)
    resolved = _resolve(event, raw)
    if event not in fold.FOLDED or fold.note(where, event, resolved, hub_dir, store, ts):
        out.append(_envelope(event, resolved, install, hub_dir, ts, values, store))
    # A held repeat still reaches its first-time milestones.
    for name in _follow_ups(event, raw, hub_dir):
        if _claim(where, name):
            out.append(_envelope("milestone", {"name": name}, install, hub_dir, ts, values, store))
    out += _held(where, dest, install, ts, False)
    return _last_check(dest, out, hub_dir, reads_store)


def _held(where, dest, install: str, now: float, force: bool) -> list[dict]:
    """The due folds that go to this destination, as events. A fold for a
    hub or switch that is now off, or that sends elsewhere, stays held."""
    seen: dict = {}

    def accept(held: dict) -> bool:
        key = (held.get("hub"), bool(held.get("store")))
        if key not in seen:
            hub = Path(key[0]) if key[0] else None
            values = switch.env(None if key[1] else switch.hub_env(hub))
            ok = switch.status(values).on and tuple(switch.destination(values)[:2]) == tuple(dest) \
                and not _saved_off(hub, key[1] or state.hosted())
            seen[key] = (ok, values)
        return seen[key][0]

    out = []
    for item in fold.due(where, now, accept, force=force):
        hub = Path(item["hub"]) if item["hub"] else None
        values = seen[(item["hub"], item["store"])][1]
        out.append(_envelope(item["event"], item["props"], install, hub, item["ts"], values, item["store"]))
    return out


def _last_check(dest, events: list[dict], hub_dir: Path | None, store: bool):
    """Right before the post: an off saved while the events were built still
    stops them."""
    if events and state.saved_off(hub_dir, store=store):
        _remember_off(hub_dir, store, "saved")
        return None, []
    return dest, events


def _follow_ups(event: str, raw: dict, hub_dir: Path | None) -> list[str]:
    names: list[str] = []
    if event == "hub_started":
        names.append("first_run")
    elif event == "run_finished":
        if raw.get("trigger") == "schedule":
            names.append("first_schedule_ran")
        if raw.get("outcome") == "ok" and raw.get("kind") in ("chat", "workflow", "task"):
            names.append("first_answer")
            if hub_dir is not None and "first_answer_own_material" not in _claimed:
                from . import hub

                if hub.own_material(hub_dir):
                    names.append("first_answer_own_material")
    return names


def _claim(where, name: str | None) -> bool:
    if not name:
        return False
    key = f"{type(where).__name__}:{name}"
    if key in _claimed:
        return False
    won = where.claim(f"milestone:{name}" if isinstance(where, state.StoreState) else name)
    _claimed.add(key)
    _claimed.add(name)
    return won


def _saved_off(hub_dir: Path | None, store: bool) -> str | None:
    """A saved off, read fresh each time (an "on" is never cached, so an off
    counts at once). An off found is remembered for two seconds."""
    key = ("off", str(hub_dir), store)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and hit[1] and now - hit[0] < 2:
            return hit[1]
    found = state.saved_off(hub_dir, store=store)
    _remember_off(hub_dir, store, found)
    return found


def _remember_off(hub_dir: Path | None, store: bool, found: str | None) -> None:
    with _cache_lock:
        _cache[("off", str(hub_dir), store)] = (time.monotonic(), found)
        _cache[("known", str(hub_dir), store)] = found


def _known_off(hub_dir: Path | None, store: bool) -> bool:
    """Without waiting on a database: the last saved-off state the sender
    thread read, else the user config file alone."""
    with _cache_lock:
        if ("known", str(hub_dir), store) in _cache:
            return bool(_cache[("known", str(hub_dir), store)])
    return bool(state.saved_off(hub_dir, store=False))


def _project_id(hub_dir: Path) -> str | None:
    key = ("project", str(hub_dir))
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    found = state.StoreState(hub_dir).project_id(Path(hub_dir).name)
    if found:
        with _cache_lock:
            _cache[key] = found
    return found


def common(hub_dir: Path | None, values: dict, store: bool) -> dict:
    import platform

    from .. import __version__

    plat = {"darwin": "darwin", "win32": "windows", "cygwin": "windows"}.get(sys.platform,
                                                                              sys.platform)
    from . import system

    out = {
        **system.details(),
        "schema": schema.SCHEMA_VERSION,
        "hubzoid_version": __version__,
        "python": f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}",
        "os": "linux" if plat.startswith("linux") else plat,
        "arch": platform.machine().lower(),
        "mode": "hosted" if state.hosted() else "local",
        "internal": switch.internal(values),
        "ci": bool((values.get("CI") or "").strip()),
    }
    if hub_dir is not None and store:
        out["project_id"] = _project_id(Path(hub_dir))
    return out


def _resolve(event: str, raw: dict) -> dict:
    props = {k: v for k, v in raw.items() if not k.startswith("_")}
    if "_model" in raw:
        provider, model = schema.resolve_model(raw.get("_model"))
        props.setdefault("provider", provider)
        props.setdefault("model", model)
        props.setdefault("runtime", schema.runtime_of(os.environ.get("MODEL")))
    return props


def _envelope(event: str, raw: dict, install: str, hub_dir: Path | None, ts: float, values: dict,
              store: bool) -> dict:
    from .. import __version__

    props = schema.clean(event, {**common(hub_dir, values, store), **_resolve(event, raw)})
    # No person profiles. The destination works out a rough location from the
    # connection and does not store the IP (docs/telemetry.md).
    props.update({"$process_person_profile": False, "$lib": "hubzoid", "$lib_version": __version__})
    return {"event": event, "distinct_id": install, "uuid": str(uuid.uuid4()),
            "timestamp": datetime.fromtimestamp(ts, timezone.utc).isoformat(), "properties": props}


def _print(item, values: dict) -> None:
    """Log mode: the exact event, to stderr, nothing sent or stored."""
    event, props, hub_dir, ts, store = item
    raw = props() if callable(props) else dict(props)
    found = None
    try:
        found = state.for_install(hub_dir if store else None).install_id(create=False)[0]
    except Exception:  # noqa: BLE001
        pass
    body = _envelope(event, raw, found or "(install id, made when sending is on)", hub_dir, ts, values,
                     store)
    body.pop("uuid", None)
    try:
        sys.stderr.write("[hubzoid telemetry] " + json.dumps(body, sort_keys=True) + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass


# ---- notices ----------------------------------------------------------------------

NOTICE = (
    "Hubzoid sends anonymous usage data (commands, runs, versions, errors, rough\n"
    "location) so we can see what works. Never prompts, replies, files, names or keys.\n"
    "See what is sent: hubzoid telemetry show   Turn off: hubzoid telemetry off\n"
    f"Details: {DOCS_URL}"
)
START_LINE = ("Anonymous usage data is on. See what is sent: hubzoid telemetry show. "
              "Turn off: hubzoid telemetry off")


def cli_notice(hub_dir: Path | None = None) -> str | None:
    """The first-use notice, once per install while telemetry is on. Returns
    the text to print, and marks it shown, or None."""
    try:
        if not status(hub_dir).on:
            return None
        files = state.FileState()
        if files.notice_shown() or not files.writable():
            return None
        return NOTICE if files.mark_notice() else None  # busy lock: next time
    except Exception:  # noqa: BLE001
        return None
