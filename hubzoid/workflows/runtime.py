# Hubzoid workflows. Apache-2.0 licensed like the rest of the repository.
"""The DBOS execution layer: `@workflow`, `@step`, and the in-zone dispatcher.

DBOS is the durable-execution engine, embedded (no server). It is invisible to
the author, who only writes `@workflow` / `@step` / `hub`. DBOS owns execution history in a per-hub SQLite database (or shared Postgres);
access, workflow state and configuration share the deployment operational store.

Boot order (server lifespan or CLI):
    init(hub_dir)              # construct the DBOS singleton over the hub DB
    load_workflows(hub_dir)    # import workflows/<name>/*.py (applies @workflow)
    launch()                   # DBOS.launch()
    # then a per-minute dispatcher calls tick() to fire due workflows

Durability is at-least-once, not exactly-once: a completed step is resumed from
its checkpoint on restart; an interrupted step can re-run, so side effects must
be idempotent.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import sys
import threading
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from datetime import timezone as utc_timezone
from pathlib import Path
from typing import Any, Callable

from .. import db
from ..read_once import per_file
from . import context

log = logging.getLogger("hubzoid.workflows")

_DBOS = None  # the DBOS class, imported lazily
_INITED = False
_LAUNCHED = False
_HUB_DIR: Path | None = None
_HUB_NAME: str = ""
_ENGINE: Any = None
_QUEUE = None  # code workflows: one run at a time per workflow, optional hub cap
_MD_QUEUE = None  # markdown schedule tasks + scheduled evals: one at a time per hub
_OWNER = None
_APP_VERSION: str | None = None  # this process's workflow-code version
_lock = threading.Lock()


@dataclass
class WorkflowDef:
    name: str
    fn: Callable
    wrapped: Callable  # the DBOS-wrapped callable
    schedule: str | None
    timezone: str | None
    on_failure: str | None
    run_as: str | None = None
    on_webhook: str | None = None
    concurrency: int | None = None
    concurrency_key: str | None = None
    timeout: float | str | None = None
    alert_to: list | None = None
    queue: Any = None
    # Workflows from chat (all optional; a workflow without them is unchanged).
    inputs: Any = None                 # a Pydantic model class, or None
    schedule_input: dict | None = None
    as_tool: bool = False              # offer a "Run for me" tool in chat and MCP
    confirm: bool = False              # two calls before a run starts
    tool_wait: float = 60.0            # seconds a tool waits for the result
    surfaces: tuple = ()               # chat surfaces allowed; () means every tool surface
    sensitive: bool = False            # the per-report grant shows as Sensitive
    schedulable: bool = False          # people may save personal schedules
    min_interval: float | None = None  # shortest personal cadence, in seconds
    catch_up: bool = False             # one late run after downtime
    max_input_bytes: int = 4000        # largest serialized inputs (max_input_kb)
    doc: str = ""
    title: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def permission(self) -> str:
        return tool_permission(self.name)


_REGISTRY: "dict[str, WorkflowDef]" = {}
_IDENTITY_STEP = None  # the checkpointed "who does this run act as" step
# While `load_definitions` imports workflow files to read their declarations,
# `@workflow` and `@step` record and return instead of touching the engine.
_DEFINING: ContextVar["dict | None"] = ContextVar("hubzoid_wf_defining", default=None)
_def_lock = threading.Lock()
_DEF_CACHE: dict[str, tuple[str, list]] = {}

#: Chat surfaces a workflow tool may name in `surfaces=`.
TOOL_SURFACE_NAMES = ("web", "owui", "api", "mcp", "whatsapp", "telegram")
MAX_TOOL_WAIT = 600.0


def tool_permission(name: str) -> str:
    """The grant that lets a person run workflow `name` for themselves."""
    return "wf_" + name.lower()


#: Words a name keeps in their usual spelling ("pr_sweep" -> "PR sweep").
_SPELLED = {"pr": "PR", "prs": "PRs", "github": "GitHub", "gitlab": "GitLab", "api": "API", "erp": "ERP",
            "url": "URL", "id": "ID", "ai": "AI", "csv": "CSV", "pdf": "PDF", "sla": "SLA", "mcp": "MCP",
            "llm": "LLM", "ci": "CI", "crm": "CRM", "sql": "SQL", "kpi": "KPI"}


def title_for(name: str, doc: str = "") -> str:
    """A workflow's name for people: "program_report" -> "Program report",
    "github_events" -> "GitHub events"."""
    words = name.replace("_", " ").replace("-", " ").split()
    if not words:
        return name
    words = [_SPELLED.get(w.lower(), w) for w in words]
    first = words[0]
    return " ".join([first[:1].upper() + first[1:], *words[1:]])


def _app_name(hub_name: str) -> str:
    """DBOS app name: 3–30 chars, lowercase, alnum + hyphen."""
    slug = re.sub(r"[^a-z0-9-]", "-", hub_name.lower()).strip("-") or "hub"
    import hashlib

    # Keep names distinct even when punctuation or long prefixes collide.
    slug = f"hz-{slug[:17]}-{hashlib.sha256(hub_name.encode()).hexdigest()[:8]}"
    if len(slug) < 3:
        slug = (slug + "-hub")[:30]
    return slug


def _workflow_code_version(hub_dir: Path, app_name: str) -> str:
    """Identify the hub's workflow code for DBOS recovery.

    DBOS resumes an interrupted run only under the same application version. Its
    default version hashes the registered functions, which here is Hubzoid's own
    wrapper, identical for every hub and every edit. So the version is a hash of
    the installed Hubzoid version plus the hub's workflows/**/*.py: editing a
    workflow or upgrading Hubzoid never replays an old run on different code.
    Knowledge, settings.yaml and config edits don't change it; code a workflow
    imports from outside workflows/ isn't covered. The DBOS app name is mixed in
    because DBOS 3 requires version names to be unique across the apps sharing
    one system database (hubs can share a Postgres one)."""
    import hashlib
    from importlib.metadata import PackageNotFoundError, version

    from .._fs import resolve_bucket

    digest = hashlib.sha256(app_name.encode() + b"\0")
    try:
        digest.update(b"hubzoid " + version("hubzoid").encode() + b"\0")
    except PackageNotFoundError:
        pass
    root = resolve_bucket(Path(hub_dir), "workflows")
    if root is not None and root.is_dir():
        for py in sorted(root.rglob("*.py")):
            if "__pycache__" in py.parts:
                continue
            digest.update(py.relative_to(root).as_posix().encode() + b"\0")
            digest.update(py.read_bytes() + b"\0")
    return "wf-" + digest.hexdigest()[:16]


MIN_SQLITE_FOR_PY312 = (3, 42, 0)


def sqlite_problem(url: str) -> str | None:
    """Why the workflow engine cannot run on this SQLite, or None.

    DBOS 3 on Python 3.12+ stamps rows with `unixepoch('subsec')`, which needs
    SQLite 3.42. Older SQLite returns NULL there and the engine fails to start.
    Python builds that link an old system SQLite (Debian 12's, Ubuntu 22.04's)
    hit this; python.org, uv and Homebrew builds, Debian 13 and Ubuntu 24.04
    ship a newer one. PostgreSQL is unaffected."""
    import sqlite3
    import sys

    if not url.startswith("sqlite") or sys.version_info < (3, 12):
        return None
    have = tuple(int(x) for x in sqlite3.sqlite_version.split(".")[:3])
    if have >= MIN_SQLITE_FOR_PY312:
        return None
    return (f"this Python uses SQLite {sqlite3.sqlite_version}, and the workflow engine needs "
            "SQLite 3.42 or newer on Python 3.12. Scheduled tasks and workflows cannot run. "
            "Use a Python build with a newer SQLite (python.org, uv, Homebrew, Debian 13, "
            "Ubuntu 24.04) or PostgreSQL.")


def init(hub_dir, hub_name: str | None = None) -> None:
    """Construct the DBOS singleton over this hub's database. Idempotent. Must
    run before any workflow module is imported (the decorator needs DBOS)."""
    global _DBOS, _INITED, _HUB_DIR, _HUB_NAME, _ENGINE, _QUEUE, _APP_VERSION, _OWNER
    with _lock:
        if _INITED:
            if _HUB_DIR.resolve() != Path(hub_dir).resolve():
                raise RuntimeError("Each hub needs its own workflow bridge process")
            return
        from dbos import DBOS

        problem = sqlite_problem(db.dbos_url(Path(hub_dir)))
        if problem:
            raise RuntimeError(problem[0].upper() + problem[1:])
        _DBOS = DBOS
        _HUB_DIR = Path(hub_dir)
        _HUB_NAME = hub_name or _HUB_DIR.name
        # hub.state lives in the SHARED operational DB (keyed (hub, workflow, key),
        # collision-safe); DBOS system tables stay PER-BRIDGE so a gateway's N
        # bridges never share one SQLite DBOS system database.
        _ENGINE = db.operational_engine(_HUB_DIR)
        _APP_VERSION = _workflow_code_version(_HUB_DIR, _app_name(_HUB_NAME))
        from .ownership import Owner
        _OWNER = Owner(_HUB_DIR, _HUB_NAME).acquire()
        lost_owner = _OWNER
        _OWNER.on_lost(lambda _reason: _stop_after_owner_loss(lost_owner))
        try:
            DBOS(
                config={
                    "name": _app_name(_HUB_NAME),
                    "system_database_url": db.dbos_url(_HUB_DIR),
                    "application_version": _APP_VERSION,
                    "executor_id": "hub:" + _app_name(_HUB_NAME),
                    "log_level": "DEBUG" if os.environ.get("HUB_LOG_LEVEL", "").lower() == "debug" else "WARNING",
                    "max_executor_threads": int(_load_settings().get("max_executor_threads", 32)),
                }
            )
            # Markdown schedule tasks and scheduled evals run on this same engine.
            from . import markdown

            markdown.register(DBOS, _HUB_DIR, _HUB_NAME)
            from . import events
            events.register(DBOS, _HUB_DIR, _HUB_NAME)
            from . import alerts
            alerts.register(DBOS, _HUB_DIR)
        except BaseException:
            _OWNER.close()
            _OWNER = None
            raise
        _INITED = True
        log.info("workflows: DBOS initialised for hub %r", _HUB_NAME)


def _stop_after_owner_loss(owner) -> None:
    """Stop claiming work the moment ownership is lost, without touching chat.

    `DBOS.destroy` (through `shutdown`) first stops the queue and scheduler
    threads, so no further run is dequeued. Runs already claimed meet an
    ownership guard and raise OwnershipLost, which DBOS does not record, so they
    stay PENDING and the next owner's startup recovery queues them again. The
    bridge's supervisor (boot.py) then retries ownership. Runs in a thread: the
    caller may be a workflow thread that DBOS's teardown waits on. Bound to the
    lost owner, so a late teardown never stops an engine that took over since."""
    threading.Thread(target=shutdown, kwargs={"completion_timeout_sec": 0, "only_for": owner},
                     daemon=True, name="hubzoid-owner-lost").start()


def _require_init():
    if not _INITED:
        raise RuntimeError(
            "workflows.init(hub_dir) must be called before defining workflows"
        )


def _load_settings() -> dict:
    """Admin-settable config for the current hub's workflows. Kept minimal:
    reads workflows/settings.yaml if present, else {}."""
    if _HUB_DIR is None:
        return {}
    from .events import settings
    return settings(_HUB_DIR)


def _identity_step():
    """The checkpointed step that decides who a run acts as. Its output is the
    run's identity for good: recovery and retries replay it instead of reading
    configuration again, so a run never switches person midway."""
    global _IDENTITY_STEP
    if _IDENTITY_STEP is None:

        @_DBOS.step(name="hz_run_identity")
        def resolve_identity(hub_dir_str: str, hub: str, run_as: str | None,
                             legacy_subject: str, what: str, envelope: dict | None = None,
                             workflow: str | None = None) -> dict:
            from .identity import check_person_run, resolve

            env = envelope or {}
            if env.get("scope") == "personal":
                # Run for me and personal schedules act as the person, checked
                # now: an active account that may still use this report.
                ident = check_person_run(
                    Path(hub_dir_str), hub, env.get("acts_as") or "", workflow or "",
                    source="schedule" if env.get("trigger") == "personal_schedule" else "caller",
                    what=what, account_id=env.get("acts_as_account") or None)
            else:
                ident = resolve(Path(hub_dir_str), hub=hub, run_as=run_as,
                                legacy_subject=legacy_subject, what=what)
            out = ident.to_dict()
            # Who started it and how: operational metadata the Console shows.
            out["run"] = {k: env.get(k) for k in (
                "trigger", "scope", "started_by", "schedule_id", "inputs_display")}
            return out

        _IDENTITY_STEP = resolve_identity
    return _IDENTITY_STEP


def workflow(
    schedule: str | None = None,
    *,
    timezone: str | None = None,
    on_failure: str | None = None,
    run_as: str | None = None,
    on_webhook: str | None = None,
    concurrency: int | None = None,
    concurrency_key: str | None = None,
    timeout: float | str | None = None,
    alert_to: list | None = None,
    inputs: Any = None,
    schedule_input: dict | None = None,
    as_tool: bool = False,
    confirm: bool = False,
    tool_wait: float | str | None = None,
    surfaces: tuple | list | None = None,
    sensitive: bool = False,
    schedulable: bool = False,
    min_interval: float | str | None = None,
    catch_up: bool = False,
    max_input_kb: int | None = None,
    work_items: Any = None,
):
    """Declare a scheduled durable workflow. The wrapped run binds the per-run
    `hub` proxy and takes only the hub name (never secrets). Retries are a
    per-`@step` concern (`@step(max_attempts=N)`), not a workflow-level knob;
    agent calls retry only with `agent_max_attempts` in workflows/settings.yaml.

    `run_as` names the account the run acts as (see `workflows.identity`);
    without it, the hub or deployment HUBZOID_WORKFLOW_USER, then the setup
    default. It selects an identity and grants nothing.

    Workflows from chat, all optional:
      * `inputs=` a Pydantic model; the run reads it as `hub.input`.
        `schedule_input={...}` fills it for the declared schedule.
      * `as_tool=True` offers a chat and MCP tool that runs this workflow as
        the person asking ("Run for me"), with their grants. `confirm=True`
        asks first. `tool_wait` is how long the tool waits for the result
        (default 60s, at most 10 minutes). `surfaces=` limits the chat surfaces
        (web, owui, api, mcp, whatsapp, telegram). `sensitive=True` marks the
        grant Sensitive in the Console.
      * `schedulable=True` lets people save personal schedules of it from chat.
        `min_interval` raises the shortest cadence they may choose.
      * `max_input_kb` raises the inputs limit (4 KB) for a large value such
        as a diff, up to 256 KB. Not with `schedulable=True`.
      * `catch_up=True` runs the declared schedule once after downtime.

    Durable work items, optional:
      * `work_items=True`, or a mapping of route name to
        `hubzoid.work_items.Route(stages=..., actions=...)`, makes each run a
        work item: started by key, with saved stages (`hub.work_item`) and
        recorded external writes (`hub.operation.run`)."""
    defining = _DEFINING.get() is not None
    if not defining:
        _require_init()
    if run_as is not None:
        from .identity import validate_run_as

        run_as = validate_run_as(run_as)

    if concurrency is not None and (isinstance(concurrency, bool) or not isinstance(concurrency, int) or concurrency < 1):
        raise ValueError("concurrency must be a positive integer")
    if on_webhook and not defining:
        from .events import declarations
        if on_webhook not in declarations(_HUB_DIR):
            raise ValueError(f"Webhook {on_webhook!r} is not configured")
        if any(w.on_webhook == on_webhook for w in _REGISTRY.values()):
            raise ValueError("Only one workflow may consume a named webhook")

    from .deadlines import seconds
    seconds(timeout)
    from .events import validate_destinations
    validate_destinations(alert_to)
    work_routes = None
    if work_items:
        from ..work_items import normalize_routes

        work_routes = normalize_routes(work_items)
    chat = _chat_options(inputs=inputs, schedule_input=schedule_input, as_tool=as_tool,
                         confirm=confirm, tool_wait=tool_wait, surfaces=surfaces,
                         sensitive=sensitive, schedulable=schedulable,
                         min_interval=min_interval, catch_up=catch_up,
                         schedule=schedule, on_webhook=on_webhook, max_input_kb=max_input_kb)

    def deco(fn: Callable):
        name = fn.__name__
        if schedule:
            from .schedule_grammar import next_after

            next_after(schedule, timezone, datetime.now(utc_timezone.utc))
        import inspect

        doc = inspect.getdoc(fn) or ""
        if chat["as_tool"] and len(tool_permission(name)) > 64:
            raise ValueError(f"{name}: a workflow offered in chat needs a name of at most 61 characters")
        recorded = _DEFINING.get()
        if recorded is not None:
            # Names that differ only in case would share one grant (wf_<name>).
            if name.lower() in {n.lower() for n in recorded}:
                raise ValueError(f"duplicate workflow name: {name}")
            recorded[name] = WorkflowDef(
                name=name, fn=fn, wrapped=fn, schedule=schedule, timezone=timezone,
                on_failure=on_failure, run_as=run_as, on_webhook=on_webhook,
                concurrency=concurrency, concurrency_key=concurrency_key, timeout=timeout,
                alert_to=alert_to, doc=doc, title=title_for(name),
                extra={"work_items": work_routes} if work_routes else {}, **chat)
            return fn
        if name.lower() in {n.lower() for n in _REGISTRY}:
            raise ValueError(f"duplicate workflow name: {name}")
        identity_step = _identity_step()
        # The owner this definition was loaded under. A later owner re-imports
        # the module, so a run claimed by a process that lost ownership keeps
        # failing its guard instead of reading a newer process-global owner.
        owner = _OWNER

        @_DBOS.step(name="hz_deadline_" + name)
        def run_deadline():
            import time
            setting = timeout if timeout is not None else _load_settings().get("workflow_timeout", "15m" if on_webhook else None)
            duration = seconds(setting)
            return time.time() + duration if duration is not None else None

        @_DBOS.workflow(name=name)
        def wrapped(hub_name: str | None = None, event: dict | None = None,
                    envelope: dict | None = None):
            if owner is not None:
                owner.assert_owned()
            hub_name = hub_name or _HUB_NAME
            env = dict(envelope or {})
            env.setdefault("trigger", "webhook" if event else "schedule")
            env.setdefault("scope", "team")
            identity = identity_step(str(_HUB_DIR), hub_name.lower(), run_as,
                                     f"workflow:{name}", f"Workflow {name!r}", env, name)
            from . import outcomes
            from .deadlines import scope
            deadline = run_deadline()
            run_id = _DBOS.workflow_id or ""
            published: list = []
            work = None
            item_id = env.get("work_item") if work_routes else None
            if item_id:
                from ..work_items import service as wi_service

                bound = wi_service.bind(_HUB_DIR, item_id, run_id, _APP_VERSION)
                if bound is None:
                    # Cancelled, finished or replaced by a newer execution.
                    return {"skipped": True, "work_item": item_id}
                work = {"item": bound, "stage": None}
                origin = bound.get("origin_json") or {}
                if event is None and origin.get("source") == "webhook":
                    event = {"id": origin.get("event_id"),
                             "body": (bound.get("input_json") or {}).get("input")}
            from ..work_items.errors import Parked, WorkItemError
            from ..work_items.operations import OperationFailed
            try:
                values = _run_inputs(chat, env)
                with scope(absolute=deadline, check_exit=False), context.run_scope(
                    hub=hub_name,
                    workflow=name,
                    hub_dir=_HUB_DIR,
                    engine=_ENGINE,
                    settings=_load_settings(),
                    identity=identity,
                    run_id=run_id,
                    event=event, owner=owner,
                    inputs=values, run=env, published=published, work=work,
                ):
                    from .alerts import track_run
                    with track_run(_HUB_DIR, hub_name, name, _DBOS.workflow_id, deadline):
                        result = fn()
            except Parked as parked:
                # Waiting for a person: the run ends cleanly and nothing holds
                # a thread. The decision continues the work from its saved step.
                if item_id:
                    wi_service.parked(_HUB_DIR, item_id, run_id, parked.kind, parked.operation_id, parked.reason)
                result = {"parked": parked.kind, "operation": parked.operation_id,
                          "message": parked.message}
                outcomes.finished(_HUB_DIR, hub_name.lower(), name, run_id, env, ok=True,
                                  published=published, tool_wait=chat["tool_wait"], parked=True)
                return result
            except (OperationFailed, WorkItemError) as exc:
                if item_id:
                    # A clean stop (denied, abandoned, out of scope), recorded on the item.
                    wi_service.finished(_HUB_DIR, item_id, run_id, error=exc)
                    outcomes.finished(_HUB_DIR, hub_name.lower(), name, run_id, env, ok=True,
                                      published=published, tool_wait=chat["tool_wait"], stopped=exc.code)
                    return {"stopped": exc.code}
                outcomes.finished(_HUB_DIR, hub_name.lower(), name, run_id, env, ok=False,
                                  error=exc, published=published, tool_wait=chat["tool_wait"])
                raise
            except Exception as exc:
                if item_id:
                    wi_service.finished(_HUB_DIR, item_id, run_id, error=exc)
                outcomes.finished(_HUB_DIR, hub_name.lower(), name, run_id, env, ok=False,
                                  error=exc, published=published, tool_wait=chat["tool_wait"])
                raise
            if item_id:
                wi_service.finished(_HUB_DIR, item_id, run_id, result=result)
            outcomes.finished(_HUB_DIR, hub_name.lower(), name, run_id, env, ok=True,
                              published=published, tool_wait=chat["tool_wait"], result=result)
            return result


        _REGISTRY[name] = WorkflowDef(
            name=name,
            fn=fn,
            wrapped=wrapped,
            schedule=schedule,
            timezone=timezone,
            on_failure=on_failure,
            run_as=run_as, on_webhook=on_webhook, concurrency=concurrency,
            concurrency_key=concurrency_key, timeout=timeout, alert_to=alert_to,
            doc=doc, title=title_for(name),
            extra={"work_items": work_routes} if work_routes else {}, **chat,
        )
        log.info("workflows: registered %r (schedule=%r)", name, schedule)
        return wrapped

    return deco


def _chat_options(*, inputs, schedule_input, as_tool, confirm, tool_wait, surfaces,
                  sensitive, schedulable, min_interval, catch_up, schedule, on_webhook,
                  max_input_kb=None) -> dict:
    """Validate the workflows-from-chat options of one declaration."""
    from . import inputs as inputs_lib
    from .deadlines import seconds

    if inputs is not None and not inputs_lib.is_model(inputs):
        raise ValueError("inputs must be a Pydantic model class")
    required = inputs_lib.required_fields(inputs)
    limit = inputs_lib.MAX_BYTES
    if max_input_kb is not None:
        if inputs is None:
            raise ValueError("max_input_kb needs inputs=")
        if schedulable:
            raise ValueError("max_input_kb can't be used with schedulable=True")
        if (isinstance(max_input_kb, bool) or not isinstance(max_input_kb, int)
                or not 1 <= max_input_kb <= inputs_lib.MAX_INPUT_KB):
            raise ValueError(f"max_input_kb must be a whole number from 1 to {inputs_lib.MAX_INPUT_KB}")
        limit = max_input_kb * 1024
    if schedule_input is not None:
        if inputs is None:
            raise ValueError("schedule_input needs inputs=")
        inputs_lib.validate(inputs, schedule_input, max_bytes=limit)
    elif schedule and required:
        raise ValueError("This workflow has required inputs, so its schedule needs schedule_input.")
    if on_webhook and required:
        raise ValueError("A webhook can't fill required inputs. Give them defaults.")
    if schedulable and not as_tool:
        raise ValueError("schedulable needs as_tool=True")
    wait = seconds(tool_wait) if tool_wait is not None else 60.0
    if wait > MAX_TOOL_WAIT:
        raise ValueError("tool_wait is at most 10 minutes")
    names = tuple(surfaces or ())
    unknown = set(names) - set(TOOL_SURFACE_NAMES)
    if unknown:
        raise ValueError(f"surfaces can only name {', '.join(TOOL_SURFACE_NAMES)}")
    return dict(inputs=inputs, schedule_input=dict(schedule_input) if schedule_input else None,
                as_tool=bool(as_tool), confirm=bool(confirm), tool_wait=float(wait),
                surfaces=names, sensitive=bool(sensitive), schedulable=bool(schedulable),
                min_interval=seconds(min_interval) if min_interval is not None else None,
                catch_up=bool(catch_up), max_input_bytes=limit)


def _run_inputs(chat: dict, env: dict):
    """The validated `hub.input` for one run: the envelope's inputs, or the
    declared schedule_input for a team run, or the model's defaults."""
    from . import inputs as inputs_lib

    model = chat.get("inputs")
    if model is None:
        return None
    data = env.get("inputs")
    if data is None and env.get("scope", "team") == "team":
        data = chat.get("schedule_input")
    return inputs_lib.validate(model, data, max_bytes=chat["max_input_bytes"])


