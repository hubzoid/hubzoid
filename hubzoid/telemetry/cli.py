"""``hubzoid telemetry``: see what is sent, turn it off, turn it back on."""
from __future__ import annotations

import json
import time
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape

from . import DOCS_URL, _envelope, hub as hub_lib, state, status as status_of, switch

telemetry_app = typer.Typer(
    help="Anonymous usage data: see what is sent, turn it off or on.",
    no_args_is_help=True,
)
console = Console()

_HUB = typer.Argument(None, help="Hub folder. Default: this folder when it is a hub.")


def _hub(path: Path | None) -> Path | None:
    """The hub folder, or None (also when this folder was deleted or cannot be read)."""
    try:
        candidate = Path(path) if path else Path.cwd()
        return candidate if (candidate / "AGENTS.md").is_file() else None
    except (OSError, ValueError):
        return None


def _install_id(hub: Path | None) -> tuple[str | None, str | None]:
    """(install id, None), or (None, why it could not be read)."""
    try:
        return state.for_install(hub if _store(hub) else None).install_id(create=False)[0], None
    except Exception as exc:  # noqa: BLE001 - status always answers
        return None, f"could not be read ({type(exc).__name__})"


def _store(hub: Path | None) -> bool:
    return hub is not None and state.hosted()


@telemetry_app.command("status")
def status_cmd(path: Path = _HUB) -> None:
    """Whether usage data is on, and what decided it. Always answers: a
    setting or file that cannot be read is named, never a traceback."""
    hub = _hub(path)
    current = status_of(hub, store=_store(hub))  # never raises
    try:
        url, _key, ours = switch.destination(switch.env(switch.hub_env(hub)))
    except Exception:  # noqa: BLE001
        url, ours = switch.DEFAULT_URL, True
    install, problem = _install_id(hub)
    word = {"on": "[green]on[/green]", "off": "[yellow]off[/yellow]", "log": "[cyan]log[/cyan]"}.get(
        current.mode, escape(current.mode))
    console.print(f"Usage telemetry: {word} ({escape(current.reason)})")
    console.print(f"Sends to: {escape(url)}{'' if ours else '  (your own destination)'}")
    console.print(f"Install id: {install or problem or 'none yet'}")
    if current.mode == "on":
        console.print("Turn off: hubzoid telemetry off  (or HUBZOID_TELEMETRY=0, or DO_NOT_TRACK=1)")
    console.print(f"What is sent: hubzoid telemetry show · {DOCS_URL}")


@telemetry_app.command("show")
def show_cmd(path: Path = _HUB) -> None:
    """The install id, the destination and the exact events this setup sends.
    Sends nothing."""
    hub = _hub(path)
    current = status_of(hub, store=_store(hub))
    values = switch.env(switch.hub_env(hub))
    url, _key, _ours = switch.destination(values)
    where = state.for_install(hub if _store(hub) else None)
    install = where.install_id(create=False)[0]
    console.print(f"Usage telemetry: {current.mode} ({current.reason})")
    console.print(f"Destination: {url}/batch/")
    if isinstance(where, state.FileState):
        console.print(f"Install id: {install or 'none yet (made on the first send)'}  "
                      f"(stored in {where.path}; delete that file for a new one)")
    else:
        console.print(f"Install id: {install or 'none yet'}  (stored in this hub's operational store)")
    console.print("\nExample events, exactly as they would be sent (nothing is sent now):\n")
    shown = install or "(install id)"
    now = time.time()
    examples = [("cli_command", {"command": "doctor", "duration": "1_5s", "outcome": "ok"})]
    if hub is not None:
        examples.append(("hub_started", hub_lib.facts(hub)))
        examples.append(("run_finished", {"kind": "chat", "trigger": "chat", "surface": "web",
                                          "_model": "claude-local", "outcome": "ok", "duration": "5_30s"}))
        examples.append(("page_opened", {"page": "chat"}))
        examples.append(("message_sent", {"surface": "web", "_model": "claude-local", "attachments": False}))
    for event, props in examples:
        body = _envelope(event, props, shown, hub, now, values, False)
        body.pop("uuid", None)
        console.print_json(json.dumps(body))
    console.print(f"\nEvery event and field: {DOCS_URL}")


@telemetry_app.command("off")
def off_cmd(path: Path = _HUB) -> None:
    """Turn usage data off on this computer (and on this hosted hub)."""
    hub = _hub(path)
    saved = state.FileState().set_disabled(True)
    if _store(hub):
        saved = state.StoreState(hub).set_disabled(True) or saved
    if not saved:
        console.print("[yellow]Could not save the setting here.[/yellow] Set HUBZOID_TELEMETRY=0 in the "
                      "hub's .env or the environment instead.")
        raise typer.Exit(1)
    console.print("Usage telemetry is [yellow]off[/yellow]. Nothing is sent from now on. "
                  "Turn it back on: hubzoid telemetry on")


@telemetry_app.command("on")
def on_cmd(path: Path = _HUB) -> None:
    """Undo a saved `hubzoid telemetry off`."""
    hub = _hub(path)
    state.FileState().set_disabled(False)
    if _store(hub):
        state.StoreState(hub).set_disabled(False)
    current = status_of(hub, store=_store(hub))
    if current.on:
        console.print("Usage telemetry is [green]on[/green]. Thank you, it helps us see what works.")
    else:
        console.print(f"Saved setting cleared, but telemetry is still {current.mode}: {current.reason}.")
