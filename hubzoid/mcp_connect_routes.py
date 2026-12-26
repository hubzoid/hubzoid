"""How a person connects an assistant to this agent over MCP (mounted by ``hubzoid.webapp``).

    GET  /api/hubs/{hub_id}/mcp    this agent's MCP address for the caller, or that MCP is off

Settings > MCP servers in the web app reads it for each agent the person may
use. It is hub-scoped, so in a gateway the edge sends it to that hub's own
bridge: the one process that knows the hub's real ``MCP_SERVER`` and
``MCP_PUBLIC_URL`` (the gateway puts them in each bridge's environment, and
``hubzoid run`` in its bridge's). It reads the same settings ``server.build_app``
used to decide whether to serve ``/mcp``, so an address is shown only when the
endpoint is there. Nothing here changes who may connect: the answer is for
people MCP sign-in would let in (``mcp_oauth.access_decision``), and anyone
else gets 404, as if the route did not exist (503 when access can't be read).

Answer::

    {"enabled": true, "url": "https://host/b/sales/mcp", "name": "sales-hub",
     "remote": true, "connections": "https://host/b/sales/mcp/oauth/connections",
     "manage": false}

``url``, ``remote`` and ``connections`` are present only when ``enabled``;
``connections`` is the page where the person sees and revokes what they
connected. ``name`` is a short server name for the assistant's configuration.
``remote``: the address is HTTPS on a public host, so a cloud assistant (Claude
on the web) can probably reach it. ``manage``: the caller manages this agent,
to word what to do when MCP is off. ``reason`` (only when not ``enabled``):
``sign_in_off`` when MCP is on but sign-in is off and the address is not this
computer's, so nobody could allow a connection through it.
"""
from __future__ import annotations

import ipaddress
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
    """HTTPS on a public host, so an assistant in the cloud (Claude on the web)
    can likely reach it. Not this computer, a ``.localhost`` name or a private,
    link-local or reserved address. A name can still resolve to a private
    network, so this is a hint for the words on the page, never a check."""
    from . import appmode

    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return False
    if parts.scheme != "https" or not host or appmode.is_loopback_name(host):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host  # a dotted name; "intranet" alone is not on the internet
    return ip.is_global


def _may_connect(request: Request, hub_dir: Path):
    """The caller, when MCP sign-in would let them in to this hub; else 404.
    Raises 401 when nobody is signed in."""
    from . import auth, mcp_oauth
    from .assertions import hub_key

    user = auth.require_user(request, hub_dir)
    if not user.may_use_hub(hub_key(hub_dir)):
        raise error(404, "not_found", "Not found.")
    # The check OAuth consent makes (mcp_oauth_web), the owner on this computer included.
    try:
        decision = mcp_oauth.access_decision(hub_dir, user.email)
    except Exception:  # noqa: BLE001 - fail closed
        decision = None
        log.exception("mcp: access check unavailable")
    if decision is None or decision.reason == "store_error":
        raise error(503, "access_unavailable", "Access check unavailable. Try again shortly.")
    if not decision.allowed:
        raise error(404, "not_found", "Not found.")
    return user


def _manages(request: Request, hub_dir: Path) -> bool:
    from . import hub_access

    try:
        return hub_access.viewer(request, hub_dir).hub_admin
    except Exception:  # noqa: BLE001 - only chooses the words when MCP is off
        return False


def describe(request: Request, hub_dir: Path, settings) -> dict:
    from . import appmode

    _may_connect(request, hub_dir)
    url = address(settings)
    body: dict = {"enabled": bool(url), "name": server_name(hub_dir), "manage": _manages(request, hub_dir)}
    if url and not appmode.auth_enabled(hub_dir) and not appmode.is_loopback_name(urlsplit(url).hostname):
        # Sign-in off: only the owner on this computer can allow a connection,
        # and a browser that comes through this address isn't them.
        body["enabled"] = False
        body["reason"] = "sign_in_off"
    if body["enabled"]:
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
