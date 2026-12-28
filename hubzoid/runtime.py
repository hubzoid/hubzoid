"""Runtime abstraction — one hub folder, swappable execution backend.

A `Runtime` exposes a tiny surface that the FastAPI bridge (`server.py`) and
CLI (`cli.py`) consume without caring which engine sits underneath:

  * `name`                  -> what /v1/models reports
  * `stream_events(prompt)` -> async iterator of answer text (`str`) and typed
                               `hubzoid.run_events` items (tool calls and
                               results, reasoning, notices)
  * `stream(prompt)`        -> the 1.0.x text of the same turn:
                               `run_events.as_text(stream_events(prompt))`
  * `run(prompt)`           -> single accumulated response string

Three backends today:
  * OpenAI Agents SDK (provider-prefixed models) — `OpenAIAgentsRuntime`, in this file.
  * Claude Agent SDK (`MODEL=claude-local`) — `ClaudeRuntime`, in
    `factory_claude.py`.
  * Codex app-server (`MODEL=codex-local`) — `CodexRuntime`, in `factory_codex.py`.

Loaders and tool implementations are runtime-neutral by contract (see
AGENTS.md). Only this module and the runtime factory files know which engine is
in play. Keep it that way.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Protocol

from . import run_events
from . import settings as settingslib
from .run_events import Notice, StreamItem, ToolCall, ToolResult

log = logging.getLogger("hubzoid.runtime")


class Runtime(Protocol):
    name: str

    def stream_events(self, prompt: str) -> AsyncIterator[StreamItem]: ...

    def stream(self, prompt: str) -> AsyncIterator[str]: ...

    async def run(self, prompt: str) -> str: ...

    async def aopen(self) -> None: ...

    async def aclose(self) -> None: ...


def _resolve_model_id(hub_dir: Path, settings) -> str:
    """The effective MODEL for a hub.

    Precedence: ``.env`` MODEL -> AGENTS.md ``model:`` frontmatter -> the
    bundled Claude Agent SDK backend (``claude-local``). The final default
    means a hub with no model configured anywhere still runs (Claude SDK on
    Sonnet via the bundled ``claude`` login) instead of erroring at build
    time — operators don't have to set MODEL just to get started.
    """
    model_id = (settings.model or "").strip()
    if model_id:
        return model_id
    try:
        from .loaders import agents as agents_loader
        model_id = (agents_loader.load_main(hub_dir).spec.model or "").strip()
    except Exception:  # noqa: BLE001 — missing/invalid AGENTS.md falls through to default
        model_id = ""
    return model_id or "claude-local"


_CLAUDE_TIERS = frozenset({"opus", "sonnet", "haiku"})


@dataclass(frozen=True)
class Effective:
    """The model a call runs on: the id, its engine (``test``, ``codex``,
    ``claude``, ``litellm``) and who serves it (``test``, ``subscription``,
    ``bedrock``, ``api``)."""
    model: str
    engine: str
    provider: str


def classify(model_id: str) -> Effective:
    """Engine and provider of one model id. Every place that runs a model or
    reports on one decides through this, never its own prefix test."""
    from . import bedrock, testing_runtime

    m = (model_id or "").strip()
    low = m.lower()
    if testing_runtime.is_test_model(m):
        return Effective(m, "test", "test")
    if low == "codex-local" or low.startswith("codex-local/"):
        return Effective(m, "codex", "subscription")
    if low.startswith("claude-local"):
        return Effective(m, "claude", "subscription")
    if bedrock.is_bedrock(m):
        return Effective(m, "claude" if bedrock.is_claude(m) else "litellm", "bedrock")
    return Effective(m, "litellm", "api")


def _apply_model_override(base_id: str, override: str) -> tuple[str, str]:
    """Resolve a per-run model override against the hub's model.

    A bare name follows the hub's provider: a Claude tier
    (``opus``/``sonnet``/``haiku``) or a ``claude-*`` id becomes
    ``claude-local/<x>`` on a claude-local hub (``_parse_model_pin`` needs that
    prefix) and ``bedrock/<x>`` on a Bedrock hub, as does a Bedrock Claude id or
    ARN there. An id that names its backend (``claude-local/...``,
    ``bedrock/...``, ``codex-local``, an OpenAI/LiteLLM id like ``gpt-4o``) is
    used as written, so a deliberate switch of engine or provider works.

    Returns (model_id_for_backend_selection, override_passed_to_factory) — the
    two are the same string; both are returned for call-site clarity.
    """
    from . import bedrock

    ov = override.strip()
    low = ov.lower()
    base = base_id.strip().lower()
    if base.startswith("claude-local") and not low.startswith("claude-local"):
        if low in _CLAUDE_TIERS or low.startswith("claude-"):
            # Use the lowercased form — the Claude CLI recognizes `opus`/`sonnet`/
            # `haiku` and `claude-*` ids only in lowercase, and _parse_model_pin
            # passes the suffix through verbatim.
            norm = f"claude-local/{low}"
            return norm, norm
    names_backend = low.startswith(("claude-local", "codex-local")) or ("/" in low and not low.startswith("arn:"))
    if bedrock.is_bedrock(base) and not names_backend and bedrock.is_claude_name(ov):
        name = low if (low in _CLAUDE_TIERS or low.startswith("claude-")) else ov
        norm = f"{bedrock.PREFIX}{name}"
        return norm, norm
    return ov, ov


def follow_hub(hub_dir: Path, override: str | None = None) -> str:
    """The model id a call runs on: the hub's own, or ``override`` resolved
    against it (see `_apply_model_override`)."""
    base = _resolve_model_id(Path(hub_dir), settingslib.load(Path(hub_dir)))
    ov = (override or "").strip()
    return _apply_model_override(base, ov)[0] if ov else base


def effective_model(hub_dir: Path, override: str | None = None) -> Effective:
    """The hub's model, or an override resolved against it, with its engine and provider."""
    return classify(follow_hub(hub_dir, override))


def check_bedrock(model_id: str) -> None:
    """Refuse to start a Bedrock model with no region (both engines would fall
    back to different ones) or an application profile that cannot be read."""
    from . import bedrock

    if bedrock.is_bedrock(model_id):
        bedrock.require_region(model_id)
        bedrock.is_claude(model_id)


