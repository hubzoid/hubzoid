"""What a running hub reports: counts at start, and one summary per closed day.

Runs in the bridge on its own daemon thread (never the event loop, never the
default executor), so it cannot slow a request or hold up a shutdown.
Only counts leave: folder listings are counted, never named.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import schema, state

log = logging.getLogger("hubzoid.telemetry")

# The starter's own sample files (hubzoid init). An answer while the hub holds
# only these is an answer from the sample, not from the builder's material.
STARTER_KNOWLEDGE = frozenset({"house-rules.md"})
_IGNORED = frozenset({".gitkeep", ".ds_store", "readme.md"})
_SCAN_CAP = 5000
BACKFILL_DAYS = 7
START_DELAY = 3.0
CHECK_EVERY = 3600.0
_ROW_CAP = 50_000  # usage rows read per day for timing


def _truthy(value) -> bool:
    return (str(value or "")).strip().lower() in ("1", "true", "yes", "on")


def _files(folder: Path | None, patterns: tuple[str, ...] = ("*",), *, recursive: bool = False) -> list[Path]:
    if folder is None or not folder.is_dir():
        return []
    out: list[Path] = []
    for pattern in patterns:
        found = folder.rglob(pattern) if recursive else folder.glob(pattern)
        for path in found:
            if len(out) >= _SCAN_CAP:
                return out
            if path.is_file() and path.name.lower() not in _IGNORED and not path.name.startswith("."):
                out.append(path)
    return out


def _bucket(hub_dir: Path, name: str) -> Path | None:
    from .._fs import resolve_bucket

    try:
        return resolve_bucket(hub_dir, name)
    except Exception:  # noqa: BLE001
        return None


def own_material(hub_dir: Path) -> bool:
    """The hub holds a knowledge file (or a Source collection, which lives
    under knowledge/) that is not one of the starter's samples."""
    for path in _files(_bucket(Path(hub_dir), "knowledge"), recursive=True):
        if path.name.lower() not in STARTER_KNOWLEDGE:
            return True
    return False


def _connectors(hub_dir: Path) -> int:
    """MCP servers in the hub's .mcp.json files (root and connectors/)."""
    paths = [p for p in (hub_dir / ".mcp.json",) if p.is_file()]
    folder = _bucket(hub_dir, "connectors")
    if folder is not None and folder.is_dir():
        paths += [p for p in folder.glob("*.json") if p.is_file()][:50]
        paths += [p for p in folder.glob(".mcp.json") if p.is_file() and p not in paths]
    count = 0
    for path in dict.fromkeys(paths):
        try:
            data = json.loads(path.read_text())
            count += len((data or {}).get("mcpServers") or {})
        except Exception:  # noqa: BLE001
            continue
    return count


def _sandbox(hub_dir: Path) -> bool:
    from ..control import deploy

    for folder in {Path(hub_dir), deploy.root(Path(hub_dir))}:
        path = folder / "sandbox.yaml"
        if path.is_file():
            try:
                import yaml

                data = yaml.safe_load(path.read_text()) or {}
                block = data.get("sandbox", data) if isinstance(data, dict) else {}
                return bool(isinstance(block, dict) and block.get("enabled"))
            except Exception:  # noqa: BLE001
                return False
    return False


def _workflows(folder: Path | None) -> int:
    """Workflow definitions: a top-level .py or .md file, or a folder holding Python."""
    if folder is None or not folder.is_dir():
        return 0
    count = 0
    for path in list(folder.iterdir())[:_SCAN_CAP]:
        if path.name.startswith((".", "_")):
            continue
        if path.is_file() and path.suffix in (".py", ".md") and path.name.lower() != "readme.md":
            count += 1
        elif path.is_dir() and any(path.glob("*.py")):
            count += 1
    return count


def facts(hub_dir: Path) -> dict:
    """The hub_started fields. Counts and booleans only."""
    from . import hub_model

    hub_dir = Path(hub_dir)
    env = os.environ
    model = hub_model(hub_dir) or "claude-local"
    provider, _model = schema.resolve_model(model)
    skills = _bucket(hub_dir, "skills")
    skill_count = 0
    if skills is not None and skills.is_dir():
        skill_count = sum(1 for p in skills.iterdir() if (p.is_dir() and (p / "SKILL.md").is_file())
                          or (p.is_file() and p.suffix == ".md"))
    return {
        "agents": len(_files(_bucket(hub_dir, "agents"), ("*.md",))) + (1 if (hub_dir / "AGENTS.md").is_file() else 0),
        "skills": skill_count,
        "workflows": _workflows(_bucket(hub_dir, "workflows")),
        "schedules": len(_files(_bucket(hub_dir, "schedule"), ("*.md",))),
        "evals": len(_files(_bucket(hub_dir, "evals"), ("*.md",))),
        "knowledge_files": len(_files(_bucket(hub_dir, "knowledge"), recursive=True)),
        "connectors": _connectors(hub_dir),
        "tools": len(_files(_bucket(hub_dir, "tools_local"), ("*.py", "*.sh", "*.js", "*.ts"))),
        "runtime": schema.runtime_of(model),
        "provider": provider,
        "sign_in": _truthy(env.get("HUBZOID_AUTH")),
        "mcp_server": _truthy(env.get("MCP_SERVER")),
        "postgres": (env.get("DATABASE_URL") or "").startswith(("postgres", "postgresql")),
        "sandbox": _sandbox(hub_dir),
        "slack": bool(env.get("SLACK_BOT_TOKEN")),
        "whatsapp": bool(env.get("WHATSAPP_TOKEN")),
        "telegram": bool(env.get("TELEGRAM_BOT_TOKEN")),
        "email": _truthy(env.get("HUBZOID_EMAIL_DELIVERY")),
        "gateway": env.get("HUBZOID_GATEWAY") == "1",
        "own_material": own_material(hub_dir),
        "model_ready": model_ready(hub_dir, model),
    }


