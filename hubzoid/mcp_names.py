"""The name an assistant gives an agent's MCP server: the one ``hubzoid run``
prints in its ``claude mcp add`` line and Settings > MCP servers shows. Kept
apart from the routes so ``hubzoid run`` loads nothing of the web stack."""
from __future__ import annotations

import re
from pathlib import Path


def slug(text) -> str:
    """Letters and digits, everything else one ``-``: a server name that pastes
    into any assistant's command line."""
    out = re.sub(r"[^a-z0-9]+", "-", str(text).strip().lower()).strip("-")
    return out[:64].strip("-")


def server_name(hub_dir: Path) -> str:
    """The name to give this agent in an assistant, the same one ``hubzoid run``
    prints in its ``claude mcp add`` line: the main agent's ``name:`` from
    AGENTS.md, else (when that is missing or ``agent``) the hub folder's name."""
    from . import frontmatter as fm

    try:
        data, _ = fm.read(Path(hub_dir) / "AGENTS.md")
        name = slug(data.get("name") or "")
    except Exception:  # noqa: BLE001 - a broken AGENTS.md still gets a name
        name = ""
    if not name or name == "agent":
        name = slug(Path(hub_dir).name)
    return name or "hubzoid"
