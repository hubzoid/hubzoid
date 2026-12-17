"""Scheduled tasks — declaration + state for `<hub>/schedule/*.md`.

A hub declares background jobs as markdown files, exactly like `knowledge/`
and `skills/`: frontmatter says *when* (5-field cron) and *what the run may
touch* (commit paths); the body is the agent's instructions in plain English.
Hubzoid owns the mechanism (this module + `scheduler.py` + `schedule_runner.py`);
the hub owns the policy (the md files).

Three layers, mirroring Claude Code's cron system:

  * **declaration / state (this module)** — parse cron expressions, discover
    and validate `schedule/*.md`, persist per-task fire anchors in
    `<hub>/.hubzoid/schedule-state.json`.
  * **scheduler (`scheduler.py`)** — the in-process tick loop that decides
    *when* to fire (idle-gated, missed-run catch-up) and queues each due task on
    the hub's DBOS engine (`workflows/markdown.py`), which runs one markdown task
    at a time per hub.
  * **execution (`schedule_runner.py`)** — the round harness that runs a
    task's instructions through the hub's own Runtime until done.

Due-ness model (same trick as Claude Code's `lastFiredAt ?? createdAt`):
each task's next fire is computed from its **anchor** — `last_fired_at` if it
has ever fired, else `first_seen_at` (stamped when the task file is first
discovered). A task is due when that next-fire time is in the past. This gives
missed-run catch-up for free: if the process was down across a scheduled
match, the anchor is old, the next fire computes in the past, and the task
fires once on the next tick — never N times for N missed matches.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import frontmatter
from ._fs import resolve_bucket
from .read_once import forget, per_file, per_request

log = logging.getLogger("hubzoid.schedule")

STATE_DIRNAME = ".hubzoid"
STATE_FILENAME = "schedule-state.json"
MISSED_LOG_DAYS = 31         # how long a task's missed_log keeps its entries
_STATE_LOCK = threading.Lock()   # the file lock below covers other processes

# Frontmatter defaults. Kept here so the CLI, docs and tests agree.
DEFAULT_TIMEOUT = 1800      # seconds per round
DEFAULT_MAX_ROUNDS = 10     # fresh-context rounds per run
DEFAULT_MAX_TURNS = 40      # agent turns within one round


# ---------------------------------------------------------------------------
# Cron: 5-field expressions, local time.
# ---------------------------------------------------------------------------
# Supported syntax per field: "*", "*/N", "A", "A-B", "A-B/N", comma lists.
# Numeric only (no JAN/MON names). Day-of-week: 0=Sunday..6=Saturday, 7=Sunday.
# Standard cron quirk preserved: when BOTH day-of-month and day-of-week are
# restricted, a day matches if EITHER matches (OR); otherwise both must (AND
# with the unrestricted one trivially true).

_FIELD_BOUNDS = (
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day-of-month", 1, 31),
    ("month", 1, 12),
    ("day-of-week", 0, 7),
)


@dataclass(frozen=True)
class CronExpr:
    raw: str
    minutes: frozenset[int]
    hours: frozenset[int]
    doms: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]          # normalized: 0=Sunday..6=Saturday
    dom_star: bool
    dow_star: bool


def _parse_field(spec: str, name: str, lo: int, hi: int) -> tuple[frozenset[int], bool]:
    """Parse one cron field into (allowed values, was-a-plain-star)."""
    values: set[int] = set()
    is_star = spec.strip() == "*"
    for part in spec.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"{name}: empty list element in {spec!r}")
        step = 1
        if "/" in part:
            rng, _, step_s = part.partition("/")
            if not step_s.isdigit() or int(step_s) < 1:
                raise ValueError(f"{name}: bad step in {part!r}")
            step = int(step_s)
        else:
            rng = part
        if rng == "*":
            start, end = lo, hi
        elif "-" in rng:
            a, _, b = rng.partition("-")
            if not (a.strip().lstrip("-").isdigit() and b.strip().isdigit()):
                raise ValueError(f"{name}: bad range {part!r}")
            start, end = int(a), int(b)
        else:
            if not rng.strip().lstrip("-").isdigit():
                raise ValueError(f"{name}: bad value {part!r}")
            start = end = int(rng)
        if start < lo or end > hi or start > end:
            raise ValueError(f"{name}: {part!r} out of range {lo}-{hi}")
        values.update(range(start, end + 1, step))
    if name == "day-of-week" and 7 in values:   # 7 is Sunday, same as 0
        values.discard(7)
        values.add(0)
    return frozenset(values), is_star


def parse_cron(expr: str) -> CronExpr:
    """Parse a standard 5-field cron expression. Raises ValueError on junk."""
    fields = str(expr).split()
    if len(fields) != 5:
        raise ValueError(
            f"cron expression must have 5 fields (minute hour day-of-month "
            f"month day-of-week), got {len(fields)}: {expr!r}"
        )
    parsed: list[tuple[frozenset[int], bool]] = [
        _parse_field(f, name, lo, hi)
        for f, (name, lo, hi) in zip(fields, _FIELD_BOUNDS)
    ]
    return CronExpr(
        raw=str(expr).strip(),
        minutes=parsed[0][0],
        hours=parsed[1][0],
        doms=parsed[2][0],
        months=parsed[3][0],
        dows=parsed[4][0],
        dom_star=parsed[2][1],
        dow_star=parsed[4][1],
    )


def _day_matches(c: CronExpr, d: datetime) -> bool:
    if d.month not in c.months:
        return False
    dom_ok = d.day in c.doms
    dow_ok = ((d.weekday() + 1) % 7) in c.dows   # python Mon=0 -> cron Sun=0
    if c.dom_star and c.dow_star:
        return True
    if c.dom_star:
        return dow_ok
    if c.dow_star:
        return dom_ok
    return dom_ok or dow_ok                       # both restricted: cron ORs them


def next_fire(c: CronExpr, after: datetime) -> datetime | None:
    """First matching wall-clock minute strictly after `after` (local, naive).

    Scans day-by-day (cheap: day match is checked once per day, then only the
    allowed hours/minutes are enumerated) up to ~2 years out, which covers
    every satisfiable 5-field expression; returns None for the unsatisfiable
    leftovers (e.g. Feb 30).
    """
    t = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    hours = sorted(c.hours)
    minutes = sorted(c.minutes)
    for _ in range(366 * 2 + 1):
        if _day_matches(c, t):
            for h in hours:
                if h < t.hour:
                    continue
                for m in minutes:
                    if h == t.hour and m < t.minute:
                        continue
                    return t.replace(hour=h, minute=m)
        t = (t + timedelta(days=1)).replace(hour=0, minute=0)
    return None


def cron_to_human(c: CronExpr) -> str:
    """Tiny best-effort humanization for `schedule list` output."""
    raw = c.raw
    m, h, dom, mon, dow = raw.split()
    days = {0: "Sun", 1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri", 6: "Sat"}
    if dom == "*" and mon == "*" and dow == "*":
        if h == "*" and m.startswith("*/"):
            return f"every {m[2:]} min"
        if h == "*" and m.isdigit():
            return f"hourly at :{int(m):02d}"
        if h.isdigit() and m.isdigit():
            return f"daily at {int(h):02d}:{int(m):02d}"
    if dom == "*" and mon == "*" and dow.isdigit() and h.isdigit() and m.isdigit():
        return f"{days.get(int(dow) % 7, dow)} at {int(h):02d}:{int(m):02d}"
    return raw


# ---------------------------------------------------------------------------
# Task declaration: <hub>/schedule/*.md
# ---------------------------------------------------------------------------
@dataclass
class ScheduledTask:
    name: str                                   # filename stem, the task id
    schedule: str                               # raw cron string ("" for webhook-triggered)
    cron: CronExpr | None                       # None for a webhook-triggered task
    body: str                                   # the agent's instructions
    on_webhook: str | None = None               # webhook endpoint name that fires this task
    timeout: int = DEFAULT_TIMEOUT              # seconds per round
    max_rounds: int = DEFAULT_MAX_ROUNDS
    max_turns: int = DEFAULT_MAX_TURNS
    write: list[str] = field(default_factory=list)    # extra writable hub paths
    commit: list[str] = field(default_factory=list)   # hub-relative paths
    push: bool = False
    enabled: bool = True
    model: str | None = None                    # per-task model override (LLM tasks)
    run: list[str] | None = None                # plain-cron command; None = LLM task
    run_shell: bool = False                      # run[0] is a shell command line, not argv
    source_path: Path | None = None
    alert_to: list[dict[str, str]] | None = None
    run_as: str | None = None                   # account email the run acts as
    publish_artifacts: bool = False              # offer the publish_artifact tool
    send_email: bool = False                     # offer the send_email tool (to the run's account)
    state_rel: str | None = None                 # per-person scratch, set per run
    run_identity: dict | None = None             # RunIdentity.to_dict(), set per run
    run_id: str | None = None                    # the DBOS run id, set per run

    @property
    def is_script(self) -> bool:
        """A plain-cron task runs a command (`run:`), not the LLM harness."""
        return self.run is not None

    @property
    def is_webhook(self) -> bool:
        """A webhook-triggered task fires when an event lands, not on a cron."""
        return self.on_webhook is not None

    @property
    def scratch_rel(self) -> str:
        """Hub-relative scratch dir the task may always write (state, notes).
        Per person: a run acting as someone other than the folder's first user
        gets its own (`workflows.identity.markdown_scratch`)."""
        return self.state_rel or f"{STATE_DIRNAME}/schedule/{self.name}"

    def writable_paths(self) -> list[str]:
        """Hub-relative paths the run may modify.

        `commit:` paths are implicitly writable; `write:` adds writable paths
        that are NOT auto-committed (review-the-diff-by-hand mode); the task's
        scratch dir is always writable.
        """
        seen: dict[str, None] = {}
        for p in [*self.write, *self.commit, self.scratch_rel]:
            seen.setdefault(p)
        return list(seen)


_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _validate_rel_path(raw: Any) -> str:
    """A commit path must stay inside the hub: relative, no `..`, non-empty."""
    p = str(raw).strip().strip("/")
    if not p:
        raise ValueError("empty path")
    if Path(p).is_absolute() or ".." in Path(p).parts:
        raise ValueError(f"path must be hub-relative without '..': {raw!r}")
    return p


def _parse_task(path: Path) -> ScheduledTask:
    # A copy each time: a run sets its own fields (run_id, state_rel...) on its task.
    return copy.copy(_parsed_task(path))


@per_file
def _parsed_task(path: Path) -> ScheduledTask:
    """One task file, parsed again only when it changes."""
    fm, body = frontmatter.read(path)
    name = path.stem
    if not _NAME_RE.match(name):
        raise ValueError(f"task filename {name!r} must be alphanumeric/._-")
    on_webhook = _parse_on_webhook(fm.get("on_webhook"))
    raw_schedule = fm.get("schedule")
    # A task is triggered EITHER by a cron (`schedule:`) OR by a webhook event
    # (`on_webhook:`), never both — two triggers on one task is ambiguous.
    if on_webhook is not None and raw_schedule:
        raise ValueError(
            "a task is triggered by `schedule:` (cron) OR `on_webhook:` (event), "
            "not both — remove one"
        )
    if on_webhook is None:
        if not raw_schedule:
            raise ValueError(
                "missing trigger: give `schedule:` (5-field cron) or "
                "`on_webhook:` (a webhook endpoint name) in frontmatter"
            )
        cron: CronExpr | None = parse_cron(str(raw_schedule))
        if next_fire(cron, datetime.now()) is None:
            raise ValueError(f"cron {raw_schedule!r} never matches a real date")
    else:
        cron = None
        raw_schedule = ""

    run, run_shell = _parse_run(fm.get("run"))
    # A plain-cron (`run:`) task runs a command, not the LLM — its body is
    # optional documentation. An LLM task must have instructions.
    if run is None and not body.strip():
        raise ValueError("task body is empty — write the instructions below the frontmatter")

    def _int(key: str, default: int) -> int:
        v = fm.get(key, default)
        if not isinstance(v, int) or isinstance(v, bool) or v < 1:
            raise ValueError(f"`{key}:` must be a positive integer, got {v!r}")
        return v

    def _paths(key: str) -> list[str]:
        raw = fm.get(key) or []
        if isinstance(raw, str):
            raw = [raw]
        if not isinstance(raw, list):
            raise ValueError(f"`{key}:` must be a path or list of hub-relative paths")
        return [_validate_rel_path(p) for p in raw]

    write = _paths("write")
    commit = _paths("commit")

    push = bool(fm.get("push", False))
    if push and not commit:
        raise ValueError("`push: true` needs `commit:` paths — nothing to push otherwise")

    model = fm.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip()):
        raise ValueError("`model:` must be a non-empty string (e.g. claude-local/opus)")

    from .workflows.events import validate_destinations
    validate_destinations(fm.get("alert_to"))
    run_as = fm.get("run_as")
    if run_as is not None:
        from .workflows.identity import validate_run_as

        run_as = validate_run_as(run_as)

    def _flag(key: str) -> bool:
        v = fm.get(key, False)
        if not isinstance(v, bool):
            raise ValueError(f"`{key}:` must be true or false")
        return v

    publish_artifacts = _flag("publish_artifacts")
    send_email = _flag("send_email")
    if (publish_artifacts or send_email) and run is not None:
        raise ValueError("`publish_artifacts:`/`send_email:` offer tools to the agent; a `run:` "
                         "script task has no agent (a script uses the Python workflow API)")

    return ScheduledTask(
        name=name,
        schedule=str(raw_schedule).strip(),
        cron=cron,
        body=body,
        on_webhook=on_webhook,
        timeout=_int("timeout", DEFAULT_TIMEOUT),
        max_rounds=_int("max_rounds", DEFAULT_MAX_ROUNDS),
        max_turns=_int("max_turns", DEFAULT_MAX_TURNS),
        write=write,
        commit=commit,
        push=push,
        enabled=bool(fm.get("enabled", True)),
        model=(model.strip() if isinstance(model, str) else None),
        run=run,
        run_shell=run_shell,
        source_path=path,
        run_as=run_as,
        alert_to=fm.get("alert_to"),
        publish_artifacts=publish_artifacts,
        send_email=send_email,
    )


def _webhook_slug(text: str) -> str:
    """URL-safe endpoint segment, matching WEBHOOK_INBOUND_NAME's slugging so the
    task's `on_webhook:` value lines up with the inbox folder the receiver writes."""
    out = "".join(c if c.isalnum() else "-" for c in str(text).strip().lower())
    while "--" in out:
        out = out.replace("--", "-")
    return out.strip("-")