def _missing_package(exc: ModuleNotFoundError, fn: Callable) -> ModuleNotFoundError:
    """A step's own import of a package that isn't installed where the hub
    runs (a hosted pip install has only Hubzoid's): the same error, naming the
    workflow, the package and the fix. A missing Hubzoid module is left as is."""
    package = (exc.name or "").split(".")[0]
    if not package or package == "hubzoid" or getattr(exc, "_hubzoid_named", False):
        return exc
    ctx = context._run.get()
    where = f"Workflow {ctx.workflow!r}" if ctx and ctx.workflow else "This workflow"
    named = ModuleNotFoundError(
        f"{where} needs the Python package {package!r} (step {fn.__name__}), and it is not installed "
        f"where this hub runs. Add it to the hub's requirements.txt and install it, then run the workflow "
        f"again. ({exc})", name=exc.name)
    named._hubzoid_named = True
    return named


def step(fn: Callable | None = None, *, max_attempts: int = 1):
    """A durable step for the author's own side effects (posting, emailing).
    At-least-once — make it idempotent. Opt into retries with
    `@step(max_attempts=N)` (default 1 = no retry)."""
    if _DEFINING.get() is not None:
        return fn if fn is not None else (lambda f: f)
    _require_init()

    def wrap(f: Callable):
        from functools import wraps
        import inspect

        def check():
            from .deadlines import remaining
            remaining()
            ctx = context._run.get()
            owner = (ctx.owner if ctx else None) or _OWNER
            if owner is not None:
                owner.assert_owned()

        if inspect.iscoroutinefunction(f):
            @wraps(f)
            async def checked(*args, **kwargs):
                check()
                try:
                    return await f(*args, **kwargs)
                except ModuleNotFoundError as exc:
                    raise _missing_package(exc, f) from exc
        else:
            @wraps(f)
            def checked(*args, **kwargs):
                check()
                try:
                    return f(*args, **kwargs)
                except ModuleNotFoundError as exc:
                    raise _missing_package(exc, f) from exc
        if max_attempts and max_attempts > 1:
            # Out of attempts, the workflow sees the step's own last error
            # (a TimeoutError stays a TimeoutError), not DBOS's wrapper.
            return _last_error(_DBOS.step(retries_allowed=True, max_attempts=max_attempts)(checked))
        return _DBOS.step()(checked)

    return wrap(fn) if fn is not None else wrap


