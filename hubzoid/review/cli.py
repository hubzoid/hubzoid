"""``hubzoid review``: read other people's chats, read only, each read logged.

    hubzoid review list ./hub [--filter correction|rating_down|failed|finding] [--q "refund"]
    hubzoid review read ./hub <chat id>
    hubzoid review log ./hub                      (the owner)
"""
from __future__ import annotations

from pathlib import Path

import typer

from ..control import cli_common as cc
from ..learnings.cli import HUB, JSON, USER, _hub, _when, _who
from . import service

review_app = typer.Typer(help="Read other people's chats with a hub, read only. Every read is logged.",
                         no_args_is_help=True)


@review_app.command("list")
def list_cmd(hub: Path = HUB, flt: str = typer.Option(None, "--filter"), q: str = typer.Option(None, "--q"),
             limit: int = typer.Option(25, "--limit"), user: str = USER, as_json: bool = JSON) -> None:
    """A page of chats, newest first."""
    hub = _hub(hub, as_json)
    try:
        out = service.list_chats(hub, reviewer=_who(hub, user), via="cli", credential="cli", flt=flt, query=q,
                                 limit=limit)
    except service.ReviewError as exc:
        cc.fail(exc.status, exc.code, exc.message, as_json)

    def human(o):
        typer.echo(o["notice"])
        for c in o["chats"]:
            typer.echo(f"{c['id']}  {_when(c['updated_at'])}  {c['owner']:<28} {c['messages']:>3} msgs  {c['title']}")
        if not o["chats"]:
            typer.echo("No chats.")
    cc.emit(out, as_json, human=human)


@review_app.command("read")
def read_cmd(hub: Path = HUB, chat: str = typer.Argument(...), user: str = USER, as_json: bool = JSON) -> None:
    """One chat, read only."""
    hub = _hub(hub, as_json)
    try:
        out = service.read_chat(hub, chat, reviewer=_who(hub, user), via="cli", credential="cli")
    except service.ReviewError as exc:
        cc.fail(exc.status, exc.code, exc.message, as_json)

    def human(o):
        typer.echo(f"{o['title']}  ({o['owner']})")
        for m in o["messages"]:
            tools = f"  [tools: {', '.join((t['name'] or '?') + (' failed' if t['failed'] else '') for t in m['tools'])}]" \
                if m["tools"] else ""
            typer.echo(f"\n{m['role']}{' (failed)' if m['failed'] else ''}: {m['text']}{tools}")
    cc.emit(out, as_json, human=human)


@review_app.command("log")
def log_cmd(hub: Path = HUB, limit: int = typer.Option(50, "--limit"), as_json: bool = JSON) -> None:
    """Who read which chats, when and how. The owner, on their own laptop."""
    hub = _hub(hub, as_json)
    out = {"items": service.read_log(hub, viewer="", owner_only=True, limit=limit)}

    def human(o):
        for r in o["items"]:
            typer.echo(f"{_when(r['at'])}  {r['reviewer']:<28} {r['action']:<7} {r['via']:<4} "
                       f"{len(r['conversations'])} chats  {'(admin) ' if r['admin'] else ''}{r['query'] or ''}")
    cc.emit(out, as_json, human=human)