def litellm_region(model_id: str) -> dict:
    """``aws_region_name`` for a LiteLLM call on Bedrock: the one region both
    engines use, never LiteLLM's own us-west-2 fallback."""
    from . import bedrock

    return {"aws_region_name": bedrock.require_region(model_id)} if bedrock.is_bedrock(model_id) else {}


def remote_enabled(hub_dir: Path) -> bool:
    """This hub's turns go to an AgentCore runner (``HUBZOID_RUNNER=agentcore``)
    and this process is not itself a runner. Callers pass the runner-only
    arguments to ``build`` only then, so every other call is as before."""
    return settingslib.load(Path(hub_dir)).runner == "agentcore" and not _in_runner()


def _in_runner() -> bool:
    """Inside an AgentCore runner or MCP microVM (``HUBZOID_ROLE``): its turns
    always run here. Read directly so other processes never import the runner."""
    import os

    return (os.environ.get("HUBZOID_ROLE") or "").strip().lower() in ("runner", "mcp")


def build(hub_dir: Path, *, extra_tools: dict | None = None,
          max_turns: int | None = None, model: str | None = None,
          guardrails: bool = True, local: bool = False, bundle: dict | None = None) -> Runtime:
    """The hub's runtime (`_build`), with the main agent's guardrails attached
    when it sets any (`hubzoid.guardrails`). `guardrails=False` is for builds
    that run the hub's own prompts, not people's messages: scheduled tasks,
    workflow agent calls and doctor's reply check. A bad `guardrails:` value
    raises here, so a hub never starts unprotected.

    With `HUBZOID_RUNNER=agentcore` the turns run on an AgentCore runner
    (`hubzoid.runner`); guardrails still run here, around the remote stream.
    `local=True` keeps a build in this process whatever the setting (evals,
    whose fake tools exist only here). `bundle` names the extra tools so a
    runner can rebuild them (a scheduled task's: {"kind": "schedule", ...})."""
    rt = _build(hub_dir, extra_tools=extra_tools, max_turns=max_turns, model=model,
                local=local, bundle=bundle)
    if guardrails and (Path(hub_dir) / "AGENTS.md").is_file():
        from . import guardrails as guardrails_lib

        cfg = guardrails_lib.load(Path(hub_dir).resolve())
        if cfg is not None:
            guardrails_lib.attach(rt, Path(hub_dir).resolve(), cfg)
    return rt


def _build(hub_dir: Path, *, extra_tools: dict | None = None,
           max_turns: int | None = None, model: str | None = None,
           local: bool = False, bundle: dict | None = None) -> Runtime:
    """Pick the backend for this hub based on `MODEL` in <hub>/.env.

    `MODEL=claude-local` -> Claude Agent SDK (subprocess + `claude` login).
    anything else        -> OpenAI Agents SDK + LiteLLM (existing behavior).
    `MODEL` unset (and no AGENTS.md `model:`) -> claude-local default; see
    `_resolve_model_id`. We never error on a missing model.

    `extra_tools` ({name: FunctionTool}) are merged into the registry on top
    of built-ins + hub-local — used by scheduled-task runs to inject their
    internal tools (run_git, write_hub_file) without leaking them into chat.
    `max_turns` overrides the per-call agent-turn cap (default 20) — long
    unattended runs need more headroom than a chat turn.
    `model` overrides the hub's configured model for this build only — used by
    a scheduled task's `model:` frontmatter so one job can run on a heavier
    (or cheaper) tier than the hub default, without touching .env. It wins
    over both `.env` MODEL and AGENTS.md `model:`.
    """
    hub_dir = Path(hub_dir).resolve()
    settings = settingslib.load(hub_dir)
    base_id = _resolve_model_id(hub_dir, settings)
    override = (model or "").strip() or None
    if override:
        model_id, override = _apply_model_override(base_id, override)
    else:
        model_id = base_id
        if not (settings.model or "").strip():
            log.info(
                "hub %s: no MODEL in .env; defaulting to %s",
                hub_dir.name, model_id,
            )

    if settings.runner != "local" and not local and not _in_runner():
        if settings.runner != "agentcore":
            raise ValueError(f"HUBZOID_RUNNER={settings.runner!r}: use 'local' (default) or 'agentcore'.")
        if extra_tools and not bundle:
            raise ValueError("These extra tools cannot be rebuilt on an AgentCore runner (no bundle named).")
        from .runner.client import AgentCoreRuntime

        return AgentCoreRuntime(hub_dir, settings, model_id=model_id, max_turns=max_turns,
                                model=model, bundle=bundle)

    from . import testing_runtime
    eff = classify(model_id)
    if eff.engine == "test":
        # Deterministic scripted replies for tests; refused unless enabled.
        return testing_runtime.build(hub_dir, model_id=model_id, settings=settings)

    if eff.engine == "codex":
        from .factory_codex import build_codex_runtime
        return build_codex_runtime(hub_dir, extra_tools=extra_tools,
                                   max_turns=max_turns, model_override=model_id)

    check_bedrock(model_id)
    if eff.engine == "claude":
        from .factory_claude import build_claude_runtime
        return build_claude_runtime(hub_dir, extra_tools=extra_tools,
                                    max_turns=max_turns, model_override=override)

    from . import otel as otellib
    otellib.openai_otel_setup(endpoint=settings.otel_endpoint, hub=hub_dir.name)
    # The Agents SDK exports every run to OpenAI's trace dashboard whenever an
    # OpenAI key is present. Keep that off unless the hub opts in.
    from agents import set_tracing_disabled
    set_tracing_disabled(not settings.openai_tracing)
    from .factory import build_agent
    return OpenAIAgentsRuntime(
        build_agent(hub_dir, extra_tools=extra_tools, model_override=override),
        max_turns=max_turns, tool_mode=settings.show_tools, hub_dir=hub_dir,
        vision=(settings.vision_enabled, settings.vision_max_edge,
                settings.vision_max_images))


