"""Top-level: build_agent(hub_dir) -> Agent.

Walks a hub folder, loads everything, and assembles an OpenAI Agents SDK
Agent with pre-shipped tools, hub-local tools, skills + knowledge tools,
and MCP servers.

Sub-agents under `<hub>/agents/<name>/` are NOT wired as handoffs anymore.
They are promoted to skills at load time (`loaders.agents.split_subagents`
and `to_skill`) and loaded inline by the main agent via `load_skill(<name>)`,
because handoff state didn't survive Hubzoid's stateless HTTP bridge across
turns.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from agents import Agent
from agents.tool import FunctionTool

from . import connections as connlib
from . import memory as memlib
from . import model as modellib
from . import settings as settingslib
from . import system_addendum
from .loaders import agents as agents_loader
from .loaders import knowledge as knowledge_loader
from .loaders import mcp as mcp_loader
from .loaders import skills as skills_loader
from .loaders import tools_local as tools_local_loader
from .tools import make_all as make_builtin_tools

log = logging.getLogger("hubzoid")


@dataclass
class HubContext:
    hub_dir: Path
    output_dir: Path
    session_id: str
    settings: "settingslib.Settings"
    skills: list = field(default_factory=list)
    knowledge: list = field(default_factory=list)
    delegates: list = field(default_factory=list)
    connections: "connlib.Connections | None" = None


def load_mcp_servers(specs: dict[str, dict]) -> list:
    """Build OpenAI Agents SDK MCP servers from neutral loader specs.

    Returns MCPServerStreamableHttp / MCPServerSse / MCPServerStdio objects
    ready to attach to an Agent. Transport is taken from the spec's `transport`
    field. For backward compatibility, a spec with a `url` but no explicit
    transport still defaults to SSE (the historical behaviour); Streamable HTTP
    is opt-in via `transport: streamable-http` (the auto-injected browser sets
    it explicitly).
    """
    from agents.mcp import MCPServerSse, MCPServerStdio, MCPServerStreamableHttp

    out: list = []
    for name, spec in specs.items():
        raw_transport = (spec.get("transport") or "").lower()
        # Normalize aliases: "http"/"streamable_http" -> "streamable-http".
        if raw_transport in ("http", "streamable_http", "streamablehttp"):
            raw_transport = "streamable-http"
        has_url = bool(spec.get("url"))
        if not raw_transport:
            # Preserve the pre-existing default: bare url -> SSE, else stdio.
            raw_transport = "sse" if has_url else "stdio"
        # Seconds one tool call may take: the server's own
        # client_session_timeout_seconds, else HUBZOID_MCP_TIMEOUT (default 30;
        # the SDK's own 5 s is too short for a real query).
        timeout = spec.get("client_session_timeout_seconds")
        kwargs = {"client_session_timeout_seconds": timeout if timeout is not None
                  else mcp_loader.call_timeout()}
        try:
            if raw_transport == "sse":
                server = MCPServerSse(
                    params={"url": spec["url"], "headers": spec.get("headers", {})},
                    name=name,
                    **kwargs,
                )
            elif raw_transport == "streamable-http":
                server = MCPServerStreamableHttp(
                    params={"url": spec["url"], "headers": spec.get("headers", {})},
                    name=name,
                    **kwargs,
                )
            else:
                server = MCPServerStdio(
                    params={
                        "command": spec["command"],
                        "args": spec.get("args", []),
                        "env": spec.get("env", {}),
                    },
                    name=name,
                    **kwargs,
                )
            out.append(server)
        except KeyError as exc:
            log.warning("MCP server %r missing required field %s; skipping", name, exc)
    return out


def build_agent(hub_dir: Path, *, extra_tools: dict[str, FunctionTool] | None = None,
                model_override: str | None = None) -> Agent:
    """Build and return the main Agent for the hub at `hub_dir`.

    All sub-agents from `<hub>/agents/<name>/` are promoted to skills and
    appended to the skill registry. On name collisions with real skills
    from `<hub>/skills/`, the explicit skill wins and a warning is logged.

    The main agent gets the full tool registry (pre-shipped + hub-local +
    MCP). The system prompt is the user's `AGENTS.md` body followed by a
    Hubzoid-generated addendum (knowledge index, skills index, generic
    tool guidance) — see `hubzoid.system_addendum`.

    `extra_tools` are caller-injected internals (scheduled-task runs) that
    win over both built-ins and hub-local tools on name conflicts.
    """
    hub_dir = Path(hub_dir).resolve()
    if not hub_dir.is_dir():
        raise FileNotFoundError(f"hub directory not found: {hub_dir}")

    settings = settingslib.load(hub_dir)
    session_id = memlib.make_session_id()
    output_dir = memlib.session_output_dir(hub_dir, session_id)

    # Resolve the hub model first — it decides which sub-agents are delegates.
    # A caller-supplied override (a scheduled task's `model:`) wins over both
    # .env MODEL and AGENTS.md `model:`.
    main_spec = agents_loader.load_main(hub_dir)
    main_model_id = (model_override or "").strip() or settings.model or main_spec.spec.model
    if not main_model_id:
        raise RuntimeError(
            "no model configured. Set MODEL in <hub>/.env or `model:` in AGENTS.md frontmatter."
        )

    skills, delegate_agents = _load_skills_and_delegates(hub_dir, main_model_id)
    # Build each delegate's model up front so a missing provider key degrades
    # it to an inline skill (hub still boots) rather than crashing the build.
    kept, fallbacks = _prepare_delegates(delegate_agents)
    for loaded in fallbacks:
        skills.append(agents_loader.to_skill(loaded, "its model could not be built"))
    skills = _with_core_skills(skills)     # chat runtime gets core skills
    knowledge = knowledge_loader.load_all(hub_dir)
    log.info(
        "hub %s: %d skill(s), %d delegate(s), %d knowledge doc(s)",
        hub_dir.name, len(skills), len(kept), len(knowledge),
    )

    ctx = HubContext(
        hub_dir=hub_dir,
        output_dir=output_dir,
        session_id=session_id,
        settings=settings,
        skills=skills,
        knowledge=knowledge,
        delegates=[loaded for loaded, _ in kept],
    )

    # Per-user connections gate (Composio-backed). Hangs on ctx so tools reach
    # it at call time via ctx.connections.require(app). Inert if the hub set no
    # CONNECTIONS, so existing hubs are unchanged.
    connlib.attach(ctx)

    # Tool registry: pre-shipped (with closures over ctx) + hub-local.
    builtin: dict[str, FunctionTool] = make_builtin_tools(ctx)
    local: dict[str, FunctionTool] = tools_local_loader.load_all(hub_dir)
    overlap = set(builtin) & set(local)
    if overlap:
        log.info("hub-local tools override built-ins: %s", sorted(overlap))
    registry: dict[str, FunctionTool] = {**builtin, **local, **(extra_tools or {})}

    # Gate access-controlled tools from <hub>/restricted/. No-op when the hub
    # has no restricted/ folder, so existing hubs are unchanged.
    from . import access  # deferred to avoid circular import via __init__.py
    from .apps import cards
    registry = cards.wrap(hub_dir, access.apply(hub_dir, registry))
    _add_curator_tool(ctx, registry, access)
    _add_jev_tool(ctx, registry, access)
    from . import hitl, tool_fakes
    # evals: fake tool results (and stand-ins for faked tools not connected yet), inert otherwise
    registry = tool_fakes.wrap_registry(registry, stand_ins=True)
    # Approval rules apply before a fake; the tools they add (ask_question) are faked too.
    registry = tool_fakes.wrap_added(registry, hitl.equip(hub_dir, registry))

    from .hitl import gate as hitl_gate

    # The access check per call (milestone B) first, then the approval gate.
    mcp_servers = [access.guard.checked_server(hitl_gate.guard_mcp_server(s, hub_dir), hub_dir)
                   for s in load_mcp_servers(mcp_loader.load_all_raw(hub_dir))]

    # Delegates run as within-turn subagents the main agent calls (as_tool),
    # each on its own model. Built from the gated registry so their tool scope
    # respects restricted/.
    delegate_tools = [access.guard.run_checked(t, hub_dir) for t in _build_delegate_tools(kept, registry)]

    main_model = modellib.build(main_model_id)

    instructions = _compose_instructions(main_spec.instructions, ctx, backend="openai-agents")

    # Only override model_settings when an effort is configured, so the unset
    # case keeps the Agent's default ModelSettings (reasoning=None) and the
    # provider's own default applies.
    extra: dict = {}
    if settings.reasoning_effort:
        from agents import ModelSettings
        from openai.types.shared import Reasoning

        # model_construct: the pinned openai types stop at xhigh, and the level
        # goes on to LiteLLM as `reasoning_effort` (the provider has the final
        # say on which levels a model takes).
        extra["model_settings"] = ModelSettings(
            reasoning=Reasoning.model_construct(effort=settings.reasoning_effort)
        )

    main = Agent(
        name=main_spec.spec.name,
        instructions=instructions,
        model=main_model,
        tools=list(registry.values()) + delegate_tools,
        mcp_servers=mcp_servers,
        **extra,
    )
    return main


# ---------------------------------------------------------------------------
# Helpers shared with factory_claude.
# ---------------------------------------------------------------------------
def _with_core_skills(skills: list) -> list:
    """Merge hubzoid's core-shipped skills into a hub's skill list, lowest
    priority (a hub `skills/` or `agents/`-promoted skill of the same name
    wins). Called by the chat factories only — the MCP surface deliberately
    does not get core skills (they assume the chat runtime's tools)."""
    by_name = {s.spec.name: s for s in skills}
    for s in skills_loader.load_core():
        if s.spec.name in by_name:
            log.info("hub defines %r; the core-shipped skill is not used", s.spec.name)
            continue
        by_name[s.spec.name] = s
    return list(by_name.values())


def _add_curator_tool(ctx: HubContext, registry: dict, access) -> None:
    """Add the core-shipped hub memory and hub change tools (`curator`-gated)
    and the personal memory tools to the registry.

    Present on every hub but hidden/denied unless the caller is in the hub's
    `curator` Open WebUI group on a verified-login surface (same wall as
    restricted/ tools). A hub that already defines its own tool of the same
    name keeps it — hub wins over the core tool.
    """
    from .hub_changes.tools import gate
    from .tools import curator as curator_tool

    for ft in curator_tool.make(ctx):
        if ft.name in registry:
            log.info("hub tool %r overrides the core curator tool", ft.name)
            continue
        # Added after access.apply, so the per-call run check is applied here.
        registry[ft.name] = access.guard.run_checked(
            gate(ft, ctx.hub_dir, access, curator_tool.CURATOR_PERMISSION), ctx.hub_dir)
    # Memory: each person's own entries. No grant needed; a call with nobody
    # present, in a shared channel or with Memory off is refused by the tool
    # itself. Like every tool, it stops when the run's account loses the hub or
    # its credential ends.
    from . import memories
    from .learnings import tools as learning_tools

    for ft in memories.make(ctx.hub_dir):
        registry.setdefault(ft.name, access.guard.run_checked(_switched(ft, ctx.hub_dir, "memory"), ctx.hub_dir))
    # Learnings: anyone who uses the agent may suggest; the service enforces who
    # may and who reviews. Not tied to in-app editing.
    for ft in learning_tools.make(ctx.hub_dir):
        if ft.name in registry:
            log.info("hub tool %r overrides the core learnings tool", ft.name)
            continue
        registry[ft.name] = access.guard.run_checked(_switched(ft, ctx.hub_dir, "learnings"), ctx.hub_dir)
    # Signals and offers: corrections and one-tap offers, each behind its switch.
    from .signals import tools as signal_tools

    for ft in signal_tools.make(ctx.hub_dir):
        if ft.name in registry:
            continue
        switch = "offers" if ft.name == "offer_to_keep" else "signals"
        registry[ft.name] = access.guard.run_checked(_switched(ft, ctx.hub_dir, switch), ctx.hub_dir)
    # Dreaming: for reviewers and managers, with the switch on or off (a person may ask for one run).
    from .dreaming import tools as dream_tools

    for ft in dream_tools.make(ctx.hub_dir):
        if ft.name not in registry:
            registry[ft.name] = access.guard.run_checked(_switched(ft, ctx.hub_dir, "review"), ctx.hub_dir)
    # Reading other people's chats: only for holders of Review conversations, each read logged.
    from .review import tools as review_tools

    for ft in review_tools.make(ctx.hub_dir):
        if ft.name not in registry:
            registry[ft.name] = access.guard.run_checked(_switched(ft, ctx.hub_dir, "conversations"), ctx.hub_dir)


def _switched(ft, hub_dir, switch: str):
    """The tool shows only while its switch is on (Settings, Learnings)."""
    from .learnings import settings as switches
    from .tool_classes import copy_tool

    def enabled(*args, **kwargs) -> bool:
        if switch == "memory":
            return switches.get_all(hub_dir).get("memory", True)
        if switch == "conversations":   # only holders of Review conversations see these tools
            from .access.identity import current_identity
            from .review import service as review_service

            who = current_identity().user
            return bool(who) and review_service.may_review(hub_dir, str(who).lower())
        if switch == "review":   # Dreaming tools: reviewers and managers only
            from .access.identity import current_identity
            from .learnings import service as learning_service

            who = current_identity().user
            return bool(who) and learning_service.can_review_any(hub_dir, str(who).lower())
        if not switches.on(hub_dir, switch):
            return False
        # Learnings: only for someone who may suggest on this agent.
        from .access.identity import current_identity
        from .learnings import service as learning_service

        who = current_identity().user
        # Anyone who uses the agent may correct it, and be offered to keep
        # something for themselves. A team offer needs Suggest learnings,
        # which offers.make checks.
        if switch in ("signals", "offers"):
            return bool(who)
        return bool(who) and learning_service.can_suggest(hub_dir, str(who).lower())

    # The marker makes every runtime's listing (chat, Claude, Codex, MCP) ask
    # this check; the invoke below refuses too, so hiding is not the only wall.
    enabled.hubzoid_permission = f"switch:{switch}"
    enabled.hubzoid_key = ("switch", str(hub_dir), switch, ft.name)
    original = ft.on_invoke_tool

    async def invoke(ctx, input_str):
        import asyncio

        if not await asyncio.to_thread(enabled):
            off = {"memory": "Memory", "learnings": "Learnings", "signals": "Feedback", "offers": "Offers in chat"}
            if switch in off and not await asyncio.to_thread(switches.on, hub_dir, switch):
                return f"[not available: {off[switch]} is off for this agent, so nothing was saved.]"
            return "[not available: This needs a permission you don't have.]"
        return await original(ctx, input_str)

    return copy_tool(ft, is_enabled=enabled, on_invoke_tool=invoke)


def _add_jev_tool(ctx: HubContext, registry: dict, access) -> None:
    """Add the core-shipped `call_jev` chat tool, gated by the `jev` capability.

    Disabled until an administrator grants `jev`: the same guard as `remember`
    hides it from everyone else and refuses a call that reaches it anyway. A
    hub tool of the same name keeps its own gate: hub wins, as for `remember`.
    """
    from .tools import call_jev as jev_tool

    for ft in jev_tool.make(ctx):
        if ft.name in registry:
            log.info("hub tool %r overrides the core call_jev tool", ft.name)
            continue
        registry[ft.name] = access.guard.run_checked(
            access.guard_tool(ft, jev_tool.JEV_PERMISSION, ctx.hub_dir), ctx.hub_dir)


def _load_skills_and_delegates(hub_dir: Path, hub_model: str | None):
    """Return (skills, delegate_agents).

    skills = real skills/ + skill-classified sub-agents, deduped by name (real
    skills/ win on conflict, with a warning). delegate_agents = LoadedAgent
    objects whose `model:` differs from the hub on the same engine.
    """
    from . import handover

    # Precedence within the hub: hub `skills/` > `agents/`-promoted. Core-shipped
    # skills are NOT merged here — they're a chat-runtime concern added by the
    # chat factories via `_with_core_skills`, so the MCP surface (which also
    # calls this) does NOT advertise core skills like `dashboard` whose delivery
    # tool (write_artifact) it doesn't expose.
    real = skills_loader.load_hub(hub_dir)
    skill_agents, raw_delegates = agents_loader.split_subagents(hub_dir, hub_model)
    by_name: dict[str, object] = {s.spec.name: s for s in real}
    for loaded in skill_agents:
        s = agents_loader.to_skill(loaded, handover.skill_reason(loaded.spec.model, hub_model),
                                   over_mcp=hub_model is None)
        if s.spec.name in by_name:
            log.warning(
                "skill name collision: %r exists in both skills/ and agents/. "
                "skills/ wins (%s).",
                s.spec.name, by_name[s.spec.name].source_path,
            )
            continue
        by_name[s.spec.name] = s

    # Dedupe delegates by their handover tool-name (names can slug-collide,
    # e.g. "opus-helper" and "opus_helper"). First wins, mirroring skills.
    delegate_agents: list = []
    seen_tools: dict[str, object] = {}
    for loaded in raw_delegates:
        tname = handover.tool_name(loaded.spec.name)
        if tname in seen_tools:
            log.warning(
                "delegate tool-name collision: %r yields %r, already used by %s. "
                "keeping the first (%s).",
                loaded.spec.name, tname, seen_tools[tname], loaded.source_path,
            )
            continue
        seen_tools[tname] = loaded.source_path
        delegate_agents.append(loaded)
    return list(by_name.values()), delegate_agents


def _load_skills_and_promoted_agents(hub_dir: Path) -> list:
    """Back-compat: skills view with no delegate detection (all agents -> skills)."""
    return _load_skills_and_delegates(hub_dir, None)[0]


def _prepare_delegates(delegate_agents: list):
    """Build each delegate's model up front. Returns (kept, fallbacks).

    kept = [(LoadedAgent, LitellmModel)]; fallbacks = LoadedAgents whose model
    could not be built (e.g. missing provider key) — the caller demotes them to
    inline skills so the hub still boots.
    """
    kept: list = []
    fallbacks: list = []
    for loaded in delegate_agents:
        try:
            m = modellib.build(loaded.spec.model)
        except modellib.MissingProviderKey as exc:
            log.warning("delegate %r cannot run (%s); loading it as a skill instead.",
                        loaded.spec.name, exc)
            fallbacks.append(loaded)
        except Exception as exc:  # noqa: BLE001 — an optional delegate must never
            # harder-fail than the old skill path; degrade so the hub still boots.
            log.warning("delegate %r failed to build (%s); loading it as a skill instead.",
                        loaded.spec.name, exc)
            fallbacks.append(loaded)
        else:
            kept.append((loaded, m))
    return kept, fallbacks


def _build_delegate_tools(kept: list, registry: dict):
    """Wrap each kept delegate as an Agent.as_tool FunctionTool.

    The sub-agent runs on its own model in an isolated context; its final
    message returns as the tool result and the main agent keeps control.
    """
    from . import handover

    tools: list = []
    reg_names = list(registry.keys())
    for loaded, model in kept:
        scoped = handover.scoped_tool_names(loaded.spec.tools, reg_names)
        sub = Agent(
            name=loaded.spec.name,
            instructions=loaded.instructions,
            model=model,
            tools=[registry[n] for n in scoped],
        )
        tools.append(sub.as_tool(
            tool_name=handover.tool_name(loaded.spec.name),
            tool_description=loaded.spec.description,
        ))
    return tools


def _compose_instructions(body: str, ctx: HubContext, *, backend: str) -> str:
    """Append the Hubzoid runtime addendum to the user's AGENTS.md body.

    Honours the `auto_addendum: false` opt-out on the main agent.
    """
    if not system_addendum.is_enabled(ctx.hub_dir):
        return body
    return body.rstrip() + "\n\n" + system_addendum.build(ctx, backend=backend)


def hub_tool_registry(hub_dir: Path) -> dict[str, FunctionTool]:
    """The hub's pre-shipped and local tools, gated as for the main agent
    (access and approvals), for a station to pick from. A station gets only the names it lists; nothing
    else here (skills, delegates, MCP servers) reaches it."""
    hub_dir = Path(hub_dir).resolve()
    settings = settingslib.load(hub_dir)
    session_id = memlib.make_session_id()
    ctx = HubContext(hub_dir=hub_dir, output_dir=memlib.session_output_dir(hub_dir, session_id),
                     session_id=session_id, settings=settings,
                     knowledge=knowledge_loader.load_all(hub_dir))
    connlib.attach(ctx)
    registry: dict[str, FunctionTool] = {**make_builtin_tools(ctx), **tools_local_loader.load_all(hub_dir)}
    from . import access, hitl, tool_fakes
    # The same approval gate as every agent's tools; an unattended station call
    # that needs a person is refused by it, and no question tool is added. An
    # eval case's fake results reach a station's tools as they do the agent's.
    registry = tool_fakes.wrap_registry(access.apply(hub_dir, registry))
    return tool_fakes.wrap_added(registry, hitl.equip(hub_dir, registry, questions=False))