def model_ready(hub_dir: Path, model: str) -> bool | None:
    """Whether the hub's model has its sign-in or key, as ``hubzoid doctor``'s
    ``model.credentials`` finds it: a signed-in Claude Code or Codex, or the
    provider's key. None when it could not be checked. No model call, and
    nothing leaves the machine: Bedrock's check asks AWS, so it is None there."""
    try:
        from .. import bedrock, doctor, runtime as runtime_lib

        if bedrock.is_bedrock(model):
            return None
        if runtime_lib.classify(model).engine == "codex":
            return doctor._codex_model(model).status == "ok"
        check = doctor._model(hub_dir, model)
        return None if check.status == "warn" else check.status == "ok"
    except Exception:  # noqa: BLE001
        return None


# ---- daily summary ----------------------------------------------------------------

def _day_bounds(day: datetime) -> tuple[float, float]:
    start = datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def summary(hub_dir: Path, day: datetime) -> dict | None:
    """One closed UTC day for this hub, counted in SQL, or None when the hub
    did nothing that day."""
    from sqlalchemy import text

    from .. import db

    hub_dir = Path(hub_dir)
    since, until = _day_bounds(day)
    engine = db.operational_engine(hub_dir)
    hub = hub_dir.name
    params = {"hub": hub, "since": since, "until": until}
    where = "hub = :hub AND ts >= :since AND ts < :until"
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT COUNT(*) AS calls, "
            "COUNT(DISTINCT CASE WHEN subject LIKE 'workflow:%' THEN NULL ELSE subject END) AS people, "
            "SUM(CASE WHEN kind = 'chat' THEN 1 ELSE 0 END) AS chat_turns, "
            "SUM(CASE WHEN kind = 'chat' AND status <> 'ok' THEN 1 ELSE 0 END) AS chat_errors, "
            "SUM(CASE WHEN surface = 'workflow' THEN 1 ELSE 0 END) AS workflow_calls, "
            "SUM(CASE WHEN surface = 'workflow' AND status <> 'ok' THEN 1 ELSE 0 END) AS workflow_errors, "
            "SUM(CASE WHEN origin = 'schedule' THEN 1 ELSE 0 END) AS scheduled_calls, "
            "SUM(CASE WHEN origin = 'mcp' OR surface = 'mcp' THEN 1 ELSE 0 END) AS mcp_calls, "
            "SUM(CASE WHEN origin = 'eval' OR kind = 'eval' THEN 1 ELSE 0 END) AS eval_calls "
            f"FROM hz_usage WHERE {where}"), params).mappings().first()
        models = conn.execute(text(
            "SELECT model, SUM(COALESCE(input_tokens, 0)) AS inp, SUM(COALESCE(output_tokens, 0)) AS outp, "
            "SUM(COALESCE(cache_read_tokens, 0)) AS cache "
            f"FROM hz_usage WHERE {where} GROUP BY model"), params).all()
        # Timing, in Python so SQLite and Postgres agree (no MEDIAN in SQLite).
        hours: set[int] = set()
        firsts: list[int] = []
        turns: list[int] = []
        for ts, kind, status, dur, first in conn.execute(text(
                "SELECT ts, kind, status, duration_ms, first_token_ms "
                f"FROM hz_usage WHERE {where} LIMIT {_ROW_CAP}"), params):
            hours.add(int(float(ts) // 3600))
            if kind == "chat" and status == "ok":
                if first is not None:
                    firsts.append(int(first))
                if dur is not None:
                    turns.append(int(dur))
        changes = {"applied": 0, "rejected": 0}
        try:
            for status, count in conn.execute(text(
                    "SELECT status, COUNT(*) FROM hz_hub_changes WHERE hub_id = :hub_id "
                    "AND updated_at >= :since AND updated_at < :until AND status IN ('applied', 'rejected') "
                    "GROUP BY status"), {"hub_id": hub.lower(), "since": since, "until": until}).all():
                changes[status] = int(count or 0)
        except Exception:  # noqa: BLE001 - an older store without the table
            pass
    calls = int((row or {}).get("calls") or 0)
    if not calls and not any(changes.values()):
        return None
    from ..usage import _percentile

    tokens: dict[tuple, list[int]] = {}
    for model, inp, outp, cache in models:
        provider, name = schema.resolve_model(model)
        key = (provider or "other", name or "other")
        acc = tokens.setdefault(key, [0, 0, 0])
        acc[0] += int(inp or 0)
        acc[1] += int(outp or 0)
        acc[2] += int(cache or 0)
    median_turn = _percentile(sorted(turns), 50)
    out = {k: int((row or {}).get(k) or 0) for k in ("chat_turns", "chat_errors", "workflow_calls",
                                                       "workflow_errors", "scheduled_calls", "mcp_calls",
                                                       "eval_calls")}
    out.update(day=start_day(day), people=schema.people(int((row or {}).get("people") or 0)),
               changes_applied=changes["applied"], changes_rejected=changes["rejected"],
               active_hours=len(hours), median_first_token_ms=_percentile(sorted(firsts), 50),
               median_chat_seconds=None if median_turn is None else median_turn / 1000,
               tokens=[{"provider": p, "model": m, "input": i, "output": o, "cache_read": c}
                       for (p, m), (i, o, c) in sorted(tokens.items())])
    return out


def start_day(day: datetime) -> str:
    return day.strftime("%Y-%m-%d")


def send_closed_days(hub_dir: Path, *, now: datetime | None = None) -> int:
    """Send each unsent closed day (up to a week back). The first process to
    claim a day in the shared store sends it, so several bridges of one
    deployment send one summary. A claimed day is never sent twice, even if
    its send was lost."""
    from . import _project_id, capture, status

    hub_dir = Path(hub_dir)
    if not status(hub_dir, store=True).on:
        return 0
    project = _project_id(hub_dir)
    if not project:
        return 0
    store = state.StoreState(hub_dir)
    today = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    sent = 0
    for back in range(BACKFILL_DAYS, 0, -1):
        day = today - timedelta(days=back)
        key = f"day:{project[:8]}:{start_day(day)}"
        if store.seen(key):
            continue
        props = summary(hub_dir, day)
        if props is None:
            continue
        if store.claim(key):
            capture("daily_summary", props, hub_dir, store=True)
            sent += 1
    return sent


# ---- the bridge loop --------------------------------------------------------------

class HubLoop:
    """Started by the bridge: the start line, hub_started, then once an hour
    the daily summaries and the repeats held back (fold.py)."""

    def __init__(self, hub_dir: Path):
        self.hub_dir = Path(hub_dir)
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.started = time.monotonic()
        self._start_lock = threading.RLock()  # a stop signal can arrive while it is held
        self._start_sent = False
        self._stop_sent = False

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="hubzoid-telemetry-hub", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """Called first in the bridge's shutdown: queue hub_stopped (the send
        happens in the exit flush), then end the loop. A hub that stops
        before its delayed hub_started went out (a restart loop, a deploy
        replaced within seconds) sends hub_started first, so every
        hub_stopped has its start."""
        self.stop_event.set()
        try:
            from . import hub_stopped

            self._send_start()
            with self._start_lock:  # queued under it, so a second stop() flushes after it
                if self._stop_sent:
                    return  # queued already, when the stop signal arrived
                hub_stopped(self.hub_dir, time.monotonic() - self.started)
                self._stop_sent = True
        except Exception:  # noqa: BLE001
            pass

    def on_stop_signal(self) -> None:
        """Queue hub_stopped as soon as the process is asked to stop. A web
        app tab keeps a connection open, and a hub that waits for it can be
        killed before its shutdown runs, which would lose the event. The
        sender thread posts it meanwhile; the shutdown's stop() adds nothing."""
        self.stop()

    def _send_start(self) -> None:
        """Queue hub_started once, from the loop or from stop(), whichever is
        first. Queued under the lock, so a stop() that finds it sent queues
        hub_stopped after it."""
        from . import hub_started

        with self._start_lock:
            if self._start_sent:
                return
            hub_started(self.hub_dir)
            self._start_sent = True

    def drain(self) -> None:
        """Wait at most two seconds for queued events (hub_stopped) to go out."""
        try:
            from . import flush

            flush(2.0)
        except Exception:  # noqa: BLE001
            pass

    def _run(self) -> None:
        from . import START_LINE, configure, status

        try:
            configure("server")
            current = status(self.hub_dir, store=True)
            if current.on:
                log.warning(START_LINE)
            elif current.mode == "log":
                log.warning("Usage telemetry is in log mode: events are printed, never sent.")
            if self.stop_event.wait(START_DELAY):
                return  # stop() sends the start with the stop
            self._send_start()
        except Exception as exc:  # noqa: BLE001
            log.debug("telemetry: start report skipped (%s)", type(exc).__name__)
        while not self.stop_event.is_set():
            try:
                send_closed_days(self.hub_dir)
            except Exception as exc:  # noqa: BLE001
                log.debug("telemetry: daily summary skipped (%s)", type(exc).__name__)
            from . import send_held

            send_held(self.hub_dir, store=True)  # repeats held an hour or more
            if self.stop_event.wait(CHECK_EVERY):
                return