def _parse_on_webhook(raw: Any) -> str | None:
    """Parse the `on_webhook:` frontmatter into an endpoint name, or None.

    Accepted forms:
      * absent / false / null  -> None (the task is cron-triggered).
      * ``true``               -> the default endpoint name ``webhook``.
      * a string               -> that endpoint name (slugified to match the
                                  receiver's WEBHOOK_INBOUND_NAME).
    """
    if raw is None or raw is False:
        return None
    if raw is True:
        return "webhook"
    if isinstance(raw, str):
        name = _webhook_slug(raw)
        if not name:
            raise ValueError("`on_webhook:` is empty — name the webhook endpoint (or use `true`)")
        return name
    raise ValueError("`on_webhook:` must be a webhook endpoint name, or `true` for the default")


def _parse_run(raw: Any) -> tuple[list[str] | None, bool]:
    """Parse the `run:` frontmatter into (command, is_shell).

    Two accepted forms:
      * a string  -> a shell command line (crontab-style: pipes, `&&`, env all
        work). Returns (["<the line>"], True).
      * a list    -> argv executed directly with NO shell (safer, no word
        splitting). Returns (["arg0", "arg1", ...], False).

    Returns (None, False) when `run:` is absent — the task is an LLM task.
    """
    if raw is None:
        return None, False
    if isinstance(raw, str):
        if not raw.strip():
            raise ValueError("`run:` command string is empty")
        return [raw.strip()], True
    if isinstance(raw, list):
        argv: list[str] = []
        for a in raw:
            # Require quoted strings: an unquoted YAML scalar (true, 3.10) would
            # str() to a surprising token ("True", "3.1"). Reject rather than guess.
            if not isinstance(a, str):
                raise ValueError(
                    f"`run:` argv items must be quoted strings, got {a!r} "
                    "(quote it: - \"...\")"
                )
            argv.append(a)
        if not argv or not any(a.strip() for a in argv):
            raise ValueError("`run:` argv list is empty")
        return argv, False
    raise ValueError("`run:` must be a shell command string or an argv list")


