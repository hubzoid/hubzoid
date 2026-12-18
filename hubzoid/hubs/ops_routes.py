"""Run a hub over HTTP: its state, a checked reload, its log and its evals.

    GET  /api/hubs/{hub_id}/status                 the hub's state in the running deployment
    POST /api/hubs/{hub_id}/reload                 check the folder, then restart it (drained)
    GET  /api/hubs/{hub_id}/logs?lines=200         the hub's recent output, redacted
    POST /api/hubs/{hub_id}/evals/runs             start the hub's eval cases (202)
    GET  /api/hubs/{hub_id}/evals/runs/{run_id}    one run started here: its state and result

These are ``hubzoid status``, ``reload``, ``logs`` and ``eval run`` for a
program or an AI agent that has an API key but no shell on the server. The
hub's administrators use them (anyone else gets 404, as for the hub's
settings). The log is for organization administrators only, because a log can
hold what people asked. Writes need the site's own origin or an API key with
``manage``.

Status, reload and the log talk to the deployment's supervisor (``hubzoid
run`` or ``hubzoid gateway``). A hub started without one, such as a bridge run
on its own, answers status with ``supervised: false`` and refuses reload and
the log with 409 ``not_supervised``.

A reload checks the folder here first, the way ``hubzoid reload`` does, and
answers 422 ``hub_has_problems`` with the problems when it would not start.
Otherwise it answers 202 and the supervisor drains and restarts the hub: the
answer is sent before this process stops, so poll the status until the state
is ``ready`` again.

An eval run runs here, in the hub's own process, one at a time. It runs as
the caller unless a case names its own ``run_as``, is recorded with
``trigger: "api"`` and writes the same results file as ``hubzoid eval run``
(read it under ``/portal/api/evals/runs/{stamp}?hub=<key>``). The run's state is kept in
memory: after a restart, read the results files instead.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .. import hub_access, hub_routes
from ..assertions import hub_key
from ..chat.common import error

log = logging.getLogger("hubzoid.hubs.ops")

_NO_STORE = {"Cache-Control": "no-store"}
#: Set by the supervisor on every process it starts: its state folder.
ENV_STATE = "HUBZOID_SUPERVISOR_STATE"
MAX_LOG_LINES = 1000
MAX_GRACE = 600.0
#: Eval runs kept in memory per hub, newest last.
KEEP_RUNS = 20


def _state_dir() -> Path | None:
    raw = (os.environ.get(ENV_STATE) or "").strip()
    return Path(raw) if raw else None


def _supervisor(op: str, **payload) -> dict | None:
    """One command to this deployment's supervisor, or None when this hub has
    none. A supervisor that does not answer is a 503."""
    from .. import supervisor as sup_lib

    state = _state_dir()
    if state is None or not sup_lib.control_file(state).is_file():
        return None
    try:
        return sup_lib.request(state, {"op": op, **payload}, timeout=30.0)
    except (ConnectionError, OSError, ValueError) as exc:
        raise error(503, "supervisor_unavailable", f"The deployment did not answer: {exc}") from None


def _not_supervised() -> Exception:
    return error(409, "not_supervised", "This hub runs without `hubzoid run` or `hubzoid gateway`, so there "
                                        "is no supervisor to restart it or keep its log. Restart it the way "
                                        "it was started.")


def _surface(request: Request) -> str:
    from ..access.session import _key_only

    return "api" if _key_only(request) else "console"


def _audit(hub_dir: Path, request: Request, who, action: str, subject: str | None = None) -> None:
    from ..access import store_for

    try:
        store_for(hub_dir).audit_event(who.email, action, subject=subject, hub=hub_key(hub_dir),
                                       permission="hub.manage", surface=_surface(request),
                                       request_id=hub_access.request_id(request))
    except Exception:  # noqa: BLE001 - the action stands; the failure is logged
        log.warning("hubs: could not record %s in the audit log", action, exc_info=True)


async def _json_body(request: Request) -> dict:
    raw = await request.body()
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        raise error(422, "invalid_request", "Send the request body as JSON.") from None
    if not isinstance(data, dict):
        raise error(422, "invalid_request", "Send a JSON object.")
    return data


def check_folder(hub_dir: Path) -> list[str]:
    """`hubzoid reload`'s check: load the folder the way the bridge will, in a
    separate process (tools are code). Problems as lines; none means go ahead."""
    try:
        out = subprocess.run([sys.executable, "-m", "hubzoid", "check-hub", str(hub_dir)],
                             capture_output=True, text=True, timeout=120, env=dict(os.environ))
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [f"could not check the hub: {exc}"]
    if out.returncode == 0:
        return []
    return [line for line in (out.stdout + out.stderr).splitlines() if line.strip()][-20:] or \
        [f"check failed (status {out.returncode})"]


class _EvalRuns:
    """Eval runs started over HTTP in this process: one at a time."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.runs: dict[str, dict] = {}
        self.running: str | None = None

    def start(self, row: dict) -> bool:
        with self.lock:
            if self.running is not None:
                return False
            self.running = row["run_id"]
            self.runs[row["run_id"]] = row
            for old in list(self.runs)[:-KEEP_RUNS]:
                if old != self.running:
                    self.runs.pop(old, None)
            return True

    def finish(self, run_id: str, **changes) -> None:
        with self.lock:
            self.runs.get(run_id, {}).update(changes, finished=time.time())
            if self.running == run_id:
                self.running = None

    def get(self, run_id: str) -> dict | None:
        with self.lock:
            row = self.runs.get(run_id)
            return dict(row) if row else None