# ---------------------------------------------------------------------------
# OpenAI Agents SDK backend (the default, factored out of server.py).
# ---------------------------------------------------------------------------
class OpenAIAgentsRuntime:
    """Wraps an `agents.Agent` + `Runner.run_streamed` behind the Runtime API."""

    def __init__(self, agent, *, max_turns: int | None = None,
                 tool_mode: str = "compact", hub_dir=None,
                 vision: tuple[bool, int, int] = (True, 1568, 4)):
        self._agent = agent
        self._max_turns = max_turns or 20
        self._tool_mode = tool_mode
        self._hub_dir = hub_dir
        self._vision = vision
        self.name = agent.name
        # MCP servers come back from the loader unconnected. The Agents SDK
        # requires they be connected before it will list their tools (the
        # Claude backend manages this itself, hence this is OpenAI-only). The
        # connection MUST be opened and closed in the SAME asyncio task — an
        # MCP stdio server binds an anyio task group / cancel scope to the
        # opening task, so connecting inside a per-request stream() and tearing
        # down elsewhere raises "cancel scope in a different task" /
        # ClosedResourceError. So callers open once in a stable task (the
        # bridge lifespan, or a one-shot CLI coroutine) via aopen()/aclose();
        # request tasks then just *use* the already-connected servers.
        self._mcp_servers = list(getattr(agent, "mcp_servers", []) or [])
        self._stack = None
        self._opened = False
        # Set when the last run failed. Chat still shows the error text; a
        # one-shot caller (run_once) raises instead.
        self.last_error: BaseException | None = None

    async def aopen(self) -> None:
        """Connect MCP servers within the calling task. A server that fails to
        connect is dropped (with a warning) rather than crashing the agent —
        a broken connector shouldn't take down chat or a scheduled run.

        Idempotent. Pair every aopen() with an aclose() in the SAME task."""
        if self._opened:
            return
        self._opened = True
        if not self._mcp_servers:
            self._agent.mcp_servers = []
            return
        from contextlib import AsyncExitStack

        self._stack = AsyncExitStack()
        live = []
        for s in self._mcp_servers:
            name = getattr(s, "name", "?")
            try:
                await self._stack.enter_async_context(s)  # __aenter__ = connect
                live.append(s)
                log.info("MCP server %r connected", name)
            except Exception as exc:  # noqa: BLE001
                log.warning("MCP server %r failed to connect; disabling it: %s",
                            name, exc)
        # Keep only servers that actually connected, so the SDK never tries to
        # list_tools() on a dead one ("Server not initialized" error).
        self._agent.mcp_servers = live

    async def aclose(self) -> None:
        """Tear down MCP connections. Must run in the same task as aopen()."""
        if self._stack is not None:
            try:
                await self._stack.aclose()
            except Exception as exc:  # noqa: BLE001 — teardown best-effort
                log.warning("MCP cleanup error (ignored): %s", exc)
            self._stack = None
        self._opened = False

    async def stream_events(self, prompt: str) -> AsyncIterator[StreamItem]:
        """Run one turn as a typed stream (see `hubzoid.run_events`), after the
        hub's usage limits admit it (`hubzoid.budgets`)."""
        from . import _request_ctx, budgets

        model = getattr(self._agent, "model", None)
        model = getattr(model, "model", model)
        slot = _request_ctx.native_session()
        if slot is not None and getattr(slot, "model", None):
            model = slot.model  # the person's choice for this turn (see _stream)

        def refuse(exc):
            self.last_error = exc

        # Closed at once when the turn is cut off, so the budget hold reaches
        # the usage row (a bare loop leaves it to garbage collection).
        from contextlib import aclosing

        async with aclosing(budgets.guarded(self._hub_dir, str(model) if model else None,
                                            lambda: self._turn_events(prompt), refuse)) as items:
            async for item in items:
                yield item

    async def _turn_events(self, prompt: str) -> AsyncIterator[StreamItem]:
        """When the caller connected personal MCP servers (see
        `personal_mcp`), the turn runs on a per-turn clone of the agent that also
        carries those servers, each with the caller's own token. The shared
        agent is never modified."""
        personal = self._personal_servers()
        if not personal:
            async for item in self._stream(self._agent, prompt):
                yield item
            return
        async for item in relay_in_task(lambda: self._stream_personal(prompt, personal)):
            yield item

    def stream(self, prompt: str) -> AsyncIterator[str]:
        """The 1.0.x text of one turn (the typed stream, rendered)."""
        return run_events.as_text(self.stream_events(prompt), tool_mode=self._tool_mode)

    def _personal_servers(self) -> list:
        if self._hub_dir is None:
            return []
        from . import personal_mcp
        from .access.identity import current_identity
        try:
            return personal_mcp.per_user_servers(self._hub_dir, current_identity())
        except Exception:  # noqa: BLE001 — a DB/token hiccup must never break chat
            log.warning("owui-mcp per-user injection skipped", exc_info=True)
            return []

    async def _hub_tool_names(self, agent) -> set[str]:
        """Every tool name the shared agent already exposes (function tools and
        the tools of its connected hub MCP servers)."""
        names = {getattr(t, "name", "") for t in (getattr(agent, "tools", None) or [])}
        for server in getattr(agent, "mcp_servers", None) or []:
            try:
                names |= {t.name for t in await server.list_tools()}
            except Exception:  # noqa: BLE001 — the run itself will surface a dead server
                log.debug("could not list tools of MCP server %r", getattr(server, "name", "?"))
        return names

    async def _stream_personal(self, prompt: str, personal: list):
        """Connect the caller's servers, run the turn on a clone, then close
        them. Runs inside one task (see `relay_in_task`)."""
        from contextlib import AsyncExitStack

        async with AsyncExitStack() as stack:
            live = await open_personal_mcp(stack, personal, await self._hub_tool_names(self._agent),
                                           hub_dir=self._hub_dir)
            agent = self._agent
            if live:
                # The connector tools join as function tools under their
                # namespaced names; their servers stay open on `stack`.
                agent = self._agent.clone(
                    tools=[*(self._agent.tools or []), *(t for _, tools in live for t in tools)])
            async for chunk in self._stream(agent, prompt):
                yield chunk

    async def _stream(self, agent, prompt: str) -> AsyncIterator[StreamItem]:
        from agents import ItemHelpers, Runner
        from openai.types.responses import ResponseTextDeltaEvent

        from . import _request_ctx, tool_events

        self.last_error = None
        text_accumulated = False
        shown: list[str] = []
        # call id -> short tool name, to name the result of each call.
        called: dict[str, str] = {}
        # Who the caller is, in the user turn as on Claude and Codex, so the
        # model can answer for (and about) the real person.
        from .access.identity import current_identity

        ident = current_identity()
        prompt = f"[Session context] Caller: {ident.user or 'automated run'}; surface: {ident.surface}.\n\n" + prompt
        # Native image vision: the turn's images become an input list (text +
        # input_image blocks). Plain string when there are none.
        run_input = prompt
        if self._hub_dir is not None:
            from . import vision_inject
            enabled, max_edge, max_images = self._vision
            run_input = vision_inject.openai_input(
                prompt, self._hub_dir, _request_ctx.get_chat_id(),
                enabled=enabled, max_edge=max_edge, max_images=max_images,
            )
        result = None
        try:
            # A model the person chose for this turn (SessionSlot.model, from
            # the chat's catalog), as on Claude; delegates keep their own.
            slot = _request_ctx.native_session()
            if slot is not None and getattr(slot, "model", None):
                from . import model as modellib

                if classify(slot.model).engine != "litellm":
                    raise ValueError(f"The model {slot.model!r} runs on another engine than this agent. "
                                     "Choose another model, or ask an administrator to fix the chat model list.")
                agent = agent.clone(model=modellib.build(slot.model))
            from . import budgets
            hooks = budgets.cost_hooks(getattr(agent, "model", None))
            extra = {"hooks": hooks} if hooks is not None else {}
            from .embed import scope as app_scope

            if app_scope.live_token():
                # A person's app token is live: no OpenAI trace, which would
                # keep tool errors before Hubzoid can clean them.
                from agents import RunConfig

                extra["run_config"] = RunConfig(tracing_disabled=True)
            result = Runner.run_streamed(agent, run_input, max_turns=budgets.cap_turns(self._max_turns), **extra)
            async for event in result.stream_events():
                if event.type == "raw_response_event" and isinstance(event.data, ResponseTextDeltaEvent):
                    if event.data.delta:
                        text_accumulated = True
                        shown.append(event.data.delta)
                        yield event.data.delta
                    continue
                if event.type == "run_item_stream_event":
                    item = event.item
                    if item.type == "message_output_item" and not text_accumulated:
                        text = ItemHelpers.text_message_output(item)
                        if text:
                            shown.append(text)
                            yield text
                    elif item.type == "tool_call_item":
                        raw = getattr(item, "raw_item", None)
                        name = getattr(raw, "name", None) or "tool"
                        args = getattr(raw, "arguments", None)
                        if isinstance(args, str) and args:
                            try:
                                import json as _json
                                args = _json.loads(args)
                            except Exception:  # noqa: BLE001
                                pass
                        short = tool_events.short_name(name)
                        # Record before formatting: `format_call` returns ""
                        # when SHOW_TOOLS=off, but an eval's expect_tools must
                        # still see the call.
                        _request_ctx.record_tool_call(short, args)
                        call_id = _openai_call_id(item)
                        called[call_id] = short
                        # 1.0.x printed one line per call and nothing for its result.
                        yield ToolCall(id=call_id, name=short, args=args,
                                       legacy=tool_events.format_call(short, args, mode=self._tool_mode))
                    elif item.type == "tool_call_output_item":
                        call_id = _openai_call_id(item)
                        failed = _openai_tool_failed(item)
                        # For an eval's result preview; a no-op in chat.
                        _request_ctx.record_tool_result(call_id, getattr(item, "output", None))
                        card = None if failed else _request_ctx.take_card(
                            getattr(item, "output", None), call_id=call_id, tool=called.get(call_id))
                        yield ToolResult(id=call_id, name=called.get(call_id, "tool"), ok=not failed,
                                         message=run_events.TOOL_FAILED if failed else None, card=card)
            # Surface final token usage for the usage envelope (best-effort).
            _record_openai_usage(result, _agent_model_name(agent))
            # Surface any download link the model did not echo itself.
            footer = tool_events.format_artifact_footer(
                _request_ctx.drain_artifacts(), "".join(shown))
            if footer:
                yield Notice(kind="artifacts", text=footer, legacy=footer)
        except Exception as exc:  # noqa: BLE001
            log.exception("openai-agents stream failed")
            self.last_error = exc
            # The calls made before the failure (a turn or dollar cap, a
            # provider error) are spent: budgets count them.
            if result is not None:
                _record_openai_usage(result, _agent_model_name(agent), status="error")
            _request_ctx.note_usage(status="error", model=_agent_model_name(agent))
            detail = f"{type(exc).__name__}: {exc}"
            yield Notice(kind="error", text=detail, legacy=f"\n\n[agent error: {detail}]")
        except BaseException:
            # Stopped before the end (the caller cancelled the turn, or closed
            # this stream): stop the model run too instead of letting it finish
            # unobserved in the background.
            if result is not None:
                try:
                    result.cancel()
                except Exception:  # noqa: BLE001 — best-effort
                    log.debug("could not cancel the agents run", exc_info=True)
                _record_openai_usage(result, _agent_model_name(agent), status="cancelled")
            raise

    async def run(self, prompt: str) -> str:
        pieces: list[str] = []
        async for chunk in self.stream(prompt):
            pieces.append(chunk)
        return "".join(pieces)