def load_tasks(hub_dir: Path) -> tuple[list[ScheduledTask], list[str]]:
    """Discover and parse every task under `<hub>/schedule/`.

    Returns (tasks, problems). A malformed file becomes a problem string and
    is skipped — one bad task must never take down the scheduler or hide the
    good tasks. Disabled tasks ARE returned (callers filter on `.enabled`)
    so `schedule list` can show them.
    """
    sdir = resolve_bucket(Path(hub_dir), "schedule")
    tasks: list[ScheduledTask] = []
    problems: list[str] = []
    if sdir is None:
        return tasks, problems
    for path in sorted(sdir.glob("*.md"), key=lambda p: p.name.lower()):
        if path.name.startswith(".") or path.name.lower() == "readme.md":
            continue
        try:
            tasks.append(_parse_task(path))
        except (ValueError, OSError) as exc:
            problems.append(f"{path.name}: {exc}")
            log.warning("schedule: skipping %s: %s", path.name, exc)
    return tasks, problems


# ---------------------------------------------------------------------------
# Fire-state: <hub>/.hubzoid/schedule-state.json
# ---------------------------------------------------------------------------
def _load_state(path: Path) -> dict[str, dict[str, Any]]:
    if path.is_file():
        try:
            data = json.loads(path.read_text())
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("schedule-state unreadable (%s); starting fresh", exc)
    return {}