def _agent_max_attempts() -> int:
    """How many times a failed `hub.call_agent` step is tried.

    It runs the hub's full agent, tools included, so a retry can repeat a
    message or write the first attempt already made. Default 1 (no retry). A
    hub whose agent calls are safe to repeat opts in with
    `agent_max_attempts: N` in workflows/settings.yaml."""
    try:
        raw = _load_settings().get("agent_max_attempts", 1)
        return max(1, int(raw))
    except Exception:  # noqa: BLE001 — a bad value falls back to the safe default
        log.warning("workflows: invalid agent_max_attempts; using 1 (no retry)")
        return 1


def _hub_workflow_cap() -> int | None:
    """Optional limit on code workflows running at once in this hub (none by
    default): `max_concurrent_workflows: N` in workflows/settings.yaml."""
    try:
        raw = _load_settings().get("max_concurrent_workflows")
        return max(1, int(raw)) if raw is not None else None
    except Exception:  # noqa: BLE001 — a bad value means no cap, loudly
        log.warning("workflows: invalid max_concurrent_workflows; no hub cap")
        return None


def _seam_step():
    attempts = _agent_max_attempts()
    if attempts > 1:
        return _DBOS.step(retries_allowed=True, max_attempts=attempts)
    return _DBOS.step()


def _last_error(step_fn: Callable) -> Callable:
    """A retried seam raises the call's own last error (ModelOutputError, a
    timeout), as `hub.call_llm` documents, not DBOS's retries-exceeded one."""
    import inspect
    from functools import wraps

    from dbos._error import DBOSMaxStepRetriesExceeded

    if inspect.iscoroutinefunction(step_fn):
        @wraps(step_fn)
        async def acall(*args, **kwargs):
            try:
                return await step_fn(*args, **kwargs)
            except DBOSMaxStepRetriesExceeded as exc:
                if exc.errors:
                    raise exc.errors[-1] from None
                raise

        return acall

    @wraps(step_fn)
    def call(*args, **kwargs):
        try:
            return step_fn(*args, **kwargs)
        except DBOSMaxStepRetriesExceeded as exc:
            if exc.errors:
                raise exc.errors[-1] from None
            raise

    return call


