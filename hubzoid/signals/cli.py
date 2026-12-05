"""``hubzoid signals``, ``hubzoid learnings check`` and ``hubzoid data erase``.

    hubzoid signals list ./hub [--kind correction] [--mine]
    hubzoid signals remove ./hub 7
    hubzoid signals opt-out ./hub [--signals on|off] [--offers on|off]
    hubzoid data erase ./hub person@example.com [--dry-run]   (the owner, in their own terminal)
"""
from __future__ import annotations

from pathlib import Path

import typer

from ..control import cli_common as cc
from ..learnings.cli import HUB, JSON, USER, _hub, _owner, _terminal, _when, _who
from . import erase, service

signals_app = typer.Typer(help="Corrections, ratings and other hints for reviewers.", no_args_is_help=True)
data_app = typer.Typer(help="Erase one person's data on a hub.", no_args_is_help=True)


def _account(hub: Path, email: str) -> str:
    from ..auth import users

    u = users.find_by_email(hub, email)
    return str((u or {}).get("id") or email)


@signals_app.command("list")
def list_cmd(hub: Path = HUB, kind: str = typer.Option(None, "--kind"), mine: bool = typer.Option(False, "--mine"),
             limit: int = typer.Option(50, "--limit"), user: str = USER, as_json: bool = JSON) -> None:
    """Signals: everyone's for a reviewer, otherwise your own."""
    from ..learnings import service as ls

    hub = _hub(hub, as_json)
    email = _who(hub, user)
    reviewer = ls.can_review_any(hub, email)
    rows = service.list_(hub, viewer_email=email, reviewer=reviewer, kind=kind, mine=mine, limit=limit)
    out = {"signals": rows, "scope": "everyone's" if reviewer and not mine else "your own"}

    def human(o):
        if not o["signals"]:
            typer.echo("No signals.")
        for s in o["signals"]:
            files = ", ".join(t["path"] for t in s.get("targets") or [])
            typer.echo(f"#{s['id']:<4} {s['kind']:<12} {_when(s['created_at'])}  {s.get('email') or '-'}"
                       f"  {s.get('note') or ''}" + (f"  [read: {files}]" if files else ""))
    cc.emit(out, as_json, human=human)


@signals_app.command("remove")
def remove_cmd(hub: Path = HUB, sid: int = typer.Argument(...), user: str = USER, as_json: bool = JSON) -> None:
    """Take back one of your signals (a manager may remove any)."""
    from ..learnings import service as ls

    hub = _hub(hub, as_json)
    email = _who(hub, user)
    try:
        out = service.remove(hub, sid, actor=email, manager=ls.is_manager(hub, email))
    except service.SignalError as exc:
        cc.fail(exc.status, exc.code, exc.message, as_json)
    cc.emit(out, as_json, human=lambda o: typer.echo(f"Removed signal #{o['id']}."))


@signals_app.command("opt-out")
def optout_cmd(hub: Path = HUB, signals_: str = typer.Option(None, "--signals", help="off: stop recording me"),
               offers_: str = typer.Option(None, "--offers", help="off: mute offers"), user: str = USER,
               as_json: bool = JSON) -> None:
    """Show or change your own opt-out."""
    hub = _hub(hub, as_json)
    email = _who(hub, user)
    acct = _account(hub, email)
    if signals_ is None and offers_ is None:
        out = service.optout(hub, acct)
    else:
        out = service.set_optout(hub, acct, email,
                                 signals_off=None if signals_ is None else signals_.lower() == "off",
                                 offers_off=None if offers_ is None else offers_.lower() == "off")
    cc.emit(out, as_json, human=lambda o: typer.echo(
        f"Signals: {'not recorded' if o['signals'] else 'recorded'}. Offers: {'muted' if o['offers'] else 'shown'}."))


@data_app.command("erase")
def erase_cmd(hub: Path = HUB, person: str = typer.Argument(..., help="Their email."),
              dry_run: bool = typer.Option(False, "--dry-run", help="Show what would go, change nothing."),
              as_json: bool = JSON) -> None:
    """Erase one person's data, after a preview. The owner, in their own terminal."""
    hub = _hub(hub, as_json)
    try:
        p = erase.preview(hub, person)
    except erase.EraseError as exc:
        cc.fail(exc.status, exc.code, exc.message, as_json)

    def show(o):
        typer.echo(f"Erasing the data of {o['email']} on this agent:")
        for k, n in o["goes"].items():
            typer.echo(f"  {n:>5}  {k.replace('_', ' ')}")
        typer.echo("Stays:")
        for s in o["stays"]:
            typer.echo(f"  - {s}")
    if dry_run:
        cc.emit({"preview": p}, as_json, human=lambda o: show(o["preview"]))
        return
    if not _terminal():
        cc.fail(403, "terminal_required", "Erasing needs the owner in their own terminal. Use --dry-run to preview.",
                as_json)
    show(p)
    typed = typer.prompt(f'Type "{p["confirm"]}" to confirm')
    try:
        out = erase.erase(hub, person, actor=_owner(hub).email, confirm=typed, via="cli")
    except erase.EraseError as exc:
        cc.fail(exc.status, exc.code, exc.message, as_json)
    cc.emit(out, as_json, human=lambda o: typer.echo(f"Erased. {o['email']} is on the erasure list, so a "
                                                     "restored backup is erased again when the hub starts."))