@per_request
def _saved_state(path: Path) -> dict[str, dict[str, Any]]:
    """The fire-state file, read once per request: a page listing many tasks
    reads it once, not once per task. ``ScheduleState._write`` empties it."""
    return _load_state(path)


class ScheduleState:
    """Per-task anchors. Shape:

        { "<task>": { "first_seen_at": epoch, "last_fired_at": epoch,
                      "last_result": "done|incomplete|error",
                      "last_run_log": "<path>",
                      "missed_log": [["<iso utc>", <slots skipped>], ...],
                      "...iso mirrors..." } }

    Epoch seconds are authoritative; `*_iso` keys are human mirrors for anyone
    cat-ing the file on a server. `missed_log` has one entry per catch-up run
    that stood in for more than one cron slot, kept for `MISSED_LOG_DAYS`.

    The scheduler and the run executor write this file from different threads
    (and a manual `hubzoid schedule run` from another process), so every
    read-modify-write holds a lock and writes through its own temp file.
    """

    def __init__(self, hub_dir: Path):
        self.hub_dir = Path(hub_dir)
        from .datadir import state

        self.path = state(self.hub_dir) / STATE_FILENAME

    def _read(self) -> dict[str, dict[str, Any]]:
        return _load_state(self.path)

    @contextmanager
    def _locked(self):
        """Serialize read-modify-write across threads and processes."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _STATE_LOCK, open(self.path.with_name(STATE_FILENAME + ".lock"), "a") as fh:
            from . import _file_lock
            _file_lock.lock(fh)
            try:
                yield
            finally:
                _file_lock.unlock(fh)

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=STATE_FILENAME + ".",
                                   suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps(data, indent=2))
            os.replace(tmp, self.path)      # atomic on POSIX
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        forget()  # a later read in this request sees the change

    def get(self, task_name: str) -> dict[str, Any]:
        return copy.deepcopy(_saved_state(self.path).get(task_name, {}))

    def record_seen(self, task_name: str, now: datetime) -> None:
        """Stamp first_seen_at once. A task discovered now anchors *now* — it
        fires at its next future match, not retroactively on install."""
        with self._locked():
            data = self._read()
            entry = data.setdefault(task_name, {})
            if "first_seen_at" not in entry:
                entry["first_seen_at"] = now.timestamp()
                entry["first_seen_iso"] = now.isoformat(timespec="seconds")
                self._write(data)

    def record_fired(self, task_name: str, when: datetime, *,
                     result: str, run_log: str | None = None, missed: int = 0) -> None:
        """Stamp a fire. `missed` > 0 adds a `missed_log` entry: the cron slots
        this catch-up run stood in for beyond its own."""
        with self._locked():
            data = self._read()
            entry = data.setdefault(task_name, {})
            entry["last_fired_at"] = when.timestamp()
            entry["last_fired_iso"] = when.isoformat(timespec="seconds")
            entry["last_result"] = result
            if run_log:
                entry["last_run_log"] = run_log
            if missed or "missed_log" in entry:
                at = when.astimezone(timezone.utc)
                kept = [e for e in entry.get("missed_log") or []
                        if _within(e, at - timedelta(days=MISSED_LOG_DAYS))]
                if missed:
                    kept.append([at.isoformat(timespec="seconds"), int(missed)])
                entry["missed_log"] = kept
            self._write(data)

    def anchor(self, task_name: str) -> datetime | None:
        entry = self.get(task_name)
        ts = entry.get("last_fired_at") or entry.get("first_seen_at")
        return datetime.fromtimestamp(ts) if ts else None


def _within(entry: Any, cutoff: datetime) -> bool:
    """Whether a `missed_log` entry is well formed and not older than `cutoff`."""
    try:
        at = datetime.fromisoformat(entry[0])
        return at.tzinfo is not None and at >= cutoff
    except (TypeError, ValueError, IndexError, KeyError):
        return False


def missed_slots(task: ScheduledTask, due_at: datetime, now: datetime) -> int:
    """Cron matches after `due_at` up to `now`: the slots one catch-up run for
    `due_at` stands in for. 0 in normal operation. Capped so a long downtime
    under an every-minute cron cannot spin."""
    if task.cron is None:
        return 0
    count = 0
    nxt = next_fire(task.cron, due_at)
    while nxt is not None and nxt <= now and count < 100_000:
        count += 1
        nxt = next_fire(task.cron, nxt)
    return count


def next_fire_for(task: ScheduledTask, state: ScheduleState,
                  now: datetime | None = None) -> datetime | None:
    """Next fire computed from the task's anchor (see module docstring).

    Side effect: stamps first_seen_at for never-seen tasks so their anchor
    starts now (no retroactive fire on first discovery). A webhook-triggered
    task has no cron, so this returns None — its due-ness is event-driven.
    """
    if task.cron is None:
        return None
    now = now or datetime.now()
    anchor = state.anchor(task.name)
    if anchor is None:
        state.record_seen(task.name, now)
        anchor = now
    return next_fire(task.cron, anchor)


def has_pending_webhook_events(task: ScheduledTask, hub_dir: Path) -> bool:
    """Whether a webhook-triggered task has unprocessed events waiting."""
    if not task.on_webhook:
        return False
    from .inbound.webhook import pending_events   # stdlib-only import, kept lazy
    return bool(pending_events(hub_dir, task.on_webhook))


def is_due(task: ScheduledTask, state: ScheduleState,
           now: datetime | None = None, *, hub_dir: Path | None = None) -> bool:
    # A webhook-triggered task is due whenever an event is waiting in its inbox.
    # The scheduler archives handled events after a successful run, so a drained
    # inbox is not due (see scheduler._fire / inbound.webhook.archive_events).
    # `getattr` keeps this working for the eval stand-in (`_Schedulable`), which
    # carries only name+cron and is never webhook-triggered.
    if getattr(task, "is_webhook", False):
        return hub_dir is not None and has_pending_webhook_events(task, hub_dir)
    now = now or datetime.now()
    nxt = next_fire_for(task, state, now)
    return nxt is not None and nxt <= now