def _wrap_seams_as_steps() -> None:
    """Wrap the configured seams in DBOS steps so a completed call is
    checkpointed and NOT re-invoked on recovery. Arguments and results are
    plain data (a spec dict in, a result dict out), so DBOS can store them.

    `call_llm` has no side effects, so a failed call is retried once.
    `call_jev` retries rate limits, server errors and timeouts itself (jev.py)
    and fails at once on a bad key or bad questions, so its step adds no retry.
    `call_agent` runs tools, so it is retried only when the hub opts in
    (see `_agent_max_attempts`). An interrupted step can still re-run on
    recovery (at-least-once)."""
    raw_llm, raw_agent, raw_jev = context._LLM, context._AGENT, context._JEV
    if raw_llm is not None and context._LLM_STEP is None:

        @_DBOS.step(retries_allowed=True, max_attempts=2)
        def _llm_step(spec: dict, hub_dir_str: str, subject: str):
            return raw_llm(spec, hub_dir=Path(hub_dir_str), subject=subject)

        context._LLM_STEP = _last_error(_llm_step)
    if raw_agent is not None and context._AGENT_STEP is None:

        @_seam_step()
        def _agent_step(task: str, hub_dir_str: str, subject: str):
            return raw_agent(task, hub_dir=Path(hub_dir_str), subject=subject)

        context._AGENT_STEP = _last_error(_agent_step)
    if context._HITL_CREATE_STEP is None:

        @_DBOS.step(name="hz_hitl_create")
        def _hitl_create_step(payload: dict) -> dict:
            return context._hitl_create(payload)

        @_DBOS.step(name="hz_hitl_read")
        def _hitl_read_step(hub_dir_str: str, hub: str, request_id: str) -> dict:
            return context._hitl_read(hub_dir_str, hub, request_id)

        context._HITL_CREATE_STEP = _hitl_create_step
        context._HITL_READ_STEP = _hitl_read_step

        from ..hitl import service as hitl_service

        def _wake(_hub_dir, request: dict) -> None:
            if request.get("workflow_id"):
                _DBOS.send(request["workflow_id"], {"status": request["status"]}, topic=f"hitl:{request['id']}")

        hitl_service.register_continuer("workflow", _wake)
    if raw_jev is not None and context._JEV_STEP is None:

        @_DBOS.step()
        def _jev_step(spec: dict, hub_dir_str: str, subject: str):
            return raw_jev(spec, hub_dir=Path(hub_dir_str), subject=subject)

        context._JEV_STEP = _jev_step


def _step_key(request: dict | None = None) -> str | None:
    """A key unique to the running step of the running workflow, stable across
    recovery (DBOS re-runs an interrupted step with the same id). In a work
    item it names the item, generation and the exact request instead of the
    execution: a continued execution finds the delivery already recorded, and
    a restarted stage that changed the content is a new delivery, never the
    old one reported as this one."""
    wid, sid = _DBOS.workflow_id, _DBOS.step_id
    if not wid or sid is None:
        return None
    ctx = context._run.get()
    item = ((ctx.work or {}).get("item") if ctx else None) or None
    if item:
        import hashlib
        import json

        content = hashlib.sha256(json.dumps(request or {}, sort_keys=True, default=str).encode()).hexdigest()[:16]
        return f"wi:{item['id']}:g{item['generation']}:{sid}:{content}"
    return f"{wid}:{sid}"


