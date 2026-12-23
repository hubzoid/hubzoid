"""The Hubzoid web app on the bridge: one page for chat and Console.

``mount`` registers, in order:

  1. sign-in routes          hubzoid.auth.routes.mount        (/api/auth, /oauth)
  2. chat routes             hubzoid.chat.routes.mount        (/api/chat, /api/conversations, /api/shares)
  3. connection routes       hubzoid.connectors.routes.mount  (/api/connections, /portal/api/connectors)
  4. channels                hubzoid.channels.routes.mount    (/api/hubs/{hub_id}/channels)
     MCP address               hubzoid.mcp_connect_routes.mount (/api/hubs/{hub_id}/mcp)
  5. agents and branding    hubzoid.webapp_gateway.mount     (/api/agents, /api/branding)
  5. the page shell          GET /, /c/*, /s/*, /auth*, /account*

It must run BEFORE ``portal.mount_portal``: the Console's static files are
mounted at ``/portal`` and would otherwise shadow any later ``/portal/api/...``
route. The built bundle lives in ``hubzoid/portal_dist`` (Vite ``base: /portal/``),
so the page served at ``/`` loads its assets from ``/portal/assets``.
"""
from __future__ import annotations

import importlib
import logging
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, Response

from .read_once import per_file

log = logging.getLogger("hubzoid.webapp")

DIST = Path(__file__).parent / "portal_dist"

# Client-side routes of the chat app. The Console keeps its hash routes under /portal/.
SHELL_PATHS = ("/", "/c/{rest:path}", "/s/{rest:path}", "/auth", "/auth/{rest:path}",
               "/account", "/account/{rest:path}", "/new", "/new/{rest:path}",
               "/sources", "/sources/{rest:path}",
               "/workspace", "/settings", "/requests", "/inbox")

_MOUNTS = (
    "hubzoid.auth.routes",
    "hubzoid.chat.routes",
    "hubzoid.chat.config_routes",
    "hubzoid.ui.branding_routes",
    "hubzoid.admin.routes",
    "hubzoid.parity.routes",
    "hubzoid.connectors.routes",
    "hubzoid.secretstore.routes",
    "hubzoid.hubs.routes",
    "hubzoid.hubs.ops_routes",
    "hubzoid.mcp_connect_routes",
    "hubzoid.channels.routes",
    "hubzoid.intake.routes",
    "hubzoid.access.access_routes",
    "hubzoid.auth.directory.scim",
    "hubzoid.webapp_gateway",
)

_NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}


@per_file
def _page(path: Path) -> str:
    """The built page, read again only when a build replaces it: every page
    load serves it."""
    return Path(path).read_text(encoding="utf-8")


def _shell(hub_dir: Path | None = None) -> Response:
    index = DIST / "index.html"
    if index.is_file():
        if hub_dir is None:
            return FileResponse(str(index), media_type="text/html", headers=_NO_CACHE)
        # The tab shows the brand's name before the app loads and sets its own title.
        from html import escape

        from .ui.branding_store import brand_name

        page = _page(index).replace(
            "<title>Hubzoid</title>", f"<title>{escape(brand_name(hub_dir))}</title>", 1)
        return HTMLResponse(page, headers=_NO_CACHE)
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><title>Hubzoid</title>"
        "<p>The Hubzoid web app is not built in this checkout. "
        "Run <code>npm run build</code> in <code>portal/</code>.</p>",
        status_code=503,
        headers=_NO_CACHE,
    )


def page_kind(path: str) -> str:
    """The kind of page a shell path is, for the anonymous ``page_opened``
    count (docs/telemetry.md). Never the address itself. The Console is
    /settings (/portal/ sends the browser there, so it is counted once)."""
    first = (path or "/").strip("/").split("/", 1)[0]
    return {"": "chat", "c": "chat", "new": "chat", "s": "shared", "auth": "sign_in",
            "account": "account", "settings": "console"}.get(first, "workspace")


def _count_page(hub_dir: Path | None, path: str) -> None:
    try:
        from . import telemetry

        telemetry.page_opened(hub_dir, page_kind(path))
    except Exception:  # noqa: BLE001 - a count never stops a page
        pass


def mount(app: FastAPI, hub_dir: Path, **ctx) -> None:
    """Register the web app on the bridge. ``ctx`` carries runtime, inflight and
    settings from ``server.build_app`` for the modules that need them."""
    hub_dir = Path(hub_dir)
    for name in _MOUNTS:
        try:
            module = importlib.import_module(name)
        except ModuleNotFoundError as exc:
            if exc.name == name:
                continue  # optional part not present in this build
            raise
        module.mount(app, hub_dir, **ctx)

    def shell(request: Request) -> Response:  # sync: reading the brand touches files
        _count_page(hub_dir, request.url.path)
        return _shell(hub_dir)

    for path in SHELL_PATHS:
        app.add_api_route(path, shell, methods=["GET"], include_in_schema=False)
    log.info("webapp: mounted (bundle %s)", "present" if (DIST / "index.html").is_file() else "missing")
