# Hubzoid workflows. Apache-2.0 licensed like the rest of the repository.
"""Markdown schedule tasks (`<hub>/schedule/*.md`) and scheduled evals, run on DBOS.

This module is only the executor. *When* a task is due is unchanged and lives in
`scheduling.py` / `scheduler.py`: cron in machine-local time, anchors in the
schedule-state file, one catch-up run after downtime, deferral while the hub is
serving chat. When a task is due, the scheduler enqueues one run here on the
hub's markdown queue (one markdown run at a time per hub, across processes), so
every run is durable and appears in the run history next to code workflows.

A run is split into checkpointed steps:

  1. work   - the agent rounds, or the `run:` command. Never repeated: if the
              process dies mid-step, the recovered run reports the interruption
              instead of doing the work again (the same outcome as before DBOS:
              a crashed run waits for its next slot). A webhook run is given
              the exact event files it claimed.
  2. commit - the declared `commit:` paths only; skipped when nothing changed.
  3. push   - `pull --rebase` then push, only when step 2 made a commit. Safe
              to retry. A rebase conflict fails the run cleanly and leaves the
              commit local.
  4. finish - record the result; archive the webhook events the run handled.

All tasks share one registered DBOS workflow (`hz_markdown_task`); the run's
workflow id `md:<task>:<slot>@<hub>` carries the task name, so tasks added or
edited while the hub runs work without re-registering, and the same slot can
never be enqueued twice.

Run ids are namespaced by the hub (its DBOS application name) because a workflow
id is global in a DBOS system database: hubs sharing one PostgreSQL database
used to collide on `md:<task>:<slot>` and `eval:<cases>:<slot>`, and the second
hub silently got the first hub's run and result. Ids written before the
namespace (`md:<task>:<slot>`) are still read, so runs queued or running across
an upgrade are listed, re-queued and cancelled as before.
"""
from __future__ import annotations

import asyncio
import os
import logging
from datetime import datetime
from pathlib import Path

log = logging.getLogger("hubzoid.workflows")

MD_WORKFLOW = "hz_markdown_task"
# What the commit step returns on a hub with no checkout, in place of a commit
# sha: the hub change the task's files were handed to the publisher as.
PUBLISH_MARK = "publish:#"
EVAL_WORKFLOW = "hz_eval_suite"
_FNS: dict = {}


def hub_namespace(hub_name: str | None = None) -> str:
    """The hub's part of a run id: its DBOS application name (lowercase letters,
    digits and hyphens, unique per hub name). Defaults to the hub this process's
    workflow engine was initialised for."""
    from . import runtime

    name = hub_name or runtime._HUB_NAME
    if not name:
        raise RuntimeError("workflows.init(hub_dir) must run before markdown work is queued")
    return runtime._app_name(name)


def run_id(task_name: str, slot: str, hub_name: str | None = None) -> str:
    """`md:<task>:<slot>@<hub>`: one run of a task for one slot in one hub."""
    return f"md:{task_name}:{slot}@{hub_namespace(hub_name)}"


def run_prefix(task_name: str) -> str:
    """The id prefix every run of a task shares, namespaced or not. Lists scope
    it to this hub by DBOS application."""
    return f"md:{task_name}:"


def eval_run_id(names: list[str], slot: str, hub_name: str | None = None) -> str:
    """`eval:<case,case>:<slot>@<hub>`: one scheduled eval suite run in one hub."""
    return f"eval:{','.join(sorted(names))}:{slot}@{hub_namespace(hub_name)}"


def task_name_from_id(workflow_id: str) -> str | None:
    """The markdown task a run belongs to, from its workflow id: `md:<task>:<slot>@<hub>`
    (or `md:<task>:<slot>` before hub namespaces), plus `:requeued` for each time a
    code change re-queued it."""
    if not workflow_id.startswith("md:"):
        return None
    rest = workflow_id[3:]
    while rest.endswith(":requeued"):
        rest = rest[: -len(":requeued")]
    return rest.rsplit(":", 1)[0] if ":" in rest else rest


def slot_from_id(workflow_id: str) -> str | None:
    """The slot part of `md:<task>:<slot>@<hub>[:requeued...]`: a schedule slot
    (`20260101T0900`), `manual-...` (CLI, Console, live owner) or `events-...`
    (a legacy markdown webhook task)."""
    if not workflow_id.startswith("md:"):
        return None
    rest = workflow_id[3:]
    while rest.endswith(":requeued"):
        rest = rest[: -len(":requeued")]
    if ":" not in rest:
        return None
    return rest.rsplit(":", 1)[1].split("@", 1)[0]