def _wrap_delivery_steps() -> None:
    """`hub.publish_artifact` and `hub.send_email` as checkpointed steps. A
    completed step is replayed from its checkpoint; one interrupted mid-way is
    re-run with the same key, which returns the artifact or delivery already
    recorded (and never resends an ambiguous email). No DBOS-level retry: the
    email sender retries only what cannot have been delivered."""
    if context._PUBLISH_STEP is None:

        @_DBOS.step(name="hz_publish_artifact")
        def _publish_step(hub_dir: str, hub: str, identity: dict, workflow: str,
                          run_id: str, request: dict) -> dict:
            return context.publish_now(hub_dir, hub, identity, workflow, run_id, request,
                                       idem_key=_step_key(request))

        context._PUBLISH_STEP = _publish_step
    if context._EMAIL_STEP is None:

        @_DBOS.step(name="hz_send_email")
        def _email_step(hub_dir: str, hub: str, identity: dict, workflow: str,
                        run_id: str, request: dict) -> dict:
            return context.email_now(hub_dir, hub, identity, workflow, run_id, request,
                                     idem_key=_step_key(request))

        context._EMAIL_STEP = _email_step


def launch(*, target: str | None = None) -> None:
    global _LAUNCHED
    if _LAUNCHED:
        return
    global _QUEUE, _MD_QUEUE
    _wrap_seams_as_steps()
    _wrap_delivery_steps()
    manual_queue = f"{_app_name(_HUB_NAME)}-manual-{target.replace(chr(58), chr(45))}" if target else None
    if manual_queue:
        _DBOS.listen_queues([manual_queue])
    _DBOS.launch()
    # DBOS 3 persists queue config in the system database, so queues are
    # registered once that exists.
    # Code workflows: one run at a time PER WORKFLOW (a partition per workflow
    # name), so a long workflow never starves an unrelated one. An optional
    # hub-wide cap comes from `max_concurrent_workflows` in workflows/settings.yaml.
    _QUEUE = _DBOS.register_queue(
        f"{_app_name(_HUB_NAME)}-wf",
        global_concurrency=_hub_workflow_cap(),
        partition_concurrency=1,
        on_conflict="always_update",
    )
    # Markdown tasks keep their historical rule: one run at a time per hub, which
    # also keeps git commits/pushes of different tasks from overlapping.
    _MD_QUEUE = _DBOS.register_queue(
        f"{_app_name(_HUB_NAME)}-md", global_concurrency=1, on_conflict="always_update"
    )
    for wf in _REGISTRY.values():
        if wf.concurrency is not None or wf.concurrency_key:
            wf.queue = _DBOS.register_queue(
                f"{_app_name(_HUB_NAME)}-wf-{wf.name}",
                global_concurrency=wf.concurrency or 1,
                partition_concurrency=1 if wf.concurrency_key else None,
                on_conflict="always_update")
        else:
            wf.queue = _QUEUE
    _DBOS.register_queue(f"{_app_name(_HUB_NAME)}-events",
                         on_conflict="always_update")
    # Work items: one execution per item at a time (a partition per item).
    _DBOS.register_queue(f"{_app_name(_HUB_NAME)}-wi", partition_concurrency=1,
                         on_conflict="always_update")
    if _app_name(_HUB_NAME.lower()) != _app_name(_HUB_NAME):
        # 2.0.1 queued work items of a folder named with capitals under the
        # lowercase name, where nothing took them. Serve that queue too so
        # they run once (HUB-140 F5). Remove after 2.1.
        _DBOS.register_queue(f"{_app_name(_HUB_NAME.lower())}-wi", partition_concurrency=1,
                             on_conflict="always_update")
    _DBOS.register_queue(f"{_app_name(_HUB_NAME)}-alerts", worker_concurrency=4,
                         on_conflict="always_update")
    if target:
        selected = _DBOS.register_queue(manual_queue, global_concurrency=1,
            partition_concurrency=1 if not target.startswith("md:") and _REGISTRY[target].concurrency_key else None,
            on_conflict="always_update")
        if target.startswith("md:"):
            _MD_QUEUE = selected
        else:
            _REGISTRY[target].queue = selected
    else:
        _cancel_runs_from_other_code()
    _LAUNCHED = True
    if not target:
        try:
            # Work items whose next execution was recorded but never created.
            from ..work_items import service as wi_service
            wi_service.reconcile_stranded(_HUB_DIR)
        except Exception:  # noqa: BLE001 - never block startup; resume repairs it too
            log.exception("workflows: could not reconcile work items")
    log.info("workflows: DBOS launched (%d workflow(s))", len(_REGISTRY))
    # Publish this hub's workflow catalog to the shared store so the org portal
    # (served by one bridge) can list every hub's workflows.
    try:
        from ..access import store_for

        store_for(_HUB_DIR).publish_workflows(
            _HUB_NAME,
            [(w.name, w.schedule, w.timezone) for w in _REGISTRY.values()],
        )
    except Exception:  # noqa: BLE001 — catalog publish is best-effort
        log.exception("workflows: could not publish catalog")
    try:
        publish_input_schemas(_HUB_DIR, Path(_HUB_DIR).name.lower(), _REGISTRY.values())
    except Exception:  # noqa: BLE001 — the Console falls back to "no inputs form"
        log.exception("workflows: could not publish input schemas")


def _cancel_runs_from_other_code() -> None:
    """Cancel queued or interrupted runs started by different workflow code.

    DBOS never resumes them under a new application version, but a pending run
    still holds the queue's single slot, so one run interrupted before a code
    change or upgrade would block every later run. Cancelled runs stay in the
    run list with status CANCELLED.

    A queued markdown run is re-queued before it is cancelled, never after: a
    crash or error in between leaves the old run queued (this code never
    dequeues it), so the next start finds it and tries again."""
    try:
        stale = [
            w
            for w in _DBOS.list_workflows(
                status=["PENDING", "ENQUEUED", "DELAYED"], application_name=_app_name(_HUB_NAME)
            )
            if w.app_version is not None and w.app_version != _APP_VERSION
        ]
    except Exception:  # noqa: BLE001 — never block startup on the sweep
        log.exception("workflows: could not list runs from previous code")
        return
    for w in stale:
        if not _requeue_markdown(w):
            continue
        if str(w.workflow_id).startswith("wi-"):
            # Work never moves silently to new code: the item stops for a
            # person to restart it from a saved stage.
            try:
                from ..work_items import service as wi_service
                wi_service.definition_changed(_HUB_DIR, w.workflow_id, w.app_version, _APP_VERSION)
            except Exception:  # noqa: BLE001
                log.exception("workflows: could not mark work item for %s", w.workflow_id)
        try:
            _DBOS.cancel_workflow(w.workflow_id)
            log.warning(
                "workflows: cancelled run %s of %r (%s under previous workflow code)",
                w.workflow_id, w.name, w.status,
            )
        except Exception:  # noqa: BLE001
            log.exception("workflows: could not cancel stale run %s", w.workflow_id)


def _requeue_markdown(w) -> bool:
    """A markdown task or eval suite that was queued but never started under the
    previous code is queued again under the current code, so its slot is not
    lost (the scheduler already stamped it as fired). One that was interrupted
    mid-run is not repeated, as before DBOS.

    The replacement's id is derived from the old run's, so queueing it again
    after a crash is a no-op. Returns False only when a replacement was needed
    and could not be queued: the old run must then stay as it is."""
    from . import markdown

    if w.status != "ENQUEUED" or w.name not in (markdown.MD_WORKFLOW, markdown.EVAL_WORKFLOW):
        return True
    try:
        args = list((w.input or {}).get("args") or [])
        from dbos import SetWorkflowID

        fn = markdown._FNS["md_task" if w.name == markdown.MD_WORKFLOW else "eval_suite"]
        with SetWorkflowID(f"{w.workflow_id}:requeued"):
            _MD_QUEUE.enqueue(fn, *args)
        log.warning("workflows: re-queued %s under the current code", w.workflow_id)
        return True
    except Exception:  # noqa: BLE001
        log.exception("workflows: could not re-queue %s; left queued for the next start",
                      w.workflow_id)
        return False


