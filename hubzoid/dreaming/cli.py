"""``hubzoid dreaming``.

    hubzoid dreaming status ./hub
    hubzoid dreaming run ./hub [--dry-run] [--since 90d] [--focus prices]
    hubzoid dreaming explain ./hub prices
"""
from __future__ import annotations

from pathlib import Path

import typer

from ..control import cli_common as cc
from ..learnings.cli import HUB, JSON, USER, _hub, _when, _who
from . import service

dreaming_app = typer.Typer(help="Dreaming: review how the agent was used and propose improvements.",
                           no_args_is_help=True)


def _reviewer(hub: Path, email: str, as_json: bool) -> None:
    from ..learnings import service as ls

    if not ls.can_review_any(hub, email):
        cc.fail(403, "permission_denied", "Only reviewers and managers can use Dreaming.", as_json)


def _days(since: str | None) -> int | None:
    if not since:
        return None
    s = since.strip().lower().rstrip("d")
    try:
        return max(1, min(int(s), 365))
    except ValueError:
        raise typer.BadParameter("--since takes days, e.g. 90d") from None


def _show_run(o: dict) -> None:
    s = o.get("summary") or {}
    typer.echo(f"Run #{o['id']}: {o['state']}{' (dry run)' if o['dry_run'] else ''}, "
               f"{o['chats_read']} chats read, {o['model_calls']} model calls")
    if o.get("problem"):
        typer.echo(f"  {o['problem']}")
    if s.get("result"):
        typer.echo(f"  Result: {s['result']}")
    if o["dry_run"] and s:
        typer.echo(f"  Would read {s.get('would_read_chats', 0)} chats and make "
                   f"{s.get('would_make_model_calls', 0)} model calls.")
    for p in s.get("proposed") or []:
        typer.echo(f"  Proposed #{p['learning_id']}: {p['title']} ({p['path']})"
                   + (f"  {p['eval_check']}" if p.get("eval_check") else ""))
    for q in s.get("questions") or []:
        typer.echo(f"  Question: {q['question']}")
    for line in (s.get("progress") or [])[:15]:
        typer.echo(f"  - {line}")


@dreaming_app.command("status")
def status_cmd(hub: Path = HUB, user: str = USER, as_json: bool = JSON) -> None:
    """On or off, schedule, last run, next run, and the nudge."""
    hub = _hub(hub, as_json)
    _reviewer(hub, _who(hub, user), as_json)
    out = service.status(hub)

    def human(o):
        typer.echo(f"Dreaming: {'on' if o['on'] else 'off'}, {o['schedule']}"
                   + (f", next {_when(o['next_due'])}" if o.get("next_due") else ""))
        if o.get("paused_until"):
            typer.echo(f"Paused after a rate limit until {_when(o['paused_until'])}.")
        if o.get("nudge"):
            typer.echo(o["nudge"]["text"])
        if o.get("last_run"):
            _show_run(o["last_run"])
    cc.emit(out, as_json, human=human)


@dreaming_app.command("run")
def run_cmd(hub: Path = HUB, dry_run: bool = typer.Option(False, "--dry-run", help="Count only, no model calls."),
            since: str = typer.Option(None, "--since", help="Read chats from this many days, e.g. 90d."),
            focus: str = typer.Option(None, "--focus", help="Only this topic."), user: str = USER,
            as_json: bool = JSON) -> None:
    """Run Dreaming once now, with it on or off."""
    hub = _hub(hub, as_json)
    email = _who(hub, user)
    _reviewer(hub, email, as_json)
    try:
        out = service.run_now(hub, requested_by=email, dry_run=dry_run, since_days=_days(since), focus=focus)
    except service.DreamError as exc:
        cc.fail(exc.status, exc.code, exc.message, as_json)
    cc.emit(out, as_json, human=_show_run)


@dreaming_app.command("explain")
def explain_cmd(hub: Path = HUB, topic: str = typer.Argument(...), user: str = USER, as_json: bool = JSON) -> None:
    """The incidents on a topic, the people, what was left out and why nothing was proposed."""
    hub = _hub(hub, as_json)
    email = _who(hub, user)
    _reviewer(hub, email, as_json)
    out = service.explain(hub, topic, viewer=email)

    def human(o):
        typer.echo(f"{o['gate']}. State: {o['state']['state']}.")
        people = o["people"]
        typer.echo(f"People: {', '.join(people) if isinstance(people, list) else people}")
        for i in o["incidents"]:
            typer.echo(f"  {_when(i['at'])}  {', '.join(i['kinds'])}"
                       + (f"  files: {', '.join(i['files'])}" if i["files"] else ""))
        for l in o["left_out"]:
            typer.echo(f"Left out: {l}")
        if o.get("why_not"):
            typer.echo(f"Why nothing was proposed: {o['why_not']}")
    cc.emit(out, as_json, human=human)
