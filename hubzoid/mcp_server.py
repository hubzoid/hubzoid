# Hubzoid MCP server. Apache-2.0 licensed like the rest of the repository.
"""Hosted MCP server — expose a hub's tools + knowledge over Streamable HTTP.

The inverse of `loaders/mcp.py` (which *consumes* MCP servers): this module
serves the hub's own FunctionTool registry to external MCP clients (Claude
Code, Cursor, claude.ai via OAuth) so users can bring their own model
and use the hub purely for context and tools.

    claude mcp add --transport http myhub https://hub.example.com/mcp

Design points:

  * Opt-in per hub: ``MCP_SERVER=true`` in ``<hub>/.env`` (see settings.py).
    The bridge mounts the endpoint at ``/mcp``; the edge exposes it publicly
    (``/mcp`` single-hub, ``/b/<hub>/mcp`` in gateway mode).
  * Auth: OAuth authorization code flow with PKCE. Open WebUI authenticates
    the user; Hubzoid collects consent and issues scoped OAuth credentials.
    Static API keys and bridge secrets are rejected. Every request rechecks
    the current account and hub permissions; tools run under identity_scope
    with surface ``mcp`` and the same access rules as chat.
  * Tool set: the same registry the chat agent gets (built-ins + hub-local +
    guarded restricted/, the file tools, ``remember`` and the hub change
    tools, core skills), minus ``record_feedback`` (it rates a hub answer in a
    chat). The file tools work in the caller's own file space and
    ``upload_file`` hands them a file (``mcp_parity``). Sub-agents on their
    own model are offered only with the ``mcp_delegates`` grant, because the
    hub pays for their model calls. Plus, per request, the caller's own
    connected apps (``mcp_connected_apps``).
  * Instructions: the initialize response carries the hub's AGENTS.md body
    (or the ``mcp_instructions:`` frontmatter override) so the connecting
    agent learns what the hub is and how to use its tools — the MCP-native
    home for the system prompt it would otherwise never see.
  * Streamable HTTP with a session per connected assistant (MCP SDK session
    manager: idle timeout, session cap, a session bound to the token that
    opened it), so a tool can ask the person a question through elicitation.
    ``MCP_STATELESS=true`` serves every request on its own instead (several
    replicas without sticky sessions), without elicitation.

"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from . import access
from . import memory as memlib
from . import settings as settingslib

log = logging.getLogger("hubzoid.mcp")

#: The identity surface MCP callers run under. Listed in
#: `access.policy.DEFAULT_RESTRICTED_SURFACES` because the caller carries a
#: per-person verified login (their own OAuth grant) — unlike Slack, where
#: one bot token speaks for everyone.
MCP_SURFACE = "mcp"

# Tools bound to a chat that MCP does not have. The file tools are not here:
# over MCP they work in the caller's own file space (``mcp_parity.space_id``).
CHAT_SCOPED_TOOLS = frozenset({
    "record_feedback",   # rates the hub's answer in a chat; over MCP the answer is the assistant's
    "note_correction",   # checks its quote against the chat's latest message, which MCP has not got
    "offer_to_keep",     # a one-tap card in the chat; over MCP nobody sees it (save_memory, save_learning do)
})


# ---------------------------------------------------------------------------
# Registry: the hub's tools, built without any model backend.
# ---------------------------------------------------------------------------
def build_registry(
    hub_dir: Path, *, settings: "settingslib.Settings | None" = None
) -> tuple[dict, dict[str, str]]:
    """Return (registry, permissions) for the MCP surface.

    registry     {tool_name: FunctionTool} — built-ins + hub-local, gated by
                 access.apply (restricted tools arrive pre-guarded), minus
                 CHAT_SCOPED_TOOLS.
    permissions  {tool_name: permission} for restricted tools, used to hide
                 tools from `tools/list` for callers who may not use them.
                 (Hiding is UX; the guard's fail-closed invoke wall is the
                 actual enforcement.)

    Mirrors the front half of `factory.build_agent` but never touches a
    model: sub-agents are all promoted to skills, and the ones that run on
    their own model are also offered as ``handover_<name>`` behind the
    ``mcp_delegates`` grant (``mcp_parity.delegate_tools``).
    """
    from . import factory
    from .loaders import knowledge as knowledge_loader
    from .loaders import tools_local as tools_local_loader
    from .tools import make_all as make_builtin_tools

    hub_dir = Path(hub_dir).resolve()
    if settings is None:
        settings = settingslib.load(hub_dir)

    session_id = memlib.make_session_id()
    ctx = factory.HubContext(
        hub_dir=hub_dir,
        output_dir=memlib.session_output_dir(hub_dir, session_id),
        session_id=session_id,
        settings=settings,
        skills=factory._with_core_skills(factory._load_skills_and_promoted_agents(hub_dir)),
        knowledge=knowledge_loader.load_all(hub_dir),
        delegates=[],
    )

    # Per-user connections gate, same as the chat factories. Without this a
    # restricted tool calling connections.require() over MCP hits an unarmed
    # gate; inert unless the hub set CONNECTIONS.
    from . import connections as connlib
    connlib.attach(ctx)

    builtin = make_builtin_tools(ctx)
    local = tools_local_loader.load_all(hub_dir)
    # As in the chat runtimes: the card wrapper inside the approval gate, so a
    # call waiting for a person never reaches a card.
    from . import hitl
    from .apps import cards
    from . import mcp_parity

    registry = cards.wrap(hub_dir, access.apply(hub_dir, {**builtin, **local}))
    # As in chat: remember, the hub change tools and personal memory, with the
    # same gate (Save shared knowledge or managing the hub, in-app editing on).
    factory._add_curator_tool(ctx, registry, access)
    registry.setdefault("upload_file", mcp_parity.upload_tool(hub_dir, settings.max_upload_bytes))
    registry.setdefault("my_requests", mcp_parity.my_requests_tool(hub_dir))
    for name, ft in mcp_parity.delegate_tools(hub_dir, settings).items():
        registry.setdefault(name, ft)
    registry = hitl.equip(hub_dir, registry)
    if "ask_question" in registry:
        from .access.guard import run_checked as _run_checked

        # The adapter replaces the call itself, so the account check and audit go back on top.
        registry["ask_question"] = _run_checked(mcp_parity.ask_question_tool(registry["ask_question"]), hub_dir)
    for name in CHAT_SCOPED_TOOLS:
        # Only the built-in: a hub's own tool of that name is still served.
        if name in registry and getattr(registry[name], "_hz_source", None) is None:
            registry.pop(name)
    # Read-only admin tools, for agent administrators only (MCP surface only).
    from .admin import mcp_tools as admin_tools

    from .access.guard import run_checked

    for ft in admin_tools.make(hub_dir):
        registry.setdefault(ft.name, run_checked(ft, hub_dir))  # the account check and audit, as every tool

    permissions = {
        ft.name: permission
        for ft, permission in access.load_restricted(hub_dir)
        if ft.name in registry
    }
    return registry, permissions


# ---------------------------------------------------------------------------
# Identity: OWUI api key -> email -> OWUI groups, per request.
# ---------------------------------------------------------------------------
def _mcp_identity(hub_dir: Path) -> "access.Identity":
    """The verified identity for the current MCP request.

    Reads the access token FastMCP's auth layer attached to this request (the
    person who signed in over OAuth). Their grants are read fresh on every
    call, so a change in the Console applies to their next call. Anonymous
    when no token is bound (should not happen once auth is configured, but
    fail-closed is the rule).
    """
    from fastmcp.server.dependencies import get_access_token

    try:
        token = get_access_token()
    except Exception:  # noqa: BLE001 — outside a request context
        token = None
    email = (token.claims or {}).get("email") if token is not None else None
    if not email:
        if token is not None:
            # Auth passed but the token carries no email — the caller runs as
            # anonymous (fail-closed for restricted tools, but the audit log
            # would misattribute their unrestricted calls). Should not happen
            # with our own verifier; make it visible if it ever does.
            log.warning("mcp: authenticated request resolved to anonymous identity")
        return access.ANONYMOUS
    groups = access.effective_groups(hub_dir, email=email, surface=MCP_SURFACE)
    return access.Identity.make(user=email, groups=groups, surface=MCP_SURFACE,
                                account_id=getattr(token, "subject", None) or None)


def _mcp_grant() -> str:
    """The MCP connection (OAuth grant) behind this request, or ""."""
    from fastmcp.server.dependencies import get_access_token

    try:
        token = get_access_token()
    except Exception:  # noqa: BLE001
        return ""
    return str((token.claims or {}).get("grant_id") or "") if token is not None else ""


def _mcp_grant_id() -> str:
    return _mcp_grant()[:16]


def _admitted(hub_dir: Path, run_id: str) -> tuple["access.Identity", str | None]:
    """The identity one MCP call runs as, and the words refusing it, if any.

    A signed-in caller's call is admitted as a run of their account under
    their MCP grant (``run_identity``: an ended grant or a stopped account is
    refused here, and ``check_run`` sees the credential on every tool). A
    draining bridge refuses every call. Hub tools and connected-app tools
    (``mcp_connected_apps``) are admitted the same way."""
    from . import drain as drain_lib

    ident = _mcp_identity(hub_dir)
    if ident.user:
        from .access import run_identity

        try:
            record = run_identity.admit_or_refuse(
                hub_dir, run_kind="mcp", run_id=run_id,
                acts_as_id=ident.account_id, acts_as_email=ident.user, started_from="mcp",
                person_present=False, credential_kind="mcp_grant",
                credential_id=_mcp_grant_id())
        except run_identity.NotAdmitted as exc:
            return ident, f"[{exc}]"
        ident = run_identity.identity(record, MCP_SURFACE, ident.groups)
        grant = _mcp_grant()
        if grant:
            import dataclasses

            from .mcp_oauth_store import digest

            # The connection is checked on every tool call of this call too
            # (``evaluator.credential_live``), so revoking it stops a call that is
            # still running, such as a sub-agent's. Only its hash is kept.
            ident = dataclasses.replace(ident, credential=("mcp_grant", digest(grant)))
    if drain_lib.active():
        return ident, f"[{drain_lib.MESSAGE}]"
    return ident, None





# ---------------------------------------------------------------------------
# Tool adapter: openai-agents FunctionTool -> fastmcp Tool
# ---------------------------------------------------------------------------
# The access guard replies with this prefix instead of raising, so the model
# that reached a denied door gets a readable explanation (see guard.py). MCP
# clients branch on `isError`, so we translate the prefix to the error flag.
_DENIAL_PREFIX = "[access denied:"


_registry_tool_cls: Any = None


def _registry_tool_class():
    """The FastMCP Tool subclass wrapping a hub FunctionTool. Built lazily
    (importing this module must not require fastmcp unless MCP is enabled)
    and cached — one pydantic model build, reused for every tool."""
    global _registry_tool_cls
    if _registry_tool_cls is not None:
        return _registry_tool_cls

    import uuid

    from agents import RunConfig
    from agents.tool_context import ToolContext
    from fastmcp.tools import Tool
    from fastmcp.tools.tool import ToolResult
    from pydantic import PrivateAttr

    class _RegistryToolImpl(Tool):
        """Runs a FunctionTool under the MCP caller's identity.

        The run path mirrors `factory_claude._to_claude_tool`: a minimal
        valid ToolContext (hubzoid tools do not consult it, but the
        openai-agents dispatcher chain dereferences it), args passed as a
        JSON string. Identity is bound around the invoke so the access guard
        and the audit log see who is calling on which surface.
        """

        _ft: Any = PrivateAttr(default=None)
        _hub_dir: Any = PrivateAttr(default=None)

        async def run(self, arguments: dict[str, Any]) -> ToolResult:
            fn = self._ft
            args_json = json.dumps(arguments or {})
            tool_ctx = ToolContext(
                context=None,
                tool_name=fn.name,
                tool_call_id=f"hubzoid-mcp-{uuid.uuid4().hex[:12]}",
                tool_arguments=args_json,
                run_config=RunConfig(),
            )
            ident, refused = _admitted(self._hub_dir, tool_ctx.tool_call_id)
            if refused is not None:
                return ToolResult(content=refused, is_error=True)
            from . import _request_ctx

            import time as _time

            from . import mcp_parity

            started = _time.time()

            async def invoke():
                out = await fn.on_invoke_tool(tool_ctx, args_json)
                return out if isinstance(out, str) else json.dumps(out, default=str)

            # The caller's own file space stands in for a chat (mcp_parity.space_id).
            with access.identity_scope(ident), _request_ctx.card_scope(), \
                    _request_ctx.chat_scope(mcp_parity.space_id(ident)), \
                    _request_ctx.artifact_capture() as made:
                try:
                    text = await mcp_parity.settle_waiting(self._hub_dir, ident, await invoke(), invoke,
                                                           since=started)
                except Exception as exc:  # noqa: BLE001 — surface, don't crash the server
                    log.exception("mcp tool %s failed", fn.name)
                    return ToolResult(
                        content=f"[tool {fn.name} error: {type(exc).__name__}: {exc}]",
                        is_error=True,
                    )
                card = _request_ctx.take_card(text, tool=fn.name)
            if not text.startswith(_DENIAL_PREFIX):
                from . import telemetry

                telemetry.answered(self._hub_dir, store=True)  # the install's first answer, once
            if card is not None:
                # A card: the text for the model, the checked result for the
                # host's card, and the instance its frame refreshes by.
                from .apps import cards

                result_ = cards.call_tool_result(card)
                return ToolResult(content=text, structured_content=result_["structuredContent"],
                                  meta=result_["_meta"])
            if made:
                from mcp.types import TextContent

                return ToolResult(content=[TextContent(type="text", text=text),
                                           *mcp_parity.resource_links(made)],
                                  is_error=text.startswith(_DENIAL_PREFIX))
            return ToolResult(
                content=text, is_error=text.startswith(_DENIAL_PREFIX)
            )

    _registry_tool_cls = _RegistryToolImpl
    return _registry_tool_cls


_dispatch_registry: dict[str, tuple[float, dict]] = {}


async def call_registry_tool(hub_dir: Path, name: str, arguments: dict, identity,
                             classes: tuple[str, ...] | None) -> dict:
    """Run one hub tool outside a chat (a card frame, ``hubzoid apps invoke``),
    as ``identity``, through the same guards as any call. With ``classes``,
    only tools of those classes run (a card frame only reads). Returns
    ``{"text", "card"}`` (the card the result showed, if any) or
    ``{"refused", "message"}``."""
    import time
    import uuid

    from agents import RunConfig
    from agents.tool_context import ToolContext

    from . import tool_classes

    key = str(Path(hub_dir).resolve())
    hit = _dispatch_registry.get(key)
    if hit is None or time.monotonic() - hit[0] > 30:
        registry, _ = build_registry(Path(hub_dir))
        hit = (time.monotonic(), registry)
        _dispatch_registry[key] = hit
    ft = hit[1].get(name)
    if ft is None:
        return {"refused": "unknown_tool", "message": "That tool is not available here."}
    if classes is not None and tool_classes.classify(ft) not in classes:
        return {"refused": "write_class", "message": "A card can only read. Do this in Hub, where it is "
                "checked and recorded."}
    args_json = json.dumps(arguments or {})
    tool_ctx = ToolContext(context=None, tool_name=name, tool_call_id=f"hubzoid-card-{uuid.uuid4().hex[:12]}",
                           tool_arguments=args_json, run_config=RunConfig())
    from . import _request_ctx

    from .apps import cards
    from contextlib import nullcontext

    # A card frame's call returns the tool's own result, for the card it shows.
    raw = cards.raw_results() if classes is not None else nullcontext()
    with access.identity_scope(identity), _request_ctx.card_scope(), raw:
        result = await ft.on_invoke_tool(tool_ctx, args_json)
        text = result if isinstance(result, str) else json.dumps(result, default=str)
        return {"text": text, "card": _request_ctx.take_card(text, tool=name)}


#: Built-in tools whose only effect is to add something: a proposal or
#: suggestion a person reviews. Only these are served as not destructive. A
#: tool that can overwrite, replace, withdraw or stop something
#: (write_artifact, change_learning, save_memory and update_memory, which can
#: replace an entry, schedule_workflow, whose confirm also takes a stop code,
#: delete_memory, the sandbox) keeps the MCP default.
ADD_ONLY_TOOLS = frozenset({
    "save_learning", "remember",
    "propose_hub_change", "propose_access_change", "propose_new_account",
})


def tool_annotations(ft) -> dict:
    """MCP tool hints. A ``read`` (``tool_classes``) is read-only; a hub's own
    tool is a read only when it declared that class. A built-in in
    ``ADD_ONLY_TOOLS`` is not destructive. Everything else keeps the MCP
    defaults (may write, may be destructive). Hints help the assistant ask the
    person at the right time; they grant nothing."""
    from . import tool_classes

    if tool_classes.classify(ft) == "read":
        return {"readOnlyHint": True}
    if (ft.name in ADD_ONLY_TOOLS and getattr(ft, "_hz_source", None) is None
            and tool_classes.classify(ft) == tool_classes.BUILTIN.get(ft.name)):
        # The built-in itself: a hub's tool or workflow with its name has a
        # source or its own class (a workflow is an external write).
        return {"readOnlyHint": False, "destructiveHint": False}
    return {"readOnlyHint": False}


def _make_tool(ft, hub_dir: Path):
    """Wrap a FunctionTool as a FastMCP Tool, preserving its exact schema."""
    from mcp.types import ToolAnnotations

    cls = _registry_tool_class()
    t = cls(
        name=ft.name,
        description=ft.description or f"Tool: {ft.name}",
        parameters=ft.params_json_schema or {"type": "object", "properties": {}},
        annotations=ToolAnnotations(**tool_annotations(ft)),
    )
    t._ft = ft
    t._hub_dir = Path(hub_dir)
    return t


def _build_list_filter(hub_dir: Path, permissions: dict[str, str],
                       registry: dict | None = None):
    """Middleware hiding gated tools from callers who may not use them.

    Two kinds: restricted tools (`permissions`, by name) and built-in tools
    whose `is_enabled` carries a `hubzoid_permission` marker (the capability
    tools and the management tools), asked through `guard.visible` under the
    caller's identity, exactly as the Claude and Codex runtimes ask per turn.

    Purely cosmetic scoping (no leaked names/schemas, no wasted client turns)
    — the enforcement wall is the guard wrapped around each tool's invoke,
    which fails closed and audits regardless of listing.
    """
    from fastmcp.server.middleware import Middleware

    from .access.guard import _allowed_surfaces, decide, visible_map

    gated = {
        name: ft for name, ft in (registry or {}).items()
        if name not in permissions
        and getattr(getattr(ft, "is_enabled", None), "hubzoid_permission", None) is not None
    }
    # Tools gated by a platform capability (the read-only admin tools).
    by_capability = {name for name, ft in (registry or {}).items()
                     if getattr(ft, "hubzoid_capability", None)}

    def _shown(tools, ident):
        if by_capability:
            from .admin import mcp_tools as admin_tools

            if not admin_tools.allowed(hub_dir, ident.user):
                tools = [t for t in tools if t.name not in by_capability]
        surfaces = _allowed_surfaces()
        # Use the SAME fail-closed decision as invocation, so a user sees a
        # tool exactly when invoking it would be allowed.
        shown = []
        with access.identity_scope(ident):
            try:
                vis = visible_map({t.name: gated[t.name] for t in tools if t.name in gated})
            except Exception:  # noqa: BLE001 — hide on doubt; invoke still decides
                log.exception("mcp: visibility check failed")
                vis = {}
            for t in tools:
                if t.name in by_capability:
                    ok = True  # already filtered above; the tool checks again on invoke
                elif t.name in gated:
                    ok = vis.get(t.name, False)
                else:
                    ok = decide(hub_dir, ident, permissions.get(t.name, ""), surfaces)[0]
                if ok:
                    shown.append(t)
        return shown

    class _AccessListFilter(Middleware):
        async def on_list_tools(self, context, call_next):
            from . import mcp_connected_apps

            tools = list(await call_next(context))
            # Every name the hub serves, hidden from this caller or not.
            served = {t.name for t in tools} | set(registry or {})
            ident = _mcp_identity(hub_dir)
            if permissions or gated or by_capability:
                tools = _shown(tools, ident)
            # Then the caller's own connected apps, asked for on every list. A
            # failure there never costs the caller the hub's own tools.
            try:
                return tools + await mcp_connected_apps.list_tools(hub_dir, ident, served)
            except Exception:  # noqa: BLE001
                log.exception("mcp: connected apps not listed")
                return tools

        async def on_call_tool(self, context, call_next):
            from . import mcp_connected_apps

            name = getattr(context.message, "name", None)
            # A name the hub serves always goes to the hub's tool and its guards.
            if (not mcp_connected_apps.may_be_alias(name) or name in (registry or {})
                    or await _served(context, name)):
                return await call_next(context)
            import uuid

            import asyncio

            # Blocking store work: in a thread (the request's context goes with it).
            ident, refused = await asyncio.to_thread(_admitted, hub_dir, f"hubzoid-mcp-{uuid.uuid4().hex[:12]}")
            if refused is not None:
                from fastmcp.tools.tool import ToolResult

                return ToolResult(content=refused, is_error=True)
            import time as _time

            from . import mcp_parity

            started = _time.time()
            with access.identity_scope(ident):
                result = await mcp_connected_apps.call(hub_dir, ident, name, context.message.arguments)
                text = _first_text(result)
                if result is not None and not result.is_error and mcp_parity._waiting(text):
                    async def again():
                        # The app's whole answer (content, structured content, error flag).
                        out = await mcp_connected_apps.call(hub_dir, ident, name, context.message.arguments)
                        return out if out is not None else text

                    # Retry under the name the assistant sees (my_<app>__<tool>), not the app's own.
                    settled = await mcp_parity.settle_waiting(hub_dir, ident, text, again, since=started,
                                                              tool_name=name)
                    if not isinstance(settled, str):
                        return settled
                    if settled != text:
                        from fastmcp.tools.tool import ToolResult

                        return ToolResult(content=settled)
            # Not one of the caller's connected-app tools: answered as any unknown name.
            return result if result is not None else await call_next(context)

    return _AccessListFilter()


def _first_text(result) -> str:
    """The first text block of a ToolResult, or ""."""
    for block in getattr(result, "content", None) or ():
        if getattr(block, "type", None) == "text":
            return block.text
    return ""


async def _served(context, name: str) -> bool:
    """Whether the FastMCP server itself has a tool called ``name`` (a card's
    status tool, as well as the registry)."""
    server = getattr(getattr(context, "fastmcp_context", None), "fastmcp", None)
    if server is None:
        return False
    try:
        return await server.get_tool(name) is not None
    except Exception:  # noqa: BLE001 — not found, however FastMCP says it
        return False


# ---------------------------------------------------------------------------
# Cards (MCP Apps): tool metadata, ui:// resources, the status tool
# ---------------------------------------------------------------------------
def _visible(hub_dir: Path, ident, name: str, registry: dict, permissions: dict[str, str]) -> bool:
    """Whether ``ident`` may use the tool ``name``: the same decision as
    tools/list and invoke (restricted permission, or the tool's own gate)."""
    from .access.guard import _allowed_surfaces, decide, visible_map

    ft = registry.get(name)
    if ft is None or ident.is_anonymous:
        return False
    if getattr(getattr(ft, "is_enabled", None), "hubzoid_permission", None) is not None \
            and name not in permissions:
        with access.identity_scope(ident):
            return bool(visible_map({name: ft}).get(name, False))
    return decide(hub_dir, ident, permissions.get(name, ""), _allowed_surfaces())[0]


def _add_cards(mcp, hub_dir: Path, registry: dict, permissions: dict[str, str]) -> None:
    """Publish the active cards: ``_meta.ui`` and an output schema on each bound
    tool (read per listing, so an applied change shows without a restart), a
    ``ui://`` resource template read only by callers who may use the tool, and
    the app-visible ``hub_app_status`` refresh."""
    from fastmcp.resources import ResourceContent, ResourceResult
    from fastmcp.server.middleware import Middleware
    from fastmcp.tools.base import ToolResult as _ToolResult

    from .apps import cards
    from .apps import config as cfg

    class _CardMeta(Middleware):
        async def on_list_tools(self, context, call_next):
            tools = await call_next(context)
            _row, res = cards.active(hub_dir)
            if res is None or not res.enabled:
                return tools
            hub = cards.hub_key(hub_dir)
            by_tool = {c.tool: c for c in res.cards.values()}
            out = []
            for t in tools:
                card = by_tool.get(t.name)
                if card is not None:
                    meta = {**(t.meta or {}), "ui": {"resourceUri": card.uri(hub), "visibility": card.visibility}}
                    update = {"meta": meta}
                    if card.schema is not None:
                        update["output_schema"] = card.schema
                    t = t.model_copy(update=update)
                out.append(t)
            return out

    mcp.add_middleware(_CardMeta())

    @mcp.resource("ui://{hub}/{card_id}/{sha256}/index.html", mime_type=cfg.MIME,
                  name="hubzoid-card", description="A Hubzoid card (MCP App).")
    def card_resource(hub: str, card_id: str, sha256: str):
        _row, res = cards.active(hub_dir)
        card = res.cards.get(card_id) if res and res.enabled else None
        if hub != cards.hub_key(hub_dir) or card is None:
            raise ValueError("No such card here.")
        if not _visible(hub_dir, _mcp_identity(hub_dir), card.tool, registry, permissions):
            raise ValueError("No such card here.")
        # An earlier version an old conversation shows is still served; its calls are refused.
        html = card.html if card.sha256 == sha256 else cards.retained_html(hub_dir, card_id, sha256)
        if html is None:
            raise ValueError("No such card here.")
        return ResourceResult(contents=[ResourceContent(html, mime_type=cfg.MIME,
                                                        meta={"ui": cards.resource_meta()})])

    @mcp.tool(name=cards.APP_STATUS_TOOL, meta={"ui": {"visibility": ["app"]}},
              description="Refresh a Hubzoid progress or approval card. Called by the card itself.")
    def hub_app_status(instance_id: str):
        ident = _mcp_identity(hub_dir)
        from .work_items.errors import WorkItemError

        try:
            inst = cards.instance(hub_dir, instance_id, ident.user or "")
            cards.limit(hub_dir, ident.user or "", inst)
        except WorkItemError as exc:
            return _ToolResult(content=exc.message, is_error=True)
        out = cards._status_result(hub_dir, inst, ident.user or "")
        return _ToolResult(content=out["content"][0]["text"], structured_content=out.get("structuredContent"),
                           is_error=bool(out.get("isError")))


# ---------------------------------------------------------------------------
# Instructions + assembly
# ---------------------------------------------------------------------------
def _instructions(hub_dir: Path) -> str | None:
    """What the connecting agent is told about the hub at initialize time.

    ``mcp_instructions:`` in AGENTS.md frontmatter wins (for hubs whose
    system prompt contains internal-only guidance, or is just too long to
    spend on every client's context); otherwise the AGENTS.md body — the
    same instructions the hub's own runtime lives by.
    """
    from . import frontmatter as fm

    try:
        data, body = fm.read(Path(hub_dir) / "AGENTS.md")
    except Exception:  # noqa: BLE001 — a hub without AGENTS.md still serves tools
        return None
    custom = data.get("mcp_instructions")
    if isinstance(custom, str) and custom.strip():
        return custom.strip()
    from .learnings import view as learned

    return learned.body(Path(hub_dir), Path(hub_dir) / "AGENTS.md", body).strip() or None


def _live_instructions(mcp, hub_dir: Path) -> None:
    """Read the instructions at each initialize, so an approved learning about the
    main instructions reaches the next MCP session without a restart."""
    srv = mcp._mcp_server
    base = type(srv)

    class _Live(base):  # type: ignore[misc, valid-type]
        @property
        def instructions(self):  # noqa: D401
            return _instructions(self._hz_hub_dir)

        @instructions.setter
        def instructions(self, value):  # the value given at build time is ignored
            pass

    try:
        srv._hz_hub_dir = Path(hub_dir)
        srv.__class__ = _Live
    except TypeError:  # a server class that can't be swapped keeps the build-time text
        log.warning("mcp: instructions are read once, at start")


def _agent_name(hub_dir: Path) -> str:
    from . import frontmatter as fm

    try:
        data, _ = fm.read(Path(hub_dir) / "AGENTS.md")
        return str(data.get("name") or Path(hub_dir).name)
    except Exception:  # noqa: BLE001
        return Path(hub_dir).name


def build_mcp_app(
    hub_dir: Path,
    *,
    path: str = "/mcp",
    settings: "settingslib.Settings | None" = None,
):
    """Build the ASGI app serving this hub over MCP Streamable HTTP.

    Returns a Starlette app with a single route at `path` and a `.lifespan`
    the host app must run (the bridge composes it into its own lifespan —
    without it the session manager is never started and every request 500s).
    """
    hub_dir = Path(hub_dir).resolve()
    if settings is None:
        settings = settingslib.load(hub_dir)
    from .mcp_oauth import HubOAuth

    # A hub whose MCP server also runs on AgentCore (HUBZOID_MCP_AGENTCORE_URL) signs
    # tokens for that address too; this endpoint still accepts only its own.
    extra = (settings.mcp_agentcore_url,) if settings.mcp_agentcore_url else ()
    find = None
    if not extra and (os.environ.get("HUBZOID_MCP_RUNTIME_NAME") or "").strip():
        # Its address by its name (HUBZOID_MCP_RUNTIME_NAME), once the runtime exists.
        from .runner.mcp_app import own_url

        def find():
            return own_url(settings)
    mcp, count = build_server(hub_dir, settings=settings,
                              auth=HubOAuth(hub_dir, settings.mcp_public_url, extra_resources=extra,
                                            find_extra=find))
    stateless = settings.mcp_stateless
    log.info("mcp: serving %d tool(s) at %s (%s)", count, path, "stateless" if stateless else "sessions")
    return mcp.http_app(path=path, stateless_http=stateless)


def build_server(hub_dir: Path, *, settings: "settingslib.Settings | None" = None, auth=None):
    """The FastMCP server for this hub (tools, and cards when configured), and
    its tool count. ``build_mcp_app`` serves it over HTTP with OAuth."""
    from fastmcp import FastMCP

    hub_dir = Path(hub_dir).resolve()
    registry, permissions = build_registry(hub_dir, settings=settings)
    mcp = FastMCP(
        name=_agent_name(hub_dir),
        instructions=_instructions(hub_dir),
        auth=auth,
        middleware=[_build_list_filter(hub_dir, permissions, registry)],
    )
    _live_instructions(mcp, hub_dir)
    for ft in registry.values():
        mcp.add_tool(_make_tool(ft, hub_dir))
    from .apps import cards as cards_lib

    if cards_lib.has_config(hub_dir):
        _add_cards(mcp, hub_dir, registry, permissions)
    _add_file_resource(mcp, hub_dir)
    return mcp, len(registry)


def _add_file_resource(mcp, hub_dir: Path) -> None:
    """``hubzoid-file://artifacts/{name}``: a file the caller made, read back by
    their assistant (each file result links to it). Only the caller's own."""
    from fastmcp.resources import ResourceContent, ResourceResult

    from . import mcp_parity

    @mcp.resource("hubzoid-file://artifacts/{name}", name="hubzoid-file",
                  description="A file this agent made for you over MCP.")
    def own_file(name: str):
        from urllib.parse import unquote

        found = mcp_parity.read_own_file(hub_dir, _mcp_identity(hub_dir), unquote(name))
        if found is None:
            raise ValueError("No such file of yours here.")
        data, mime = found
        if mime.startswith("text/") or mime in ("application/json", "image/svg+xml"):
            try:
                return ResourceResult(contents=[ResourceContent(data.decode("utf-8"), mime_type=mime)])
            except UnicodeDecodeError:
                pass
        return ResourceResult(contents=[ResourceContent(data, mime_type=mime)])
