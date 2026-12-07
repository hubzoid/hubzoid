"""``hubzoid learning``, ``hubzoid learnings`` and ``hubzoid memory``.

    hubzoid learning status ./hub                 the six switches, the database, where learnings publish
    hubzoid learning set ./hub dreaming on        (the owner, in their own terminal)

    hubzoid learnings list ./hub [--status open|pending|approved]
    hubzoid learnings show ./hub 3
    hubzoid learnings suggest ./hub --file knowledge/pricing.md --replace "..." --text "..." --why "..."
    hubzoid learnings decide ./hub 3              (in your own terminal: shows the diff, asks for a code)
    hubzoid learnings change ./hub 3 --action retire
    hubzoid learnings publish ./hub [--dry-run]
    hubzoid learnings history ./hub
    hubzoid learnings export ./hub > history.csv

    hubzoid memory list ./hub                     the local owner's own entries
    hubzoid memory export ./hub > memory.md
    hubzoid memory forget ./hub 12 | --all

Acts as the account given by ``--user`` (default: the local owner).
"""
from __future__ import annotations

import secrets
import sys
import time
from pathlib import Path

import typer

from ..control import cli_common as cc
from . import log as activity, publisher, service, settings as switches

learning_app = typer.Typer(help="The six switches for Memory, Learnings and Dreaming.", no_args_is_help=True)
learnings_app = typer.Typer(help="Learnings: suggest, review, publish and their history.", no_args_is_help=True)
memory_app = typer.Typer(help="Your own Memory entries on a hub (the local owner).", no_args_is_help=True)

HUB = typer.Argument(..., help="Hub folder.")
LID = typer.Argument(..., help="Learning number.")
JSON = typer.Option(False, "--json", help="Print the API's JSON object.")
USER = typer.Option(None, "--user", help="Act as this account (email). Default: the local owner.")


def _hub(hub: Path, as_json: bool) -> Path:
    hub = Path(hub).resolve()
    if not (hub / "AGENTS.md").is_file():
        cc.fail(400, "invalid_request", f"{hub} is not a hub folder.", as_json)
    from .store import ensure

    ensure(hub)
    from .. import appmode

    if not appmode.auth_enabled(hub):
        # Sign-in off: the local owner owns the hub from the first command, as
        # the bridge does at its first start.
        from ..access.session import LOCAL_OWNER
        from ..auth.users import provision_owner

        try:
            provision_owner(hub, LOCAL_OWNER)
        except Exception:  # noqa: BLE001 - access checks still fail closed
            pass
    return hub


def _owner(hub: Path):
    from .. import auth

    return auth.local_owner(hub)


def _who(hub: Path, user: str | None) -> str:
    return user.strip().lower() if user else _owner(hub).email.lower()