def registry() -> list[WorkflowDef]:
    return list(_REGISTRY.values())


def publish_input_schemas(hub_dir, hub: str, defs) -> None:
    """Each workflow's input schema, in the shared store, so a Console served by
    another bridge can build the Run now form without importing hub code."""
    import json

    from sqlalchemy import text

    from . import inputs as inputs_lib

    data = {w.name: inputs_lib.schema(w.inputs) for w in defs if w.inputs is not None}
    with db.operational_engine(Path(hub_dir)).begin() as conn:
        conn.execute(text("DELETE FROM hz_meta WHERE k=:k"), {"k": f"wf_inputs:{hub}"})
        conn.execute(text("INSERT INTO hz_meta (k, v) VALUES (:k, :v)"),
                     {"k": f"wf_inputs:{hub}", "v": json.dumps(data)})


def input_schemas(hub_dir, hub: str) -> dict:
    import json

    from sqlalchemy import text

    try:
        with db.operational_engine(Path(hub_dir)).connect() as conn:
            raw = conn.execute(text("SELECT v FROM hz_meta WHERE k=:k"), {"k": f"wf_inputs:{hub}"}).scalar()
        return json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001
        return {}


def shutdown(*, completion_timeout_sec: float = 5.0, only_for=None) -> None:
    """Tear the DBOS engine down cleanly at bridge shutdown. In-flight runs get
    up to `completion_timeout_sec` to finish; anything still running stays
    recoverable in the system DB and resumes on the next launch (durability is
    preserved — we do NOT cancel recoverable work). Best-effort: a failure here
    must never hang or crash the shutdown path. Resets module state so the
    process could re-init a hub afterwards."""
    global _DBOS, _INITED, _LAUNCHED, _QUEUE, _REGISTRY, _HUB_DIR, _HUB_NAME, _ENGINE, _OWNER
    global _APP_VERSION, _MD_QUEUE, _IDENTITY_STEP
    with _lock:
        if not _INITED or (only_for is not None and _OWNER is not only_for):
            return
        workers = [t for t in threading.enumerate() if t.name.startswith("dbos-executor-")]
        try:
            if _DBOS is not None:
                _DBOS.destroy(workflow_completion_timeout_sec=completion_timeout_sec)
        except Exception:  # noqa: BLE001 — shutdown must be safe
            log.exception("workflows: DBOS shutdown failed (continuing)")
        finally:
            if _OWNER is not None:
                owner, _OWNER = _OWNER, None
                try:
                    owner.retire()
                except Exception:  # noqa: BLE001 — the lease then lapses on its own
                    log.exception("workflows: could not retire the owner lease")
                alive = [t for t in workers if t.is_alive()]
                if alive:
                    # DBOS.destroy does not join timed-out synchronous work.
                    # Keep exclusion until every old executor thread exits.
                    def release_after_exit():
                        for worker in alive:
                            worker.join()
                        owner.close()
                    threading.Thread(target=release_after_exit, daemon=True,
                                     name="hubzoid-owner-drain").start()
                else:
                    owner.close()
            _DBOS = None
            _INITED = False
            _LAUNCHED = False
            _QUEUE = None
            _MD_QUEUE = None
            _REGISTRY = {}
            _HUB_DIR = None
            _HUB_NAME = None
            _ENGINE = None
            _APP_VERSION = None
            _IDENTITY_STEP = None
            context._PUBLISH_STEP = None
            context._EMAIL_STEP = None

            # Rebuilt on the next launch, with that hub's retry setting.
            context._LLM_STEP = None
            context._AGENT_STEP = None
            context._JEV_STEP = None
            context._HITL_CREATE_STEP = None
            context._HITL_READ_STEP = None
            log.info("workflows: DBOS shut down")


def _assert_owner() -> None:
    if _OWNER is not None:
        from .ownership import OwnershipLost
        try:
            _OWNER.assert_owned()
        except OwnershipLost as exc:
            # Callers here are operators and the dispatcher, not a run.
            raise RuntimeError(str(exc)) from None


def start(name: str, hub_name: str | None = None, *, scheduled_at=None,
          envelope: dict | None = None):
    """Fire one team run now (dispatcher, Run now, `hubzoid workflow run`).
    Enqueues on the hub's workflow queue in this workflow's partition, so two
    runs of the same workflow never overlap while different workflows run side
    by side. `envelope` records how it started (trigger, started by, inputs)."""
    wf = _REGISTRY[name]
    _assert_owner()
    import uuid
    env = dict(envelope or {"trigger": "schedule" if scheduled_at else "operator"})
    env.setdefault("scope", "team")
    key = f"{hub_name or _HUB_NAME}:{name}:{scheduled_at}" if scheduled_at else None
    if _QUEUE is not None:
        options = enqueue_options(wf)
        options.update(workflow_name=name, attributes={"trigger": env.get("trigger") or "manual"})
        if key:
            options["workflow_id"] = str(uuid.uuid5(uuid.NAMESPACE_URL, key))
        return _DBOS.enqueue_workflow_with_options(options, hub_name or _HUB_NAME, None, env)
    return _DBOS.start_workflow(wf.wrapped, hub_name or _HUB_NAME, None, env)


def start_run(name: str, envelope: dict, *, workflow_id: str | None = None):
    """Queue one run described by `envelope` (Run for me, a personal schedule,
    Update now). A personal run gets its own partition, so one person's run
    never waits behind another person's or the team's."""
    wf = _REGISTRY[name]
    _assert_owner()
    partition = envelope.get("acts_as") if envelope.get("scope") == "personal" else None
    options = enqueue_options(wf, partition=partition)
    options.update(workflow_name=name, attributes={"trigger": envelope.get("trigger") or "manual"})
    if workflow_id:
        options["workflow_id"] = workflow_id
    return _DBOS.enqueue_workflow_with_options(options, _HUB_NAME, None, dict(envelope))


@per_file
def _file_digest(path: Path) -> bytes:
    """A workflow file's content digest, read again only when the file changes."""
    import hashlib

    return hashlib.sha256(path.read_bytes()).digest()


def load_definitions(hub_dir) -> list[WorkflowDef]:
    """The hub's workflow declarations with their input models, without the
    engine: each workflow file is imported in a mode where `@workflow` only
    records. Chat and MCP tools are built from these before the engine starts.
    A file that fails to import is skipped (the engine reports it). Cached
    until a workflow file changes."""
    from .._fs import resolve_bucket

    from .builtin import files as builtin_files

    root = resolve_bucket(Path(hub_dir), "workflows")
    files = sorted(p for d in root.iterdir() if d.is_dir() for p in d.glob("*.py")
                   if not p.name.startswith("_")) if root is not None and root.is_dir() else []
    files = builtin_files() + files
    if not files:
        return []
    import hashlib

    digest = hashlib.sha256()
    for py in files:
        digest.update(str(py).encode() + b"\0" + _file_digest(py) + b"\0")
    cache_key = str(Path(hub_dir).resolve())
    with _def_lock:
        cached = _DEF_CACHE.get(cache_key)
        if cached and cached[0] == digest.hexdigest():
            return list(cached[1])
        found: dict = {}
        token = _DEFINING.set(found)
        try:
            for py in files:
                mod_name = f"_hubzoid_wfdef_{py.parent.name}_{py.stem}"
                spec = importlib.util.spec_from_file_location(mod_name, py)
                if not spec or not spec.loader:
                    continue
                module = importlib.util.module_from_spec(spec)
                # Registered while it runs, so annotations (Pydantic input models
                # under `from __future__ import annotations`) resolve.
                sys.modules[mod_name] = module
                try:
                    spec.loader.exec_module(module)
                except Exception:  # noqa: BLE001 - the engine reports a broken file
                    log.warning("workflows: could not read %s for chat tools", py, exc_info=True)
        finally:
            _DEFINING.reset(token)
        defs = list(found.values())
        _DEF_CACHE[cache_key] = (digest.hexdigest(), defs)
        return list(defs)