# ---------------------------------------------------------------------------
# Personal (per-user) MCP servers for the OpenAI and Codex backends. The Claude
# backend passes `personal_mcp.per_user_specs` to its SDK, which runs the client.
# ---------------------------------------------------------------------------
def personal_mcp_server(srv):
    """An unconnected Agents-SDK Streamable HTTP client for one
    `personal_mcp.PerUserServer`, named by its key and limited to the admin's tool
    allow-list. The caller's Bearer rides in the transport headers only."""
    from agents.mcp import MCPServerStreamableHttp, create_static_tool_filter

    from .loaders.mcp import call_timeout

    tool_filter = (create_static_tool_filter(allowed_tool_names=list(srv.allowed_tools))
                   if srv.allowed_tools else None)
    return MCPServerStreamableHttp(
        params={"url": srv.url, "headers": dict(srv.headers)},
        name=srv.key, tool_filter=tool_filter, cache_tools_list=True,
        client_session_timeout_seconds=call_timeout(),
    )


_TOOL_NAME_MAX = 64  # OpenAI function names: ^[A-Za-z0-9_-]{1,64}$


def connector_tool_name(server_key: str, tool: str) -> str:
    """A connector tool's name on every runtime: ``mcp__<server key>__<tool>``,
    what the Claude SDK calls it. Namespaced by server, as Mastra's MCPClient
    (``server_tool``) and Agno's ``tool_name_prefix`` do, so a connector tool
    never collides with a hub tool or another connector's.

    OpenAI accepts only letters, digits, ``_`` and ``-`` (64 at most). A tool
    name with other characters has them replaced by ``_`` and ends in a short
    hash of the server's own name, so ``issue.get`` and ``issue/get`` stay two
    tools; an overlong name is cut and ends in a hash too."""
    import hashlib
    import re

    def digest(value: str, n: int) -> str:
        return hashlib.sha256(value.encode()).hexdigest()[:n]

    clean = re.sub(r"[^A-Za-z0-9_-]", "_", tool)
    if clean != tool:
        clean += "_" + digest(tool, 6)
    name = re.sub(r"[^A-Za-z0-9_-]", "_", f"mcp__{server_key}__") + clean
    if len(name) > _TOOL_NAME_MAX:
        name = name[:_TOOL_NAME_MAX - 9] + "_" + digest(f"{server_key}\0{tool}", 8)
    return name


