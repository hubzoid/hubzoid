"""How a person connects an assistant to this agent over MCP (mounted by ``hubzoid.webapp``).

    GET  /api/hubs/{hub_id}/mcp    this agent's MCP address for the caller, or that MCP is off

Settings > Assistants in the web app reads it for each agent the person may
use. It is hub-scoped, so in a gateway the edge sends it to that hub's own
bridge: the one process that knows the hub's real ``MCP_SERVER`` and
``MCP_PUBLIC_URL`` (the gateway puts them in each bridge's environment, and
``hubzoid run`` in its bridge's). It reads the same settings ``server.build_app``
used to decide whether to serve ``/mcp``, so an address is shown only when the
endpoint is there. Nothing here changes who may connect: the answer is for
people MCP sign-in would let in (``mcp_oauth.allowed``), and anyone else gets
404, as if the route did not exist.

Answer::

    {"enabled": true, "url": "https://host/b/sales/mcp", "name": "sales-hub",
     "remote": true, "connections": "https://host/b/sales/mcp/oauth/connections",
     "manage": false}

``url``, ``remote`` and ``connections`` are present only when ``enabled``;
``connections`` is the page where the person sees and revokes what they
connected. ``name`` is a short server name for the assistant's configuration.
``remote``: the address is HTTPS on a host other than this computer, so a cloud
assistant (Claude on the web) can probably reach it.
``manage``: the caller manages this agent, to word what to do when MCP is off.
"""
from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from . import hub_routes
from .chat.common import error
from .mcp_names import server_name

log = logging.getLogger("hubzoid.mcp")

_NO_STORE = {"Cache-Control": "no-store"}
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def address(settings) -> str:
    """The address ``/mcp`` is served at, as its OAuth tokens name it, or "" when
    this bridge serves no MCP (off, or an address the server would refuse)."""
    from . import mcp_oauth

    if not getattr(settings, "mcp_server", False):
        return ""
    try:
        return mcp_oauth.validate_public_url(getattr(settings, "mcp_public_url", "") or "")
    except ValueError:
        return ""


def is_remote(url: str) -> bool:
    """HTTPS on a host other than this computer: an assistant in the cloud can
    reach it (one on this computer can reach a loopback address too)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and parts.hostname not in _LOOPBACK


def _may_connect(request: Request, hub_dir: Path):
    """The caller, when MCP sign-in would let them in to this hub; else 404.
    Raises 401 when nobody is signed in."""
    from . import appmode, auth, mcp_oauth
    from .assertions import hub_key

    user = auth.require_user(request, hub_dir)
    if not user.may_use_hub(hub_key(hub_dir)):
        raise error(404, "not_found", "Not found.")
    if not appmode.auth_enabled(hub_dir) and user.email == auth.LOCAL_OWNER_EMAIL:
        return user  # sign-in off: the owner on this computer (hub_access.viewer)
    try:
        allowed = mcp_oauth.allowed(hub_dir, user.email)
    except Exception:  # noqa: BLE001 - fail closed
        log.exception("mcp: access check unavailable")
        raise error(503, "access_unavailable", "Access check unavailable. Try again shortly.") from None
    if not allowed:
        raise error(404, "not_found", "Not found.")
    return user


def _manages(request: Request, hub_dir: Path) -> bool:
    from . import hub_access

    try:
        return hub_access.viewer(request, hub_dir).hub_admin
    except Exception:  # noqa: BLE001 - only chooses the words when MCP is off
        return False


def describe(request: Request, hub_dir: Path, settings) -> dict:
    _may_connect(request, hub_dir)
    url = address(settings)
    enabled = bool(url)
    body: dict = {"enabled": enabled, "name": server_name(hub_dir), "manage": _manages(request, hub_dir)}
    if enabled:
        body["url"] = url
        body["remote"] = is_remote(url)
        body["connections"] = url + "/oauth/connections"  # mcp_oauth_web: see and revoke
    return body


def mount(app, hub_dir, **ctx) -> None:
    hub_dir = Path(hub_dir)
    router = hub_routes.router(hub_dir, tags=["mcp"])

    @router.get("/mcp", include_in_schema=False)
    async def mcp_address(request: Request):
        settings = ctx.get("settings")
        if settings is None:
            from . import settings as settingslib

            settings = settingslib.load(hub_dir)
        return JSONResponse(await run_in_threadpool(describe, request, hub_dir, settings), headers=_NO_STORE)

    app.include_router(router)