def _run_body(row: dict, hub: str) -> dict:
    out = {k: row.get(k) for k in ("run_id", "status", "started", "finished", "cases", "judge",
                                   "run_as", "stamp", "passed", "total", "failed", "error")}
    if row.get("stamp"):
        out["result"] = f"/portal/api/evals/runs/{row['stamp']}?hub={quote(hub)}"
    return out


def build_router(hub_dir: Path, inflight=None):
    hub_dir = Path(hub_dir)
    router = hub_routes.router(hub_dir, tags=["hub operations"])
    evals = _EvalRuns()
    reloading = {"at": 0.0, "checking": False}

    @router.get("/status")
    def status(request: Request):
        hub_access.hub_admin(request, hub_dir)
        out = _supervisor("status")
        key = hub_key(hub_dir)
        if out is None:
            return JSONResponse({"hub": key, "supervised": False, "state": "ready", "pid": os.getpid(),
                                 "reload_needed": None}, headers=_NO_STORE)
        unit = next((u for u in out.get("units", []) if u.get("hub") == key), None)
        if unit is None:
            raise error(404, "hub_not_found", "The deployment does not list this hub.")
        body = {"supervised": True, **{k: unit.get(k) for k in (
            "hub", "slug", "state", "pid", "since", "restarts", "last_exit", "error", "retry_in", "reload_needed")}}
        return JSONResponse(body, headers=_NO_STORE)

    @router.post("/reload")
    async def reload(request: Request):
        who = hub_access.hub_admin(request, hub_dir)
        hub_access.same_origin(request)
        body = await _json_body(request)
        grace = body.get("grace")
        if grace is not None and (isinstance(grace, bool) or not isinstance(grace, (int, float))
                                  or not 0 <= grace <= MAX_GRACE):
            raise error(422, "validation_failed", f"grace is a number of seconds from 0 to {int(MAX_GRACE)}.")
        state = _state_dir()
        from .. import supervisor as sup_lib

        if state is None or not sup_lib.control_file(state).is_file():
            raise _not_supervised()
        if reloading["checking"] or time.monotonic() - reloading["at"] < 5.0:
            raise error(409, "reload_running", "A reload of this hub has just started. Poll its status.")
        # Taken before the folder check yields, however long it runs, so a
        # second reload sent meanwhile gets 409 instead of a second restart.
        reloading["checking"] = True
        try:
            problems = await run_in_threadpool(check_folder, hub_dir)
        finally:
            reloading["checking"] = False
        if problems:
            raise error(422, "hub_has_problems", "The hub's folder has problems, so it was not restarted. "
                                                 "Fix them and reload again.", problems=problems)
        reloading["at"] = time.monotonic()
        _audit(hub_dir, request, who, "hub_reload")
        key = hub_key(hub_dir)

        def go() -> None:
            # The supervisor drains this process and starts a new one, so the
            # answer below is sent first and nothing waits for this call.
            time.sleep(0.5)
            try:
                sup_lib.request(state, {"op": "reload", "hubs": [key], "grace": grace})
            except Exception:  # noqa: BLE001 - this process may already be stopping
                log.info("hubs: reload of %s handed to the supervisor", key, exc_info=True)

        threading.Thread(target=go, name="hub-reload", daemon=True).start()
        return JSONResponse({"hub": key, "state": "reloading", "status": f"/api/hubs/{key}/status"},
                            status_code=202, headers=_NO_STORE)

    @router.get("/logs")
    def logs(request: Request, lines: int = 200):
        from ..redaction import scrub_text

        who = hub_access.hub_admin(request, hub_dir)
        if not who.org_admin:
            raise error(403, "permission_denied", "Only organization administrators read a hub's log.")
        if not 1 <= lines <= MAX_LOG_LINES:
            raise error(422, "validation_failed", f"lines is from 1 to {MAX_LOG_LINES}.")
        out = _supervisor("logs", hub=hub_key(hub_dir), lines=lines)
        if out is None:
            raise _not_supervised()
        if not out.get("ok"):
            raise error(404, "hub_not_found", out.get("error") or "The deployment does not list this hub.")
        _audit(hub_dir, request, who, "hub_logs_read")
        return JSONResponse({"hub": hub_key(hub_dir), "lines": [scrub_text(x) for x in out.get("lines", [])]},
                            headers=_NO_STORE)

    @router.post("/evals/runs")
    async def start_evals(request: Request):
        from ..evals import suite as suite_lib
        from ..evals.cases import EvalCaseError

        who = hub_access.hub_admin(request, hub_dir)
        hub_access.same_origin(request)
        body = await _json_body(request)
        names = body.get("cases")
        if names is not None and (not isinstance(names, list) or not all(isinstance(n, str) for n in names)
                                  or not names):
            raise error(422, "validation_failed", "cases is a list of eval case names, or left out for all.")
        judge = body.get("judge", True)
        if not isinstance(judge, bool):
            raise error(422, "validation_failed", "judge is true or false.")
        try:
            cases = await run_in_threadpool(suite_lib.select_cases, hub_dir.resolve(), names)
        except EvalCaseError as exc:
            raise error(422, "validation_failed", str(exc)) from None
        if not cases:
            raise error(422, "no_cases", "This hub has no enabled eval cases. Add one in evals/.")
        from .. import drain as drain_lib

        if drain_lib.active():
            raise error(503, "draining", drain_lib.MESSAGE, retryable=True)
        run_id = uuid.uuid4().hex[:16]
        row = {"run_id": run_id, "status": "running", "started": time.time(), "finished": None,
               "cases": [c.name for c in cases], "judge": judge, "run_as": who.email}
        if not evals.start(row):
            raise error(409, "eval_running", "An eval run of this hub is still going. Poll it, then start again.",
                        run_id=evals.running)
        _audit(hub_dir, request, who, "eval_run", subject=",".join(row["cases"])[:300])

        # Running work, like a chat answer: a stop or reload drains it
        # (`server._busy`) before the process ends, so its results are saved.
        held = [inflight is not None]
        if held[0]:
            inflight.enter()

        def release() -> None:
            if held[0]:
                held[0] = False
                inflight.leave()

        async def run() -> None:
            try:
                _path, suite = await suite_lib.arun_cases(hub_dir, cases, judge=judge, run_as=who.email,
                                                          trigger="api")
                results = list(getattr(suite, "cases", None) or [])
                passed = sum(1 for c in results if c.passed)
                evals.finish(run_id, status="passed" if getattr(suite, "ok", passed == len(results)) else "failed",
                             stamp=getattr(suite, "stamp", None) or _path.stem, passed=passed,
                             total=len(results), failed=[c.name for c in results if not c.passed])
            except asyncio.CancelledError:
                evals.finish(run_id, status="cancelled")
                raise
            except Exception as exc:  # noqa: BLE001 - the run's state says what went wrong
                from ..redaction import scrub_error

                log.warning("hubs: eval run %s failed", run_id, exc_info=True)
                evals.finish(run_id, status="error", error=scrub_error(exc, limit=500))
            finally:
                release()

        task = asyncio.get_running_loop().create_task(run())
        request.app.state.__dict__.setdefault("hz_eval_tasks", set()).add(task)
        task.add_done_callback(lambda t: request.app.state.__dict__.get("hz_eval_tasks", set()).discard(t))

        def never_ran(t) -> None:
            # Cancelled before its first step, the run's own finally never ran.
            if held[0]:
                release()
                if (evals.get(run_id) or {}).get("status") == "running":
                    evals.finish(run_id, status="cancelled")

        task.add_done_callback(never_ran)
        return JSONResponse(_run_body(row, hub_key(hub_dir)), status_code=202,
                            headers={**_NO_STORE, "Location": f"/api/hubs/{hub_key(hub_dir)}/evals/runs/{run_id}"})

    @router.get("/evals/runs/{run_id}")
    def read_evals(run_id: str, request: Request):
        hub_access.hub_admin(request, hub_dir)
        row = evals.get(run_id)
        if row is None:
            raise error(404, "not_found", "No eval run with this ID was started here since the hub last "
                                          f"started. Read the results under /portal/api/evals/runs?hub={quote(hub_key(hub_dir))}.")
        return JSONResponse(_run_body(row, hub_key(hub_dir)), headers=_NO_STORE)

    return router


def mount(app, hub_dir, **ctx) -> None:
    app.include_router(build_router(Path(hub_dir), inflight=ctx.get("inflight")))