async def open_personal_mcp(stack, personal: list, taken: set[str], *, factory=None,
                            hub_dir=None) -> list:
    """Connect each personal server on `stack` and list its (allow-listed)
    tools, renamed ``mcp__<server key>__<tool>`` (:func:`connector_tool_name`).
    Returns ``[(server, tools)]`` for the servers kept.

    A server that fails to connect is dropped. A server with a tool whose name
    is already in `taken` (a hub tool, or an earlier personal server) is
    skipped for this turn and logged, so a personal tool never shadows a hub
    tool. Must run in the task that later closes `stack`.
    """
    import dataclasses

    from agents import Agent, RunContextWrapper
    from agents.mcp.util import MCPUtil

    make = factory or personal_mcp_server
    taken = set(taken)
    kept: list = []
    for srv in personal:
        server = make(srv)
        if hub_dir is not None:
            from .access.guard import checked_server
            from .hitl import gate as hitl_gate

            # The access check (milestone B) first, then the approval gate.
            server = checked_server(hitl_gate.guard_mcp_server(server, hub_dir), hub_dir)
        try:
            await stack.enter_async_context(server)
            tools = await MCPUtil.get_function_tools(
                server, False, RunContextWrapper(context=None), Agent(name="personal-mcp"))
            # The call still goes to the server's own tool name (bound when the
            # tool was built); only the name the model sees changes.
            tools = [dataclasses.replace(t, name=connector_tool_name(srv.key, t.name)) for t in tools]
            for t in tools:  # the connector it comes from, for an embedding app's tool limit
                t.hubzoid_connector = srv.server_id
            seen: set[str] = set()
            unique = [t for t in tools if not (t.name in seen or seen.add(t.name))]
            if len(unique) != len(tools):
                log.warning("personal MCP server %r lists %d tool(s) twice; the repeats are left out",
                            srv.key, len(tools) - len(unique))
            tools = unique
        except Exception as exc:  # noqa: BLE001 — one broken server never sinks the turn
            log.warning("personal MCP server %r unavailable this turn (%s)",
                        srv.key, type(exc).__name__)
            continue
        names = {t.name for t in tools}
        clash = names & taken
        if clash:
            log.warning("personal MCP server %r skipped this turn: tool name(s) %s "
                        "already used by the hub", srv.key, sorted(clash))
            continue
        taken |= names
        kept.append((server, tools))
    return kept


async def relay_in_task(make_agen):
    """Iterate ``make_agen()`` in a dedicated task and yield its items.

    An MCP HTTP client binds an anyio cancel scope to the task that opened it,
    so it must be closed by that same task. A request's stream generator can
    be finalized from another task (a client disconnect), so the per-turn
    connect, run and close happen in one task of their own, and closing this
    generator cancels that task. Context variables (identity, chat id) are
    copied into the task as usual.
    """
    import asyncio

    done = object()
    queue: asyncio.Queue = asyncio.Queue()

    async def pump():
        try:
            async for item in make_agen():
                await queue.put(item)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:  # noqa: BLE001 — re-raised in the consumer
            await queue.put(_Failure(exc))
        finally:
            queue.put_nowait(done)

    task = asyncio.create_task(pump())
    try:
        while True:
            item = await queue.get()
            if item is done:
                break
            if isinstance(item, _Failure):
                raise item.exc
            yield item
    finally:
        if not task.done():
            task.cancel()
        try:
            await task
        except BaseException:  # noqa: BLE001 — teardown is best-effort
            pass


class _Failure:
    def __init__(self, exc: BaseException):
        self.exc = exc


# The Agents SDK turns a tool exception into this text for the model (its
# default `failure_error_function`); that is how a failed call shows in the run.
_AGENTS_TOOL_ERROR_PREFIXES = (
    "An error occurred while running the tool",
    "An error occurred while parsing tool arguments",
)


def _openai_call_id(item) -> str:
    """The call id of an Agents SDK tool call or tool output item ('' if none)."""
    cid = getattr(item, "call_id", None)
    if not cid:
        raw = getattr(item, "raw_item", None)
        cid = raw.get("call_id") if isinstance(raw, dict) else getattr(raw, "call_id", None)
    return str(cid or "")


def _openai_tool_failed(item) -> bool:
    output = getattr(item, "output", None)
    return isinstance(output, str) and output.startswith(_AGENTS_TOOL_ERROR_PREFIXES)


def _agent_model_name(agent) -> str | None:
    """The model id an Agents SDK agent runs on (a string or a LitellmModel)."""
    model = getattr(agent, "model", None)
    if isinstance(model, str):
        return model
    return getattr(model, "model", None)


