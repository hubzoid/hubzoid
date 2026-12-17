"""The computer Hubzoid runs on, from fixed lists (docs/telemetry.md): OS
version, Linux distribution, how Hubzoid was installed, whether it runs in a
container, which hosting provider, and which tool started the command.

Read once per process. Never a hostname, path, user name or URL.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_cached: dict | None = None

# Environment markers each provider sets on its own machines.
_HOSTING = (
    ("railway", ("RAILWAY_ENVIRONMENT", "RAILWAY_PROJECT_ID")),
    ("render", ("RENDER_SERVICE_ID",)),
    ("fly", ("FLY_APP_NAME",)),
    ("heroku", ("DYNO",)),
    ("cloud_run", ("K_SERVICE",)),
    ("ecs", ("ECS_CONTAINER_METADATA_URI_V4", "ECS_CONTAINER_METADATA_URI")),
    ("lambda", ("AWS_LAMBDA_FUNCTION_NAME",)),
    ("azure_app_service", ("WEBSITE_SITE_NAME",)),
    ("github_codespaces", ("CODESPACES",)),
    ("gitpod", ("GITPOD_WORKSPACE_ID",)),
    ("github_actions", ("GITHUB_ACTIONS",)),
    ("kubernetes", ("KUBERNETES_SERVICE_HOST",)),
)


def details() -> dict:
    """os_version, distro, install_method, container and hosting. Cached."""
    global _cached
    if _cached is None:
        out: dict = {}
        for key, read in (("os_version", _os_version), ("distro", _distro),
                          ("install_method", _install_method), ("container", _container),
                          ("hosting", _hosting)):
            try:
                value = read()
            except Exception:  # noqa: BLE001
                value = None
            if value is not None:
                out[key] = value
        _cached = out
    return dict(_cached)


def caller(env=None) -> str:
    """The tool that started this command. Checked in order: Codex started
    from Claude Code has both markers, and Cursor's terminal also says vscode."""
    env = os.environ if env is None else env
    if env.get("CODEX_THREAD_ID") or env.get("CODEX_SESSION_ID"):
        return "codex"
    if env.get("CLAUDECODE"):
        return "claude_code"
    term = (env.get("TERM_PROGRAM") or "").lower()
    if env.get("CURSOR_TRACE_ID") or term == "cursor":
        return "cursor"
    if term == "vscode":
        return "vscode"
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            return "terminal"
    except Exception:  # noqa: BLE001
        pass
    return "other"


def _os_version() -> str | None:
    import platform

    if sys.platform == "darwin":
        return platform.mac_ver()[0] or None
    if sys.platform.startswith("win"):
        return platform.release() or None
    return _os_release().get("VERSION_ID") or None


def _distro() -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    return (_os_release().get("ID") or "").lower() or None


def _os_release() -> dict:
    for path in ("/etc/os-release", "/usr/lib/os-release"):
        try:
            text = Path(path).read_text(errors="ignore")[:4096]
        except OSError:
            continue
        out = {}
        for line in text.splitlines():
            if "=" in line:
                key, _, value = line.partition("=")
                out[key.strip()] = value.strip().strip('"').strip("'")
        return out
    return {}


def _install_method() -> str | None:
    """From the hubzoid package's own install record: only the INSTALLER name
    and direct_url.json's editable flag are read, never its URL."""
    import json
    from importlib import metadata

    prefix = sys.prefix.replace("\\", "/").lower()
    try:
        dist = metadata.distribution("hubzoid")
    except metadata.PackageNotFoundError:
        return None
    try:
        direct = json.loads(dist.read_text("direct_url.json") or "{}")
        if (direct.get("dir_info") or {}).get("editable"):
            return "editable"
    except Exception:  # noqa: BLE001
        pass
    if str(getattr(dist, "_path", "")).endswith(".egg-info"):
        return "editable"  # a source checkout on the path
    if "/pipx/venvs/" in prefix:
        return "pipx"
    if "/uv/tools/" in prefix:
        return "uv_tool"
    if os.environ.get("CONDA_PREFIX") and Path(sys.prefix).resolve() == Path(os.environ["CONDA_PREFIX"]).resolve():
        return "conda"
    installer = (dist.read_text("INSTALLER") or "").strip().lower()
    if installer in ("pip", "uv", "poetry", "conda"):
        return installer
    return installer and "other" or None


def _container() -> bool:
    return Path("/.dockerenv").exists() or bool(os.environ.get("KUBERNETES_SERVICE_HOST")) \
        or Path("/run/.containerenv").exists()


def _hosting() -> str:
    """A provider's own marker first. Without one: ``ci`` on another CI
    service, ``docker`` in a container, ``other`` for a hosted hub on a
    server of its own (a data folder or sign-in on), else ``local``."""
    for name, markers in _HOSTING:
        if any(os.environ.get(m) for m in markers):
            return name
    from . import state, switch

    if switch.ci(dict(os.environ)):
        return "ci"
    if _container():
        return "docker"
    return "other" if state.hosted() else "local"