def _terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _run(fn, as_json: bool, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (service.LearningError, switches.SettingsError) as exc:
        cc.fail(exc.status, exc.code, exc.message, as_json, **getattr(exc, "extra", {}))


def _when(ts) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if isinstance(ts, (int, float)) and ts else "-"


# -- learning: the switches -------------------------------------------------------------------
@learning_app.command("status")
def status(hub: Path = HUB, as_json: bool = JSON) -> None:
    """The six switches, which database holds learnings and memory, and publishing."""
    hub = _hub(hub, as_json)
    from .routes import _database

    out = {"switches": switches.detail(hub), "database": _database(hub), "publish": publisher.status(hub)}

    def human(o):
        typer.echo(f"Database: {o['database']}")
        for s in o["switches"]:
            by = f"  (set by {s['updated_by']}, {_when(s['updated_at'])})" if s["updated_by"] else "  (default)"
            typer.echo(f"  {'on ' if s['on'] else 'off'}  {s['key']:<11} {s['label']}{by}")
        p = o["publish"]
        typer.echo(f"Publishing: {'on' if p.get('on') else 'off'}, {p.get('where') or p.get('mode')}"
                   + (f"  ({p['waiting']} approved, not in the files yet)" if p.get("waiting") else ""))
        m = p.get("waiting_for_merge")
        if m:
            typer.echo(f"  Waiting for branch {m['branch']} to be merged into {m['into']}"
                       + (f": {m['pull_request']}" if m.get("pull_request") else " (open a pull request for it)"))
        last = p.get("last")
        if last and last.get("state") in ("blocked", "failed"):
            typer.echo(f"  Last attempt: {publisher.outcome_line(last)}")
    cc.emit(out, as_json, human=human)


@learning_app.command("set")
def set_(hub: Path = HUB, key: str = typer.Argument(..., help=", ".join(switches.SWITCHES)),
         value: str = typer.Argument(..., help="on or off"), as_json: bool = JSON) -> None:
    """Turn a switch on or off. The local owner, in their own terminal."""
    hub = _hub(hub, as_json)
    if value not in ("on", "off"):
        cc.fail(400, "invalid_request", "Say on or off.", as_json)
    owner = _owner(hub).email.lower()
    if not _terminal():
        activity.refused(hub, actor=owner, via="cli", action="setting_refused", kind="setting", target=key,
                         reason="not_a_terminal")
        cc.fail(403, "owner_only", "The owner changes switches in their own terminal or in Settings, Learnings.",
                as_json)
    out = _run(switches.set_, as_json, hub, key, value == "on", actor=owner, via="cli", credential="local")
    cc.emit(out, as_json, human=lambda o: typer.echo(f"{o['key']} is {'on' if o['on'] else 'off'} "
                                                     f"(was {'on' if o['before'] else 'off'})."))


# -- learnings -----------------------------------------------------------------------------
def _line(c: dict) -> str:
    return f"#{c['id']:<4} {c['status']:<11} {c['level']:<9} {c['path']}  {c['title']}"


@learnings_app.command("list")
def list_(hub: Path = HUB, status_: str = typer.Option(None, "--status", help="open, pending, approved, ..."),
          as_json: bool = JSON) -> None:
    hub = _hub(hub, as_json)
    items = [service.public(hub, c, full=False) for c in service.list_(hub, status=status_)]
    cc.emit({"items": items}, as_json, human=lambda o: typer.echo(
        "\n".join(_line(c) for c in o["items"]) or "No learnings."))


@learnings_app.command("show")
def show(hub: Path = HUB, lid: int = LID, as_json: bool = JSON) -> None:
    hub = _hub(hub, as_json)
    ch = service.get(hub, lid)
    if ch is None:
        cc.fail(404, "not_found", f"There is no learning #{lid}.", as_json)
    out = service.public(hub, ch)

    def human(o):
        typer.echo(_line(o))
        typer.echo(f"Suggested by {o['proposed_by']} via {o['proposed_via']} ({o.get('origin')})")
        if o.get("why"):
            typer.echo(f"Why: {o['why']}")
        typer.echo(f"Decision: {o.get('decision')}. In the files: {o.get('files')}.")
        typer.echo("\n" + (o.get("diff") or ""))
    cc.emit(out, as_json, human=human)


@learnings_app.command("suggest")
def suggest(hub: Path = HUB, file: str = typer.Option(None, "--file", help="e.g. knowledge/pricing.md"),
            topic: str = typer.Option(None, "--topic", help="For a new note, instead of --file."),
            text: str = typer.Option(..., "--text"), replace: str = typer.Option(None, "--replace"),
            kind: str = typer.Option(None, "--kind", help="add, correct or remove"),
            why: str = typer.Option(None, "--why"), user: str = USER, as_json: bool = JSON) -> None:
    hub = _hub(hub, as_json)
    path = file
    if not path and topic:
        from .tools import _slug

        path = f"knowledge/_learned/{_slug(topic)}.md"
    ch = _run(service.suggest, as_json, hub, actor=_who(hub, user), via="cli", path=path or "",
              kind=kind or ("correct" if replace else "add"), title=(topic or text)[:300], find_text=replace,
              new_text=text, why=why, present=True, origin="own_words" if _terminal() else "unknown",
              credential="local" if not user else "cli")
    cc.emit(service.public(hub, ch, full=False), as_json, human=lambda o: typer.echo(_line(o)))


@learnings_app.command("decide")
def decide(hub: Path = HUB, lid: int = LID, decision: str = typer.Option(None, "--decision",
           help="approve or reject"), note: str = typer.Option(None, "--note"), user: str = USER,
           as_json: bool = JSON) -> None:
    """A person decides, in their own terminal, after seeing the diff."""
    hub = _hub(hub, as_json)
    ch = service.get(hub, lid)
    if ch is None:
        cc.fail(404, "not_found", f"There is no learning #{lid}.", as_json)
    if not _terminal():
        cc.fail(403, "human_action_required", "A person decides this, in Settings, Learnings, or by running "
                "this command in their own terminal.", as_json, learning_id=lid)
    pub = service.public(hub, ch)
    typer.echo(f"{_line(pub)}\n\n{pub.get('diff') or ''}")
    decision = decision or typer.prompt("Decision (approve, reject)")
    code = secrets.token_hex(2).upper()
    if typer.prompt(f"Type {code} to confirm").strip().upper() != code:
        cc.fail(400, "invalid_request", "The code did not match. Nothing was decided.", as_json)
    out = _run(service.decide, as_json, hub, lid, actor=_who(hub, user), decision=decision,
               revision=ch["revision"], digest=ch["digest"], note=note, via="cli", credential="local", human=True)
    cc.emit(service.public(hub, out, full=False), as_json, human=lambda o: typer.echo(_line(o)))


@learnings_app.command("change")
def change(hub: Path = HUB, lid: int = LID, action: str = typer.Option(..., "--action",
           help="edit, retire or withdraw"), text: str = typer.Option(None, "--text"),
           why: str = typer.Option(None, "--why"), user: str = USER, as_json: bool = JSON) -> None:
    hub = _hub(hub, as_json)
    out = _run(service.change, as_json, hub, lid, actor=_who(hub, user), action=action, new_text=text, why=why,
               via="cli", present=_terminal(), credential="local" if not user else "cli")
    cc.emit(service.public(hub, out, full=False), as_json, human=lambda o: typer.echo(_line(o)))


@learnings_app.command("publish")
def publish(hub: Path = HUB, dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be written."),
            user: str = USER, as_json: bool = JSON) -> None:
    """Write approved learnings and hub changes into the hub's files now."""
    hub = _hub(hub, as_json)
    actor = _who(hub, user)
    if not service.is_manager(hub, actor):
        cc.fail(403, "permission_denied", "Only a manager of this agent can do this.", as_json)
    out = publisher.run_now(hub, actor=actor, dry_run=dry_run)

    def human(o):
        if dry_run:
            typer.echo(f"Target: {o.get('target')}")
            typer.echo("Would write: " + (", ".join(o.get("files") or []) or "nothing"))
            for x in o.get("left_out") or []:
                typer.echo(f"  left out: {x}")
            return
        typer.echo(publisher.outcome_line(o))
    cc.emit(out, as_json, human=human)


@learnings_app.command("history")
def history(hub: Path = HUB, kind: str = typer.Option(None, "--kind"), as_json: bool = JSON) -> None:
    hub = _hub(hub, as_json)
    items = activity.history(hub, kind=kind)
    cc.emit({"items": items}, as_json, human=lambda o: typer.echo("\n".join(
        f"{_when(h['at'])}  {h['actor']:<28} {h['via']:<6} {h['action']:<22} {h['kind']} {h.get('target') or ''}"
        for h in o["items"]) or "Nothing yet."))


@learnings_app.command("export")
def export(hub: Path = HUB) -> None:
    """The activity log as CSV."""
    hub = _hub(hub, False)
    sys.stdout.write(activity.export_csv(hub))


# -- memory: the local owner's own entries -------------------------------------------------------
@memory_app.command("list")
def mem_list(hub: Path = HUB, as_json: bool = JSON) -> None:
    from .. import memories

    hub = _hub(hub, as_json)
    o = _owner(hub)
    items = memories.list_(hub, o.id, email=o.email)
    cc.emit({"items": items}, as_json, human=lambda x: typer.echo(
        "\n".join(f"#{m['id']:<4} {m['origin']:<8} {m['text']}" for m in x["items"]) or "Nothing saved."))


@memory_app.command("export")
def mem_export(hub: Path = HUB) -> None:
    from .. import memories

    hub = _hub(hub, False)
    o = _owner(hub)
    sys.stdout.write(memories.export_md(hub, o.id, o.email))


@memory_app.command("forget")
def mem_forget(hub: Path = HUB, mid: int = typer.Argument(None, help="Entry number."),
               all_: bool = typer.Option(False, "--all", help="Forget every entry."), as_json: bool = JSON) -> None:
    from .. import memories

    hub = _hub(hub, as_json)
    o = _owner(hub)
    try:
        if all_:
            out = {"deleted": memories.delete_all(hub, o.id, o.email, via="cli")}
        elif mid is not None:
            out = memories.delete(hub, o.id, o.email, mid, via="cli")
            out.pop("text", None)
        else:
            cc.fail(400, "invalid_request", "Give an entry number or --all.", as_json)
    except memories.MemoryError_ as exc:
        cc.fail(exc.status, exc.code, exc.message, as_json)
    cc.emit(out, as_json, human=lambda x: typer.echo(
        f"Forgot {x['deleted']} entries." if "deleted" in x else f"Forgot #{x['id']}."))


@learnings_app.command("check")
def check_cmd(hub: Path = HUB, lid: int = LID, limit: int = typer.Option(10, "--limit"), user: str = USER,
              as_json: bool = JSON) -> None:
    """Run the hub's eval cases before and after one learning (no tools run)."""
    from ..signals import check as eval_check

    hub = _hub(hub, as_json)
    email = _who(hub, user)
    ch = _run(service.get, as_json, hub, lid)
    if ch is None or not service.can_review(hub, email, ch["level"]):
        cc.fail(403, "permission_denied", "Only a reviewer of this learning can test it.", as_json)
    out = _run(eval_check.run, as_json, hub, lid, actor=email, limit=limit)

    def human(o):
        typer.echo(eval_check.line(o))
        for r in o["cases"]:
            if "error" in r:
                typer.echo(f"  {r['case']}: error, {r['error']}")
                continue
            b, a = ("pass" if r["before"]["passed"] else "fail"), ("pass" if r["after"]["passed"] else "fail")
            conf = "" if not r.get("changed") else ("  confirmed" if r.get("confirmed") else "  not confirmed")
            typer.echo(f"  {r['case']}: {b} -> {a}{conf}")
        for s in o["skipped"]:
            typer.echo(f"  {s['case']}: skipped, {s['reason']}")
    cc.emit(out, as_json, human=human)