def _record_openai_usage(result, model: str | None = None, *, status: str = "ok") -> None:
    """Surface the OpenAI Agents run's token usage for the usage envelope.

    `result.context_wrapper.usage` accumulates across the run. The OpenAI path
    reports no dollar cost, so `cost_usd` is None (token counts still give
    relative cost). Best-effort — never break the stream on a shape change.
    """
    try:
        from . import _request_ctx
        usage = getattr(getattr(result, "context_wrapper", None), "usage", None)
        if usage is None:
            return
        inp = int(getattr(usage, "input_tokens", 0) or 0)
        out = int(getattr(usage, "output_tokens", 0) or 0)
        from . import usage as usage_lib

        _request_ctx.record_usage({
            "input_tokens": inp,
            "output_tokens": out,
            "total_tokens": int(getattr(usage, "total_tokens", inp + out) or (inp + out)),
            "cost_usd": None,
            "num_turns": getattr(usage, "requests", None),
            "model": model,
            "status": status,
            **usage_lib.litellm_details(usage),
        })
    except Exception as exc:  # noqa: BLE001 — telemetry must never break chat
        log.debug("openai usage capture skipped: %s", exc)


# Convenience for callers that want a JSON-debuggable view of which backend
# a hub resolved to (used by `hubzoid doctor`).
def describe(hub_dir: Path) -> str:
    settings = settingslib.load(hub_dir)
    model = _resolve_model_id(hub_dir, settings)
    try:
        eff = classify(model)
    except Exception:  # noqa: BLE001 - an unreadable Bedrock profile: doctor's model check says why
        eff = Effective(model, "claude", "bedrock")
    backend = {"test": "hubzoid-test", "codex": "codex-local", "litellm": "openai-agents"}.get(
        eff.engine, "claude-local" if eff.provider == "subscription" else "claude-bedrock")
    return json.dumps({"backend": backend, "model": model,
                       **({"provider": "bedrock"} if eff.provider == "bedrock" else {})})


class AgentRunError(RuntimeError):
    """A one-shot agent run failed. Raised by `run_once` so a workflow run is
    marked failed instead of treating the error text as a successful reply."""


def run_once(hub_dir, prompt: str, *, subject: str | None = None, **_kw) -> str:
    """One-shot: build the hub's runtime, run a single prompt, return the text.

    This is the backend-neutral seam behind a workflow's `hub.call_llm` /
    `hub.call_agent` — it reuses the hub's own runtime (same tools, model,
    skills), so a workflow talks to the exact agent a person would. Runs its own
    event loop, so it is safe to call from a DBOS step (a worker thread).

    Binds the workflow's **service identity** (`subject`, surface `workflow`) for
    the whole run, so a restricted tool the workflow was granted is reachable and
    audited under that identity.

    Returns only the model's answer: tool entries, reasoning, download footers
    and error decorations are chat presentation and never reach a workflow's
    data or report (`run_events.answer_only`).

    Raises `AgentRunError` when the run fails, rather than returning the error
    text the chat surface shows.
    """
    import asyncio
    import time

    from . import _request_ctx, usage as usage_lib
    from .access import Identity, identity_scope

    ident = Identity.make(subject, surface="workflow") if subject else None
    started = time.monotonic()
    raw: dict = {}

    async def _go() -> str:
        rt = build(Path(hub_dir), guardrails=False)   # the workflow's own prompt
        try:
            await rt.aopen()
            with _request_ctx.chat_scope(None):
                try:
                    text = await run_events.answer_only(rt, prompt)
                finally:
                    # Also when the deadline cuts the call off: the usage
                    # carries its budget hold, which the row below settles.
                    raw.update(_request_ctx.drain_usage())
                failure = _request_ctx.run_failure() or {}
        finally:
            await rt.aclose()
        err = getattr(rt, "last_error", None)
        if err is not None:
            # The class (usage_limit, auth, overloaded) when the runtime knows it.
            kind = failure.get("kind")
            kind = f" ({kind})" if kind and kind != "other" else ""
            raise AgentRunError(f"agent run failed{kind}: {type(err).__name__}: {err}") from err
        return text

    async def _bounded():
        from .workflows.deadlines import remaining
        async with asyncio.timeout(remaining(600)):
            return await _go()

    def _run() -> str:
        if ident is not None:
            with identity_scope(ident):
                return asyncio.run(_bounded())
        return asyncio.run(_bounded())

    status = "error"
    try:
        text = _run()
        status = "ok"
        return text
    finally:
        usage_lib.record(
            hub_dir, hub=Path(hub_dir).name, surface="workflow", kind="agent",
            subject=subject, model=raw.get("model"),
            input_tokens=raw.get("input_tokens"), output_tokens=raw.get("output_tokens"),
            cost_usd=raw.get("cost_usd"), status=status,
            duration_ms=int((time.monotonic() - started) * 1000),
            reservation=raw.get("budget_reservation"), **usage_lib.usage_details(raw),
        )


def plain_reason(exc: BaseException) -> str:
    """A failed model call as one safe line for a person: the CLI's own words
    for a Claude Code or Codex error ("Invalid API key"), else the error's
    type and message. Secrets are scrubbed either way."""
    from .codex_check import CodexUnusable
    from .factory_claude import ClaudeRunError
    from .redaction import scrub_error, scrub_text

    if isinstance(exc, (ClaudeRunError, CodexUnusable, AgentRunError)):
        text = scrub_text(str(exc)).strip().rstrip(".")
        return text[:2000] or scrub_error(exc)
    if isinstance(exc, TimeoutError) and not str(exc):
        return "no answer in time"
    return scrub_error(exc)


def run_settled(coro):
    """``asyncio.run(coro)`` for a claude-local call: an async generator the
    call left to the garbage collector finishes closing before the loop does.
    claude-agent-sdk's ``query()`` reads an inner generator it never closes, so
    a call cut short (a timeout, a cancelled run) leaves that generator, whose
    close stops the Claude Code process, to the loop's finaliser. Left to
    ``asyncio.run``'s shutdown, the close is cancelled and Python 3.12 prints
    "coroutine ignored GeneratorExit" and "Event loop is closed". Only those
    closing tasks are waited for; any other task is cancelled as before."""
    import asyncio

    async def main():
        try:
            return await coro
        finally:
            await _settle()

    return asyncio.run(main())