def definition(hub_dir, name: str) -> WorkflowDef | None:
    """One workflow's declaration: the loaded one when this process runs the
    hub's engine, else read from its file."""
    if _INITED and _HUB_DIR is not None and Path(_HUB_DIR).resolve() == Path(hub_dir).resolve() \
            and name in _REGISTRY:
        return _REGISTRY[name]
    return next((w for w in load_definitions(hub_dir) if w.name == name), None)


def run_now(name: str, hub_name: str | None = None):
    """Fire and wait — for a one-off manual test."""
    return start(name, hub_name).get_result()


MISSED_LOG_DAYS = 31
#: Scheduled runs of one workflow waiting to start beyond which each tick warns.
#: A slot waits for the previous run (docs/workflows.md), so a run longer than
#: its interval grows this queue without a cap; the warning makes that visible.
BACKLOG_WARN = 5
#: A backlog reading older than this is not shown: the workflow has not been
#: dispatched since (paused, held, schedules off), so it may have drained.
BACKLOG_FRESH_SECONDS = 15 * 60


def missed_log(health: dict, count: int, now: datetime, *, name: str | None = None,
               by: dict | None = None) -> list:
    """The hub's dated record of skipped scheduled slots, for runtime health:
    `[utc_iso, count]` or `[utc_iso, count, workflow]` entries from the last
    MISSED_LOG_DAYS days, plus one for `count` slots skipped at `now` (named
    `name` when given) and one per workflow in `by`. Usage reads the first two
    elements. The workflow name, written since 2.1.2, is kept through pruning
    so each workflow can show its own count."""
    now = now.astimezone(timezone.utc)
    cutoff = now - timedelta(days=MISSED_LOG_DAYS)
    kept = []
    for entry in health.get("missed_log") or []:
        try:
            at = datetime.fromisoformat(entry[0])
            if (at if at.tzinfo else at.replace(tzinfo=timezone.utc)) >= cutoff:
                named = [entry[2]] if len(entry) > 2 and isinstance(entry[2], str) else []
                kept.append([entry[0], int(entry[1]), *named])
        except (TypeError, ValueError, IndexError):
            continue  # a malformed entry is dropped, never fatal
    if count:
        kept.append([now.isoformat(), int(count), *([name] if name else [])])
    for wf_name, n in (by or {}).items():
        if n:
            kept.append([now.isoformat(), int(n), wf_name])
    return kept


def waiting_runs(health: dict, name: str, now: datetime | None = None) -> int | None:
    """Runs of workflow `name` waiting to start at its last dispatch, when that
    was past BACKLOG_WARN and recent; else None."""
    entry = (health.get("backlog") or {}).get(name)
    if not isinstance(entry, dict):
        return None
    try:
        at = datetime.fromisoformat(entry["at"])
        now = now or datetime.now(timezone.utc)
        if (now - at).total_seconds() > BACKLOG_FRESH_SECONDS:
            return None
        return int(entry["waiting"])
    except (KeyError, TypeError, ValueError):
        return None


def missed_by_workflow(health: dict, now: datetime | None = None) -> dict[str, int]:
    """Slots each code workflow skipped in the last MISSED_LOG_DAYS days, from
    the named `missed_log` entries."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = now - timedelta(days=MISSED_LOG_DAYS)
    out: dict[str, int] = {}
    for entry in health.get("missed_log") or []:
        try:
            if len(entry) < 3 or not isinstance(entry[2], str):
                continue
            at = datetime.fromisoformat(entry[0])
            if (at if at.tzinfo else at.replace(tzinfo=timezone.utc)) >= cutoff:
                out[entry[2]] = out.get(entry[2], 0) + int(entry[1])
        except (TypeError, ValueError, IndexError):
            continue
    return out


def _record_missed(gs, name: str, count: int, now: datetime, *, dispatched: bool = False) -> None:
    """Add `count` skipped slots of workflow `name` to runtime health, in one
    locked read-modify-write (the heartbeat writes the same record)."""
    def change(health: dict) -> None:
        if dispatched:
            health["last_dispatch"] = now.isoformat()
        if count:
            health["missed"] = int(health.get("missed", 0) or 0) + count
        health["missed_log"] = missed_log(health, count, now, name=name)

    gs.update_runtime_health(_HUB_NAME, change)


def _waiting_runs(name: str) -> int:
    """Runs of workflow `name` queued and not yet started (scheduled or not),
    counted up to BACKLOG_WARN + 1."""
    return len(_DBOS.list_workflows(name=name, status=["ENQUEUED"], limit=BACKLOG_WARN + 1,
                                    load_input=False, load_output=False))


def _check_backlog(gs, name: str) -> None:
    """Warn while a workflow's queue of waiting runs is past BACKLOG_WARN, and
    record it in runtime health (`backlog`) for the Console and the CLI."""
    try:
        waiting = _waiting_runs(name)
    except Exception:  # noqa: BLE001 — a signal only, never a dispatch failure
        log.debug("workflows: could not count waiting runs of %r", name, exc_info=True)
        return
    over = waiting > BACKLOG_WARN

    def change(health: dict) -> None:
        backlog = dict(health.get("backlog") or {})
        if over:
            backlog[name] = {"waiting": waiting,
                             "at": datetime.now(timezone.utc).isoformat()}
        else:
            backlog.pop(name, None)
        health["backlog"] = backlog

    if over or name in (gs.runtime_health(_HUB_NAME).get("backlog") or {}):
        gs.update_runtime_health(_HUB_NAME, change)
    if over:
        log.warning(
            "workflows: %r has more than %d runs waiting to start: a run takes longer than "
            "the schedule's interval, and every slot waits for the previous run. Shorten the "
            "run or lengthen the schedule.", name, BACKLOG_WARN)


class DispatchFailed(RuntimeError):
    """Some scheduled workflows could not be queued in a tick. Their slots are
    already counted as missed; the rest of the tick ran."""


def tick(*, last: datetime, now: datetime | None = None, why: str | None = None) -> list[str] | None:
    """Dispatcher step: start every scheduled workflow due in (last, now].
    Returns the names started, or None while a backup holds new runs (the
    caller keeps `last`, so a slot inside the hold fires when it ends; runs
    already started in this tick are not repeated, their ids are per slot).
    When the window holds more than one slot, only the latest starts and the
    others are counted as missed, with a warning saying why (`why`, from the
    caller, else the gap). A workflow that cannot be queued has its slot
    counted too, and the tick then raises."""
    from .schedule_grammar import due_between

    now = now or datetime.now(timezone.utc)
    started: list[str] = []
    failed: list[str] = []
    from ..access import store_for

    gs = store_for(_HUB_DIR)
    if gs.schedule_hold():
        return None
    paused = gs.paused_workflows(_HUB_NAME)
    for wf in _REGISTRY.values():
        if not wf.schedule or wf.name in paused:
            continue
        due = None
        queued = False
        try:
            if due_between(wf.schedule, wf.timezone, last, now):
                from .schedule_grammar import next_after

                due = next_after(wf.schedule, wf.timezone, last)
                first, missed = due, 0
                # Keep only the latest slot when a dispatcher is delayed.
                while True:
                    following = next_after(wf.schedule, wf.timezone, due)
                    if following > now:
                        break
                    due, missed = following, missed + 1
                # A backup or a pause can begin while earlier workflows in this
                # tick start, so both are read again right before this one.
                if gs.schedule_hold():
                    return None
                if wf.name in gs.paused_workflows(_HUB_NAME):
                    continue
                start(wf.name, scheduled_at=due.astimezone(timezone.utc).isoformat())
                queued = True
                if missed:
                    gap = (now - last).total_seconds()
                    log.warning(
                        "workflows: %r skipped %d scheduled slot(s) from %s and ran the slot "
                        "at %s: %s", wf.name, missed,
                        first.astimezone(timezone.utc).isoformat(timespec="seconds"),
                        due.astimezone(timezone.utc).isoformat(timespec="seconds"),
                        why or (f"the dispatcher did not look between "
                                f"{last.astimezone(timezone.utc).isoformat(timespec='seconds')} and "
                                f"{now.astimezone(timezone.utc).isoformat(timespec='seconds')} "
                                f"({gap:.0f} s); the event loop or the machine was busy"))
                started.append(wf.name)
                try:   # the run is queued; accounting must not report it failed
                    _record_missed(gs, wf.name, missed, now, dispatched=True)
                    _check_backlog(gs, wf.name)
                except Exception:  # noqa: BLE001
                    log.exception("workflows: could not record the dispatch of %r", wf.name)
        except Exception as exc:  # noqa: BLE001 — one bad schedule never stalls the loop
            failed.append(wf.name)
            log.exception("workflows: dispatch failed for %r", wf.name)
            if due is not None and not queued:
                log.warning("workflows: %r skipped the scheduled slot at %s: it could not be "
                            "queued (%s)", wf.name,
                            due.astimezone(timezone.utc).isoformat(timespec="seconds"),
                            type(exc).__name__)
                try:
                    _record_missed(gs, wf.name, 1, now)
                except Exception:  # noqa: BLE001 — the store may be what failed
                    log.exception("workflows: could not record the skipped slot of %r", wf.name)
    if any(getattr(w, "schedulable", False) for w in _REGISTRY.values()):
        try:
            from . import personal

            started += personal.fire_due(_HUB_DIR, Path(_HUB_DIR).name.lower(), now.timestamp())
        except Exception:  # noqa: BLE001 — team schedules still count as dispatched
            failed.append("personal schedules")
            log.exception("workflows: personal schedules could not be dispatched")
    if failed:
        raise DispatchFailed("Could not dispatch workflows: " + ", ".join(failed))
    return started


def catch_up(since: datetime, now: datetime | None = None) -> list[str]:
    """After downtime: for each workflow declared `catch_up=True`, run the latest
    slot missed in (since, now] once, unless its next slot is close anyway.
    The slot's run id is fixed, so a second call starts nothing new."""
    from .schedule_grammar import next_after

    now = now or datetime.now(timezone.utc)
    started = []
    if _HUB_DIR is not None:
        from ..access import store_for

        if store_for(_HUB_DIR).schedule_hold():
            log.warning("workflows: no catch-up runs while a backup holds new runs")
            return started
    paused = _paused_now()
    for wf in _REGISTRY.values():
        if not (getattr(wf, "catch_up", False) and wf.schedule) or wf.name in paused:
            continue
        try:
            cursor, last = since, None
            for _ in range(100_000):
                cursor = next_after(wf.schedule, wf.timezone, cursor)
                if cursor > now:
                    break
                last = cursor
            if last is None:
                continue
            gap = (cursor - last).total_seconds()
            if (cursor - now).total_seconds() < 0.25 * gap:
                continue
            start(wf.name, scheduled_at=last.astimezone(timezone.utc).isoformat(),
                  envelope={"trigger": "schedule", "scope": "team", "caught_up": True})
            started.append(wf.name)
        except Exception:  # noqa: BLE001 — one workflow never blocks the others
            log.exception("workflows: could not catch up %r", wf.name)
    return started