def is_scheduled_slot(slot: str | None) -> bool:
    """Whether a run's slot is a cron slot, the only kind a schedule pause counts."""
    import re

    return bool(slot and re.fullmatch(r"\d{8}T\d{4}", slot))


def register(DBOS, hub_dir: Path, hub_name: str) -> None:
    """Register the markdown-task and eval-suite workflows (called by init)."""
    from .. import schedule_runner as runner
    from .. import scheduling as sch
    from . import runtime

    owner = runtime._OWNER   # the engine owner these definitions belong to

    def _guard():
        # Before each side effect: a process that lost ownership stops here,
        # and the run stays recoverable (ownership.OwnershipLost).
        if owner is not None:
            owner.assert_owned()

    def _task(task_name: str, overrides: dict):
        tasks, _ = sch.load_tasks(hub_dir)
        task = next((t for t in tasks if t.name == task_name), None)
        if task is None:
            raise LookupError(f"schedule/{task_name}.md no longer exists")
        for key in ("timeout", "max_rounds", "model"):
            if overrides.get(key):
                setattr(task, key, overrides[key])
        return task

    @DBOS.step(name="hz_md_identity")
    def identify(task_name: str, overrides: dict) -> dict:
        """Who this run acts as, decided once: recovery replays this output."""
        from .identity import resolve

        task = _task(task_name, overrides)
        return resolve(hub_dir, hub=hub_name.lower(), run_as=task.run_as,
                       legacy_subject=runner.service_subject(task_name),
                       what=f"Scheduled task {task_name!r}").to_dict()

    @DBOS.step()
    def work(task_name: str, overrides: dict, run: str, claimed: list[str],
             identity: dict) -> dict:
        from .identity import RunIdentity
        from .state import WorkflowState
        from .. import db

        marker = WorkflowState(db.operational_engine(hub_dir), hub_name, f"md:{task_name}")
        key = f"started:{run}"
        if key in marker:
            return {"result": "error", "rounds": 0, "summary": "",
                    "error": "interrupted by a restart; not re-run (the next slot runs it)",
                    "run_log": marker[key]}
        task = _task(task_name, overrides)
        task.run_id = run
        # The run is told exactly which webhook events it owns, so one that
        # lands after the claim is left for the next run.
        events = [p for p in claimed if Path(p).exists()]
        if claimed and not events:
            return {"result": "done", "rounds": 0, "summary": "its events were already handled",
                    "error": "", "run_log": None}
        marker[key] = "starting"
        result = asyncio.run(runner.run_task(hub_dir, task, capture=False, events=events,
                                             identity=RunIdentity.from_dict(identity)))
        run_log = str(result.run_log) if result.run_log else None
        marker[key] = run_log or "no log"
        return {"result": result.result, "rounds": result.rounds, "summary": result.summary,
                "error": result.error, "run_log": run_log}

    @DBOS.step()
    def commit(task_name: str, overrides: dict, summary: str, started: str) -> str | None:
        task = _task(task_name, overrides)
        message = runner.commit_message(task, summary, started)
        from .. import schedule_publish

        if schedule_publish.wanted(hub_dir):
            # No checkout (a hub built into an image): the publisher writes the
            # files to the repository. No sha here, so the push step is skipped.
            change = schedule_publish.hand_over(hub_dir, task, message)
            return f"{PUBLISH_MARK}{change['id']}" if change else None
        return runner.commit_paths(hub_dir, task.commit, message)

    @DBOS.step(retries_allowed=True, max_attempts=2)
    def push() -> None:
        runner.push_head(hub_dir)

    @DBOS.step()
    def finish(task_name: str, outcome: dict, claimed: list[str], started: str,
               overrides: dict | None = None) -> None:
        sch.ScheduleState(hub_dir).record_fired(
            task_name, datetime.fromisoformat(started), result=outcome["result"],
            run_log=outcome.get("run_log"))
        if claimed and outcome["result"] == "done":
            from ..inbound.webhook import archive_events

            archive_events([Path(p) for p in claimed if Path(p).exists()])
        # One anonymous run count per finished task (docs/telemetry.md). In
        # this step, not the workflow body, so a replay does not count it again.
        try:
            from .. import telemetry

            took = (datetime.now() - datetime.fromisoformat(started)).total_seconds()
            model = getattr(_task(task_name, overrides or {}), "model", None) or os.environ.get("MODEL")
            from ..usage import markdown_origin

            telemetry.run_finished(hub_dir, kind="task", trigger=markdown_origin(DBOS.workflow_id, claimed),
                                   surface="workflow", model=model,
                                   outcome="ok" if outcome["result"] == "done" else (
                                       "error" if outcome["result"] == "error" else "stopped"),
                                   seconds=took)
        except Exception:  # noqa: BLE001
            pass

    @DBOS.workflow(name=MD_WORKFLOW)
    def md_task(task_name: str, claimed: list[str], overrides: dict) -> dict:
        _guard()
        run = DBOS.workflow_id
        started = datetime.now().isoformat(timespec="seconds")
        try:
            identity = identify(task_name, overrides)
        except Exception as exc:  # noqa: BLE001 — no account: record the failed slot
            outcome = {"result": "error", "rounds": 0, "summary": "", "error": str(exc),
                       "run_log": None}
            finish(task_name, outcome, claimed, started, overrides)
            raise   # the IdentityError itself: its fix is shown to the hub's managers
        _guard()
        outcome = work(task_name, overrides, run, claimed, identity)
        if outcome["result"] == "done":
            task = _task(task_name, overrides)
            if task.commit:
                try:
                    _guard()
                    sha = commit(task_name, overrides, outcome["summary"], started)
                    if sha and sha.startswith(PUBLISH_MARK):
                        # No commit here: the files went to the publisher as a hub change.
                        outcome["publish_change"] = int(sha.removeprefix(PUBLISH_MARK))
                        sha = None
                    outcome["commit_sha"] = sha
                    # Push only this run's commit: with nothing committed, a
                    # push would publish whatever else is unpushed locally.
                    if task.push and sha:
                        _guard()
                        push()
                        outcome["pushed"] = True
                except Exception as exc:  # noqa: BLE001 — a git failure fails the run
                    outcome["result"] = "error"
                    outcome["error"] = f"{type(exc).__name__}: {exc}"
        _guard()
        finish(task_name, outcome, claimed, started, overrides)
        if outcome["result"] == "error":
            raise RuntimeError(outcome.get("error") or "scheduled task failed")
        return outcome

    @DBOS.step()
    def run_evals(names: list[str], now_iso: str) -> dict:
        from ..evals import schedule as evals_schedule

        cases = [c for c in evals_schedule.scheduled_cases(hub_dir) if c.name in names]
        if not cases:
            return {"cases": 0}
        state = sch.ScheduleState(hub_dir)
        suite = asyncio.run(evals_schedule.run_due(hub_dir, cases, state,
                                                   now=datetime.fromisoformat(now_iso)))
        return {"cases": len(cases), "failed": [c.name for c in suite.cases if not c.passed]}

    @DBOS.workflow(name=EVAL_WORKFLOW)
    def eval_suite(names: list[str], now_iso: str) -> dict:
        _guard()
        result = run_evals(names, now_iso)
        if result.get("failed"):
            raise RuntimeError("Eval suite failed")
        return result

    _FNS["md_task"] = md_task
    _FNS["eval_suite"] = eval_suite