def _closing_generators() -> list:
    """The loop's tasks that close an async generator (``aclose()`` from the
    loop's finaliser hook), not yet done."""
    import asyncio

    return [t for t in asyncio.all_tasks()
            if not t.done() and type(t.get_coro()).__name__ == "async_generator_athrow"]


async def _settle(timeout: float = 8.0) -> None:
    """Up to ``timeout`` seconds, more than the SDK's own 5 s wait for the CLI
    to stop, so its escalation is not cut short."""
    import asyncio

    deadline = asyncio.get_running_loop().time() + timeout
    for _ in range(5):
        for _ in range(3):
            await asyncio.sleep(0)         # the finaliser hook schedules its close tasks
        pending = _closing_generators()
        left = deadline - asyncio.get_running_loop().time()
        if not pending or left <= 0:
            return
        await asyncio.wait(pending, timeout=left)


def reply_check(hub_dir, *, timeout: float = 60, model: str | None = None,
                record: bool = True) -> tuple[bool, str]:
    """One tiny real call: does the hub's model (or ``model``) answer? (True, "")
    on a non-empty reply, else (False, a short scrubbed reason). ``record=False``
    (doctor): no budget hold and no usage row, so the hub's database is not
    opened, created or upgraded."""
    spec = {"prompt": "Reply with the single word: ready", "timeout": timeout}
    if model:
        spec["model"] = model
    try:
        out = complete_once(hub_dir, spec, surface="diagnostics", kind="check", record=record)
    except Exception as exc:  # noqa: BLE001
        return False, plain_reason(exc)
    if str((out or {}).get("text") or "").strip():
        return True, ""
    return False, "The model returned an empty reply."


def complete_once(hub_dir, spec: dict, *, subject: str | None = None,
                  surface: str = "workflow", kind: str = "llm",
                  chat_id: str | None = None, record: bool = True) -> dict:
    """One tool-free model call: the seam behind a workflow's `hub.call_llm`.

    `spec` is plain data (so a DBOS step can checkpoint it): prompt, system,
    model (default: the hub's model), response_format ("text" or "json"), an
    optional JSON Schema and an optional reasoning ``effort`` (low, medium,
    high, xhigh or max: Codex's effort, Claude's effort plus a thinking budget
    for older models, LiteLLM's ``reasoning_effort``; unset passes nothing). LiteLLM models use their JSON mode; claude-local runs a
    single turn with no tools. Both get the same instruction and the same
    tolerant parsing. Returns {"text", "json", "model"} and records a usage row
    (`surface`, `kind` and `chat_id` label it: the web app's conversation
    titles are `web` / `background`). ``record=False`` skips the budget hold
    and the usage row, for doctor, which must not open the hub's database.

    With ``response_format: "json"`` and a ``schema``, the runtime's native
    structured output is used where it exists (Claude ``output_format``, an
    OpenAI-compatible ``json_schema`` response format); Codex falls back to the
    prompted instruction and tolerant parsing. ``result["structured"]`` says
    which path ran (``native``, ``prompted`` or ``test``), and the object is
    checked against the schema either way (``schema_errors``).
    """
    import asyncio
    import time

    from . import _request_ctx, structured, usage as usage_lib

    hub_dir = Path(hub_dir)
    eff = effective_model(hub_dir, spec.get("model"))
    model_id = eff.model
    want_json = spec.get("response_format") == "json"
    schema = spec.get("schema") if want_json and isinstance(spec.get("schema"), dict) else None
    native = schema is not None and eff.engine != "codex"
    prompt = spec["prompt"] + (structured.json_instruction(spec.get("schema")) if want_json and not native else "")
    path_used = "native" if native else ("prompted" if want_json else None)
    system = spec.get("system")
    from . import reasoning
    effort = reasoning.normalize(spec.get("effort"))
    from .workflows.deadlines import remaining
    budget = min(float(spec.get("timeout", 120)), remaining(120))
    async def bounded(coro):
        async with asyncio.timeout(budget):
            return await coro
    started = time.monotonic()
    usage: dict = {}
    status = "error"
    from . import budgets
    from contextlib import nullcontext
    admission = budgets.call(hub_dir, model=model_id) if record else nullcontext()
    admission.__enter__()          # refused here: nothing ran, nothing recorded
    try:
        from . import testing_runtime
        check_bedrock(model_id)
        if eff.engine == "test":
            text, usage = testing_runtime.complete(spec, model_id=model_id)
            path_used = "test" if want_json else None
        elif eff.engine == "codex":
            from .factory_codex import CodexRuntime
            async def codex_complete():
                rt = CodexRuntime(name="workflow", instructions=system or "Answer the user's request.",
                                  registry={}, model_setting=model_id, tool_mode="off", effort=effort)
                with _request_ctx.chat_scope(None):
                    answer = await rt.run(prompt)
                    measured = _request_ctx.drain_usage()
                if rt.last_error:
                    raise AgentRunError(str(rt.last_error)) from rt.last_error
                return answer, measured
            text, usage = asyncio.run(bounded(codex_complete()))
        elif eff.engine == "claude":
            from .factory_claude import claude_complete

            text, usage = run_settled(bounded(claude_complete(prompt, system=system, model_setting=model_id,
                                                              hub_dir=hub_dir, output_schema=schema,
                                                              effort=effort)))
            if native and usage.get("structured") != "native":
                raise AgentRunError("The model returned no structured output for the requested schema.")
        else:
            import litellm

            messages = ([{"role": "system", "content": system}] if system else []) + [
                {"role": "user", "content": prompt}]
            kwargs: dict = {"model": model_id, "messages": messages, "num_retries": 0, "timeout": budget,
                            **litellm_region(model_id)}
            bound = budgets.output_bound(model_id, prompt + (system or ""))
            if bound is not None:
                kwargs["max_tokens"] = bound      # what the dollar limit still allows
            if effort:
                kwargs["reasoning_effort"] = effort
            if schema is not None:
                kwargs["response_format"] = {"type": "json_schema",
                                             "json_schema": {"name": "result", "schema": schema}}
            elif want_json:
                kwargs["response_format"] = {"type": "json_object"}
            resp = asyncio.run(bounded(litellm.acompletion(**kwargs)))
            text = resp.choices[0].message.content or ""
            u = getattr(resp, "usage", None)
            try:
                cost = litellm.completion_cost(completion_response=resp)
            except Exception:  # noqa: BLE001 — unknown price: estimate later or leave empty
                cost = None
            usage = {"input_tokens": getattr(u, "prompt_tokens", None),
                     "output_tokens": getattr(u, "completion_tokens", None),
                     "cost_usd": cost, "model": model_id, **usage_lib.litellm_details(u)}
        parsed = structured.extract_json(text) if want_json else None
        result = {"text": text, "json": parsed, "model": usage.get("model") or model_id}
        if path_used:
            result["structured"] = path_used
        if schema is not None:
            result["schema_errors"] = structured.schema_errors(parsed, schema)
        status = "ok"
        return result
    finally:
        if record:
            usage_lib.record(
                hub_dir, hub=hub_dir.name, surface=surface, kind=kind, subject=subject,
                chat_id=chat_id,
                model=usage.get("model") or model_id, input_tokens=usage.get("input_tokens"),
                output_tokens=usage.get("output_tokens"), cost_usd=usage.get("cost_usd"),
                **usage_lib.usage_details(usage),
                status=status, duration_ms=int((time.monotonic() - started) * 1000),
                reservation=budgets.current_id(),
            )
        admission.__exit__(None, None, None)


