"""HubZoid - markdown-driven AI agent platform.

Drop AGENTS.md + skills/ + knowledge/ into a folder, get a working chat agent
with a polished web UI. See README.md.
"""
from __future__ import annotations

import os as _os

# Model prices come from the table pinned with the installed LiteLLM, not one
# fetched at start-up, so the same version always prices (and limits) the same.
_os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

def _source_version(project=None) -> str | None:
    """The version in a source checkout's pyproject.toml, when this package
    runs from one. An editable install keeps the metadata of the version it was
    installed at, so after a `git pull` the metadata is stale (Settings showed
    "Hubzoid v2.1.2" on 2.1.4 code)."""
    from pathlib import Path

    project = Path(project) if project else Path(__file__).resolve().parent.parent / "pyproject.toml"
    if not project.is_file():
        return None
    try:
        import tomllib

        meta = tomllib.loads(project.read_text(encoding="utf-8")).get("project") or {}
    except Exception:  # noqa: BLE001 - an unreadable file: fall back to the metadata
        return None
    version = meta.get("version")
    return version if meta.get("name") == "hubzoid" and isinstance(version, str) else None


try:  # one source of truth: pyproject.toml, from the checkout or the installed package metadata
    from importlib.metadata import version as _version

    __version__ = _source_version() or _version("hubzoid")
except Exception:  # noqa: BLE001 — running from a source tree that is not installed
    __version__ = "0+unknown"


def __getattr__(name):
    # Lazy public re-exports, so `import hubzoid` stays light: the CLI, the edge
    # and the web app start without loading the agent SDKs (OpenAI Agents,
    # LiteLLM) or DBOS until something uses them.
    # `from hubzoid import build_agent` and `from hubzoid import workflow, step,
    # hub` work as before.
    if name == "tool":
        from ._tool import tool

        return tool
    if name == "build_agent":
        from .factory import build_agent

        return build_agent
    if name in ("workflow", "step", "hub"):
        from . import workflows

        return getattr(workflows, name)
    if name in ("current_user", "data_dir"):
        from .workflows import context

        return getattr(context, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