def enqueue_task(task_name: str, slot: str, claimed: list[str] | None = None,
                 overrides: dict | None = None):
    """Queue one run of a markdown task. The same (task, slot) is only ever queued
    once. Returns the DBOS handle."""
    from dbos import SetWorkflowID

    from . import runtime

    with SetWorkflowID(run_id(task_name, slot)):
        return runtime._MD_QUEUE.enqueue(_FNS["md_task"], task_name,
                                         list(claimed or []), dict(overrides or {}))


def active_runs(task_name: str) -> list[str]:
    """Ids of this task's runs that are queued or running, in this hub. The
    prefix matches ids from before hub namespaces too; DBOS scopes the list to
    this hub's application."""
    from dbos import DBOS

    return [w.workflow_id for w in DBOS.list_workflows(
        workflow_id_prefix=run_prefix(task_name), status=["PENDING", "ENQUEUED", "DELAYED"],
        load_input=False, load_output=False)]


def enqueue_evals(names: list[str], now: datetime):
    from dbos import SetWorkflowID

    from . import runtime

    slot = now.strftime("%Y%m%dT%H%M")
    with SetWorkflowID(eval_run_id(names, slot)):
        return runtime._MD_QUEUE.enqueue(_FNS["eval_suite"], list(names), now.isoformat())