def jev_once(hub_dir, spec: dict, *, subject: str | None = None) -> dict:
    """The seam behind a workflow's `hub.call_jev`: one typed decision from
    TypeSafe's Jev through OpenRouter. The adapter, its dedicated key and its
    checks live in `jev.py`, shared with the `call_jev` chat tool."""
    from . import jev

    return jev.call(hub_dir, spec, subject=subject)


class StationTimeout(AgentRunError):
    """A station ran past its active time limit."""


def run_station(hub_dir, station: dict, message: str, *, subject: str | None = None,
                timeout: float | None = None, registry: dict | None = None) -> dict:
    """One run of an isolated agent (a station), on its own engine.

    Fresh context: the station's instructions, exactly its listed tools, and
    `message`. Nothing from a parent conversation. The engine's own structured
    output constrains the result to the station's schema (Claude Agent SDK
    `output_format`, Codex app-server `outputSchema`), then it is validated
    here. Returns {"text", "output", "model", "usage"}; `output` is None when
    the answer held no JSON. Raises AgentRunError when the run fails
    (StationTimeout past `timeout`, which None leaves off); the caller decides
    on the one retry. Runs its own event loop, so it is safe inside a
    workflow step."""
    import asyncio
    import time

    from . import _request_ctx, structured, usage as usage_lib
    from .access import Identity, identity_scope
    from .stations import tools as station_tools

    hub_dir = Path(hub_dir)
    engine = station["engine"]
    model_setting = f"{engine}/{station['model']}" if station.get("model") else (
        "bedrock/sonnet" if engine == "bedrock" else engine)
    check_bedrock(model_setting)
    schema = station.get("schema")
    if registry is None:
        registry = station_tools.for_station(hub_dir, station.get("tools") or ())
    started = time.monotonic()
    usage: dict = {}
    status = "error"

    async def go():
        if engine in ("claude-local", "bedrock"):
            from .factory_claude import claude_station

            text, structured_out, measured = await claude_station(
                message, instructions=station["instructions"], registry=registry, schema=schema,
                model_setting=model_setting, hub_dir=hub_dir)
            return text, structured_out, measured
        if engine == "codex-local":
            from .factory_codex import CodexRuntime

            rt = CodexRuntime(name=station["name"], instructions=station["instructions"],
                              registry=dict(registry), model_setting=model_setting, tool_mode="off",
                              output_schema=schema, max_turns=40, turn_timeout=None)
            try:
                await rt.aopen()
                with _request_ctx.chat_scope(None):
                    text = await rt.run(message)
                    measured = _request_ctx.drain_usage()
            finally:
                await rt.aclose()
            if rt.last_error is not None:
                raise AgentRunError(f"codex station run failed: {rt.last_error}") from rt.last_error
            return text, None, measured
        raise AgentRunError(f"Stations run on claude-local, bedrock or codex-local, not {engine!r}.")

    async def bounded():
        from .sandbox.tools import closing
        from .workflows.deadlines import remaining
        async with closing():
            async with asyncio.timeout(remaining(timeout)):
                return await go()

    from . import budgets
    admission = budgets.call(hub_dir, model=model_setting)
    admission.__enter__()          # refused here: nothing ran, nothing recorded
    try:
        ident = Identity.make(subject, surface="workflow") if subject else None
        run = run_settled if engine in ("claude-local", "bedrock") else asyncio.run
        if ident is not None:
            with identity_scope(ident):
                text, structured_out, usage = run(bounded())
        else:
            text, structured_out, usage = run(bounded())
        output = structured_out
        if output is None and schema is not None:
            try:
                output = structured.extract_json(text)
            except structured.ModelOutputError:
                output = None      # the caller reports it as a malformed answer
        status = "ok"
        return {"text": text, "output": output, "model": (usage or {}).get("model") or model_setting,
                "usage": {k: v for k, v in (usage or {}).items() if k != "model"}}
    except TimeoutError as exc:
        raise StationTimeout(f"station {station['name']} ran past its time limit") from exc
    except AgentRunError:
        raise
    except Exception as exc:  # noqa: BLE001 - one failure type for the caller
        raise AgentRunError(f"station {station['name']} failed: {type(exc).__name__}: {exc}") from exc
    finally:
        usage_lib.record(
            hub_dir, hub=hub_dir.name, surface="workflow", kind="station", subject=subject,
            model=(usage or {}).get("model") or model_setting,
            input_tokens=(usage or {}).get("input_tokens"), output_tokens=(usage or {}).get("output_tokens"),
            cost_usd=(usage or {}).get("cost_usd"), status=status,
            duration_ms=int((time.monotonic() - started) * 1000), reservation=budgets.current_id(),
            **usage_lib.usage_details(usage))
        admission.__exit__(None, None, None)