def downtime_missed(since: datetime, now: datetime | None = None) -> dict:
    """Count scheduled slots that fell in (since, now] while no dispatcher was
    running (e.g. across a bridge restart). Reporting only — the dispatcher does
    NOT back-fill these; this just makes the downtime window visible."""
    from .schedule_grammar import next_after

    now = now or datetime.now(timezone.utc)
    total = 0
    per: dict[str, int] = {}
    paused = _paused_now()
    for wf in _REGISTRY.values():
        if not wf.schedule or wf.name in paused:   # a paused slot is not missed
            continue
        count = 0
        cursor = since
        # Cap the walk so a pathological schedule + long downtime can't spin.
        for _ in range(100_000):
            cursor = next_after(wf.schedule, wf.timezone, cursor)
            if cursor > now:
                break
            count += 1
        if count:
            per[wf.name] = count
            total += count
    return {
        "since": since.astimezone(timezone.utc).isoformat(),
        "until": now.astimezone(timezone.utc).isoformat(),
        "missed": total,
        "by_workflow": per,
    }


def _paused_now() -> set[str]:
    """Paused code workflows of this hub; empty when unreadable, so a count
    errs towards reporting a slot rather than hiding it."""
    if _HUB_DIR is None:
        return set()
    try:
        from ..access import store_for

        return store_for(_HUB_DIR).paused_workflows(_HUB_NAME)
    except Exception:  # noqa: BLE001
        log.warning("workflows: could not read paused workflows", exc_info=True)
        return set()


def without_caught_up(window: dict, caught: list[str]) -> dict:
    """`downtime_missed`'s window less the one slot each caught-up workflow ran."""
    per = {k: v - (1 if k in caught else 0) for k, v in window.get("by_workflow", {}).items()}
    per = {k: v for k, v in per.items() if v > 0}
    return {**window, "by_workflow": per, "missed": sum(per.values())}


def load_workflows(hub_dir) -> int:
    """Import every workflow module under `<hub>/workflows/<name>/`. A workflow
    is any .py there that applies @workflow. Returns how many were registered."""
    _require_init()
    from .._fs import resolve_bucket

    root = resolve_bucket(Path(hub_dir), "workflows")
    before = len(_REGISTRY)
    from .builtin import files as builtin_files

    for py in builtin_files():  # workflows that ship with Hubzoid
        mod_name = f"_hubzoid_builtin_wf_{py.stem}"
        if mod_name in sys.modules:
            continue
        spec = importlib.util.spec_from_file_location(mod_name, py)
        if spec and spec.loader:
            module = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = module
            spec.loader.exec_module(module)
    if root is None or not root.is_dir():
        return len(_REGISTRY) - before
    from .observe import definitions

    errors = [r for r in definitions(hub_dir) if r["error"]]
    if errors:
        raise ValueError(str(errors))
    for wf_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        for py in sorted(wf_dir.glob("*.py")):
            if py.name.startswith("_"):
                continue
            mod_name = f"_hubzoid_wf_{wf_dir.name}_{py.stem}"
            spec = importlib.util.spec_from_file_location(mod_name, py)
            if spec and spec.loader:
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                try:
                    spec.loader.exec_module(module)
                except ModuleNotFoundError as exc:
                    named = _missing_package_at_load(exc, wf_dir.name, py.name)
                    log.error("workflows: failed to load %s: %s", py, named)
                    if named is exc:
                        raise
                    raise named from exc
                except Exception:
                    log.exception("workflows: failed to load %s", py)
                    raise
    return len(_REGISTRY) - before


def _missing_package_at_load(exc: ModuleNotFoundError, workflow: str, file: str) -> ModuleNotFoundError:
    """A workflow file's own top-level import of a package that isn't
    installed where the hub runs: the same error, naming the workflow, the
    package and the fix. A missing Hubzoid module is left as is."""
    package = (exc.name or "").split(".")[0]
    if not package or package == "hubzoid" or getattr(exc, "_hubzoid_named", False):
        return exc
    named = ModuleNotFoundError(
        f"Workflow {workflow!r} needs the Python package {package!r} (imported by workflows/{workflow}/{file}), "
        f"and it is not installed where this hub runs. Add it to the hub's requirements.txt and install it, "
        f"then start the hub again. ({exc})", name=exc.name)
    named._hubzoid_named = True
    return named


def enqueue_options(wf, event=None, partition: str | None = None):
    """One queue/partition policy for schedules, operator runs and events.
    `partition` (a person, for personal runs) gives that person's runs of the
    workflow their own partition on the shared queue."""
    dedicated = wf.concurrency is not None or bool(wf.concurrency_key)
    queue_name = f"{_app_name(_HUB_NAME)}-wf" + (f"-{wf.name}" if dedicated else "")
    options = {"queue_name": wf.queue.name if wf.queue is not None else queue_name}
    if wf.concurrency_key:
        from .webhooks import field
        import json
        value = field((event or {}).get("body", {}), wf.concurrency_key)
        options["queue_partition_key"] = json.dumps(value, sort_keys=True) if value is not None else "missing"
    elif not dedicated:
        options["queue_partition_key"] = wf.name if not partition else f"{wf.name}:{partition}"
    return options


def ready_record():
    return {"version": _APP_VERSION,
            "webhooks": {w.on_webhook: w.name for w in _REGISTRY.values() if w.on_webhook},
            "definitions": {w.name: {"queue": enqueue_options(w)["queue_name"],
                                      "manual_partition": enqueue_options(w).get("queue_partition_key")}
                            for w in _REGISTRY.values()}}
