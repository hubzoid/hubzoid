# Hubzoid workflows. Apache-2.0 licensed like the rest of the repository.
"""What happens after a run ends: which report series are still live, the
personal schedule's bookkeeping and notices, and the "your report is ready"
email for a Run for me run that outlived the chat's wait.

Called from the workflow wrapper after the author's function returns or
raises. Best effort: a failure here is logged and never changes the run's
own outcome. Everything is idempotent per run id, so a replayed run doesn't
count or notify twice.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

log = logging.getLogger("hubzoid.workflows")

#: Fixed wording for why a run stopped. Raw errors can hold secrets or data,
#: so chat and email only ever say one of these; the Console has the detail.
CAUSES = {
    "timeout": "it timed out",
    "access": "access changed",
    "inputs": "inputs changed",
    "removed": "the workflow was removed",
    "error": "it stopped with an error",
    "dispatch": "it could not be queued",
    # a work item's clean stop (see STOPS)
    "denied": "a person denied it",
    "abandoned": "a person stopped it",
    "refused": "the other system refused it",
    "unattended": "nobody could approve it",
    "scope": "it went beyond what it may do",
    "not_allowed": "it was not allowed",
    "stopped": "it could not go on",
}

#: A work item's clean stop code -> its cause in CAUSES. Chat is told only
#: these, never the stop's own message, which can quote a model or a request.
STOPS = {
    "approval_denied": "denied",
    "operation_abandoned": "abandoned",
    "operation_rejected": "refused",
    "approval_unavailable": "unattended",
    "scope_exceeded": "scope",
    "permission_denied": "not_allowed",
}


def cause_of(error: BaseException | None) -> str:
    """The fixed reason code for a failed run."""
    if error is None:
        return "error"
    from .identity import IdentityError
    from .inputs import InputError

    if isinstance(error, IdentityError):
        return "access"
    if isinstance(error, InputError):
        return "inputs"
    name = type(error).__name__.lower()
    if "timeout" in name or "deadline" in name:
        return "timeout"
    return "error"


def finished(hub_dir, hub: str, workflow: str, run_id: str, env: dict, *, ok: bool,
             error: BaseException | None = None, published: list | None = None,
             tool_wait: float = 60.0, result=None, parked: bool = False,
             stopped: str | None = None) -> None:
    """``parked``: the run waits for a person (not an outcome). ``stopped``: a
    work item's clean stop code; the run is ok, and its chat is told why it stopped."""
    hub_dir = Path(hub_dir)
    trigger = env.get("trigger")
    if not parked:  # a pause is not an outcome
        _count(hub_dir, run_id, env, ok=ok, error=error, stopped=stopped)
    try:
        from ..artifacts import series

        series.finish_run(hub_dir, hub, workflow, run_id, trigger=trigger,
                          scope=env.get("scope"), schedule_id=env.get("schedule_id"), ok=ok)
    except Exception:  # noqa: BLE001
        log.exception("workflows: could not update report links after run %s", run_id)
    cause = None if ok else cause_of(error)
    try:
        if trigger == "personal_schedule" and env.get("schedule_id"):
            from . import personal

            personal.after_run(hub_dir, hub, env, run_id, ok=ok, cause=cause,
                               published=list(published or []))
        elif trigger in ("tool", "api") and ok and env.get("acts_as"):
            from .personal import email_on

            started = env.get("started_at") or 0
            if started and time.time() - started > tool_wait and email_on(hub_dir):
                _ready_email(hub_dir, hub, workflow, run_id, env, list(published or []))
    except Exception:  # noqa: BLE001
        log.exception("workflows: could not finish bookkeeping for run %s", run_id)
    if env.get("chat") and not parked:  # started from a chat: the outcome goes back there (a pause is not one)
        try:
            from .chat_link import post_result

            if stopped:
                post_result(hub_dir, env, workflow, run_id, ok=False, cause=STOPS.get(stopped, "stopped"),
                            published=list(published or []), tool_wait=tool_wait)
            else:
                post_result(hub_dir, env, workflow, run_id, ok=ok, result=result, cause=cause,
                            published=list(published or []), tool_wait=tool_wait)
        except Exception:  # noqa: BLE001 - never changes the run's own outcome
            log.exception("workflows: could not post run %s back to its chat", run_id)


# How a run started, as usage telemetry names it (schema.TRIGGERS).
_TELEMETRY_TRIGGERS = {"schedule": "schedule", "personal_schedule": "schedule", "webhook": "event",
                       "update": "event", "operator": "console", "cli": "cli", "api": "api",
                       "tool": "tool", "manual": "manual", "chat": "chat", "mcp": "mcp"}
_counted: dict[str, None] = {}


def _count(hub_dir: Path, run_id: str, env: dict, *, ok: bool, error: BaseException | None,
           stopped: str | None) -> None:
    """One anonymous run count per run (docs/telemetry.md). A replayed or
    recovered run that finishes again in this process is not counted twice."""
    try:
        if run_id in _counted:
            return
        _counted[run_id] = None
        while len(_counted) > 2000:
            _counted.pop(next(iter(_counted)))
        from .. import telemetry

        started = env.get("started_at")
        seconds = time.time() - started if isinstance(started, (int, float)) and started > 0 else None
        telemetry.run_finished(hub_dir, kind="workflow",
                               trigger=_TELEMETRY_TRIGGERS.get(str(env.get("trigger") or "manual"), "other"),
                               surface="workflow", outcome="stopped" if stopped else ("ok" if ok else "error"),
                               seconds=seconds, error=None if ok else error)
    except Exception:  # noqa: BLE001
        pass


def links_text(published: list) -> str:
    seen, lines = set(), []
    for item in published:
        url = item.get("url")
        if url and url not in seen:
            seen.add(url)
            lines.append(f"{item.get('title') or 'Report'}: {url}")
    return "\n".join(lines)


def _ready_email(hub_dir: Path, hub: str, workflow: str, run_id: str, env: dict,
                 published: list) -> None:
    from .. import email_delivery
    from .identity import RunIdentity
    from .runtime import title_for

    who = env["acts_as"]
    title = title_for(workflow)
    links = links_text(published) or "It finished. Ask me for the report in chat."
    email_delivery.send_to_owner(
        hub_dir, hub=hub, identity=RunIdentity(who, env.get("acts_as_account"), "caller", who),
        subject=f"Your {title} is ready",
        body=f"The report you asked for in chat is ready.\n\n{links}\n",
        workflow=workflow, run_id=run_id, idem_key=f"notice:{run_id}:ready")
