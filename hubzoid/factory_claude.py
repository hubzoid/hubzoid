"""Claude Agent SDK backend — same hub folder, same loaders, same tools.

When `MODEL=claude-local` is set, `runtime.build(hub_dir)` returns a
`ClaudeRuntime` from this file instead of an `OpenAIAgentsRuntime`. The
point of this module is to keep the user-facing surface (tool names,
schemas, outputs, skills, knowledge) identical between backends — the
only genuine difference is which LLM is deciding.

How identity is preserved:
  * Skills, knowledge, MCP configs    -> same loaders, unchanged.
  * `agents/` folder                  -> split by `handover.classify`: a
    sub-agent on a different model of this engine is a Claude SDK sub-agent
    (`AgentDefinition`, called with the `Agent` tool, answered within the
    turn: background sub-agents are off); the rest load inline as skills via
    `load_skill(<name>)`.
  * Tools (pre-shipped + hub-local)   -> same FunctionTool registry from
    `make_builtin_tools(ctx)` + `tools_local_loader.load_all`. Each
    FunctionTool is wrapped via `_to_claude_tool` and bundled into a
    single in-process MCP server named "hubzoid". The model sees them as
    `mcp__hubzoid__<name>`.

Auth: the Claude Agent SDK shells out to the local `claude` CLI
subprocess, which authenticates via `claude login` (subscription) or
`ANTHROPIC_API_KEY`, in that order. No hubzoid-managed key.

Child environment: the SDK starts the CLI with this process's environment plus
`options.env`. `options.env` blanks the keys no agent child needs (service
secrets, AWS credentials, secret names, restricted-layer keys), so they do not
reach the CLI or the stdio MCP servers it starts. The CLI's own ANTHROPIC_* and
CLAUDE_* keys pass. See `config_secrets.child_env_overrides`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import shutil  # noqa: F401 - kept: callers and tests reach shutil.which through this module
import subprocess
import time
from typing import Any, AsyncIterator

from . import _request_ctx
from . import agent_errors
from . import config_secrets
from . import memory as memlib
from . import reasoning as reasoninglib
from . import run_events
from . import settings as settingslib
from . import tool_events
from .factory import HubContext, _compose_instructions, _load_skills_and_delegates
from .loaders import agents as agents_loader
from .loaders import knowledge as knowledge_loader
from .loaders import mcp as mcp_loader
from .loaders import tools_local as tools_local_loader
from .tools import make_all as make_builtin_tools

log = logging.getLogger("hubzoid.claude")

_MCP_NAMESPACE = "hubzoid"

# The Claude CLI's subagent-spawn tool. Renamed Task -> Agent at CLI v2.1.63;
# the bundled CLI is 2.x. Enabling ONLY this (not the claude_code preset) lets
# the model dispatch our AgentDefinition delegates while Bash/Read/etc. stay
# off — verified live on claude CLI 2.1.198.
SUBAGENT_SPAWN_TOOL = "Agent"


_API_KEY_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
_LOGIN_TTL = 300  # seconds; every child start reads the login
_login_cache: tuple[float, Any] | None = None
_probe_warned = False


def clear_login_cache() -> None:
    global _login_cache, _probe_warned
    _login_cache, _probe_warned = None, False


def login_known() -> bool:
    """The last `claude_login` here had a definite answer (signed in, or the
    CLI saying cleanly that it is not), not a probe that failed or timed out."""
    return bool(_login_cache and time.monotonic() - _login_cache[0] < _LOGIN_TTL)


def api_key_vars() -> list[str]:
    """The Anthropic API-key variables set in this environment (names only)."""
    return [k for k in _API_KEY_VARS if os.environ.get(k)]


def _key_kept(why: str) -> None:
    """Warn once that, with no login read, an inherited key is what the child
    uses. Not for a gateway or CLAUDE_CODE_OAUTH_TOKEN: their keys are decided."""
    global _probe_warned
    keys = api_key_vars()
    if _probe_warned or not keys or os.environ.get("ANTHROPIC_BASE_URL") or os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return
    _probe_warned = True
    log.warning("Could not read the Claude Code login (%s), so %s in the environment will be used.",
                why, " and ".join(keys))


def ignored_key_note(login, *, bedrock: bool = False) -> str:
    """Diagnostics' and doctor's words when a plan login means an inherited key
    is ignored (the rule in `_child_env`), else "". On Bedrock every Anthropic
    credential is ignored."""
    if bedrock:
        found = [k for k in ("CLAUDE_CODE_OAUTH_TOKEN", *_API_KEY_VARS) if os.environ.get(k)]
        return f"On Bedrock, {' and '.join(found)} in the environment {'is' if len(found) == 1 else 'are'} ignored." \
            if found else ""
    keys = api_key_vars()
    if not keys or os.environ.get("ANTHROPIC_BASE_URL") or not (login and login.signed_in) \
            or login.method != "subscription":
        return ""
    if len(keys) > 1:
        return f"{' and '.join(keys)} in the environment are ignored."
    return f"An {keys[0]} in the environment is ignored."


def claude_login():
    """The Claude Code login (`logins.Login`), or None when there is no `claude`:
    none on PATH and none bundled with claude-agent-sdk.
    Reads only loggedIn, authMethod and subscriptionType from `claude auth status`.

    Only a definite answer is kept for a few minutes: signed in, or the CLI
    saying cleanly that it is not. A probe that fails or times out is asked
    again next time. The chat runtime reads the login when it is built, so a
    running hub sees a new login after `hubzoid restart`."""
    global _login_cache
    if _login_cache and time.monotonic() - _login_cache[0] < _LOGIN_TTL:
        return _login_cache[1]
    from .logins import Login, claude_binary, tier

    binary = claude_binary()
    if not binary:
        _key_kept("no `claude` on PATH or in claude-agent-sdk")
        return None
    # The CLI reports `api_key` whenever a key is in its environment and hides the
    # login. Ask without the keys: that is the login the child uses once they are
    # blanked. With a gateway (ANTHROPIC_BASE_URL) the child keeps them, so ask with them.
    key_set = any(os.environ.get(k) for k in _API_KEY_VARS)
    gateway = bool(os.environ.get("ANTHROPIC_BASE_URL"))
    probe_env = {k: v for k, v in os.environ.items() if gateway or k not in _API_KEY_VARS}
    from .telemetry import dependency_env

    probe_env.update(dependency_env())
    login, definite = Login("claude-local", False, api_key_in_env=key_set), False
    why = "`claude auth status` gave no readable answer"
    try:
        result = subprocess.run([binary, "auth", "status", "--json"], capture_output=True, text=True, timeout=10,
                                env=probe_env)
        status = json.loads(result.stdout)
        if isinstance(status, dict) and status.get("loggedIn") is True and result.returncode == 0:
            # claude.ai login, or `claude setup-token` / CLAUDE_CODE_OAUTH_TOKEN
            method = "subscription" if status.get("authMethod") in ("claude.ai", "oauth_token") else "api_key"
            plan = status.get("subscriptionType")
            plan = plan if isinstance(plan, str) and plan else None
            login, definite = Login("claude-local", True, method, plan, tier("claude-local", method, plan),
                                    api_key_in_env=key_set), True
        elif isinstance(status, dict) and status.get("loggedIn") is False:
            definite = True
            if key_set:   # only a key: it is the login, and the child keeps it
                login = Login("claude-local", True, "api_key", None, 0, api_key_in_env=True)
    except subprocess.TimeoutExpired:
        why = "`claude auth status` timed out"
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if definite:
        _login_cache = (time.monotonic(), login)
    else:
        _key_kept(why)
    return login


def claude_options(**kwargs):
    """ClaudeAgentOptions with strict MCP isolation, for EVERY claude-local run.

    `strict_mcp_config` makes the `claude` subprocess use only the MCP servers
    Hubzoid passes (the hub's in-process tools, its configured servers, the
    shared browser, the caller's own Open WebUI connections). Without it the
    subprocess also loads the host account's claude.ai connectors (Gmail, Drive,
    Slack, ...) and any user or project MCP config, and shows them to every chat
    user. An SDK that cannot isolate is refused rather than run without it."""
    import dataclasses

    from claude_agent_sdk import ClaudeAgentOptions

    if "strict_mcp_config" not in {f.name for f in dataclasses.fields(ClaudeAgentOptions)}:
        raise RuntimeError(
            "This claude-agent-sdk cannot isolate MCP servers (no strict_mcp_config), so "
            "claude-local would expose the host account's connectors. Install the "
            "supported version: pip install 'claude-agent-sdk>=0.2.162,<0.3'."
        )
    return ClaudeAgentOptions(**kwargs, strict_mcp_config=True)


class ClaudeRunError(RuntimeError):
    """A one-shot claude-local call that the CLI ended with an error, in the
    CLI's own words ("Invalid API key", "OAuth token has expired", ...).
    ``kind`` is its `agent_errors` class (auth, usage_limit, overloaded, other)
    and ``api_error_status`` the provider's HTTP status when the CLI gave one."""

    def __init__(self, text: str, kind: str = "other", api_error_status: int | None = None):
        super().__init__(text)
        self.kind = kind
        self.error_kind = kind if kind != "other" else None
        self.api_error_status = api_error_status


# AssistantMessage.error (claude-agent-sdk) as an agent_errors class.
_ASSISTANT_ERROR_KINDS = {"authentication_failed": "auth",
                          "rate_limit": "usage_limit", "server_error": "other"}


def _after_failed_result(failed, exc: Exception) -> None:
    """An exception from the reply after (or without) a failed result. With no
    failed result it is raised as it is. After one, the SDK's own error for
    that result (ProcessError, ResultError) gives way to ours, which has the
    CLI's words; anything else is raised as ours, with it as the cause."""
    if failed is None:
        raise exc
    from claude_agent_sdk import ProcessError

    if isinstance(exc, ProcessError):
        return
    log.warning("Claude Code failed again while ending a failed run (%s)", type(exc).__name__)
    raise failed from exc


def _run_error(result, assistant_error: str | None, assistant_text: str) -> ClaudeRunError:
    """The error for a ResultMessage with ``is_error``: the CLI's own words (its
    result, else its first error, else the text of the failed assistant
    message), never the bare subtype ("success" for a rejected key)."""
    from . import agent_errors

    errors = getattr(result, "errors", None) or []
    text = (str(getattr(result, "result", None) or "").strip()
            or (str(errors[0]).strip() if errors else "") or assistant_text.strip())
    status = getattr(result, "api_error_status", None)
    status = status if isinstance(status, int) else None
    if not text:
        subtype = getattr(result, "subtype", None)
        text = ("Claude Code ended the run with an error" if subtype in (None, "", "success")
                else f"Claude Code ended the run with {subtype}")
    # A known HTTP status says most (529 is "overloaded" even when the
    # assistant message says server_error); then the assistant's own class;
    # then the words.
    kind = agent_errors.classify("", status=status) if status is not None else agent_errors.OTHER
    if kind not in agent_errors.PLAIN:
        kind = _ASSISTANT_ERROR_KINDS.get(assistant_error or "") or agent_errors.classify(text, status=status)
    return ClaudeRunError(text[:500], kind if kind in agent_errors.PLAIN else "other", status)


class PrivateMcpConfig:
    """Keep secret-bearing MCP configuration off the `claude` command line.

    The SDK passes `mcp_servers` to the CLI as a JSON argument, which any local
    account can read in the process list, so each person's connector token and
    each server's headers and env would be visible there. External servers
    (the hub's `.mcp.json`, the shared browser, the caller's own Open WebUI
    connections) are written instead to a new 0600 file for this one run and
    passed with the SDK's supported `extra_args` as a second `--mcp-config`,
    which the CLI merges with the first. Only the in-process Hubzoid server stays
    in the argument; it carries no secrets. Strict isolation is unchanged. The
    file is removed by `close()`, which callers run in `finally` so success,
    failure and cancellation all clean up.

    This protects against other OS accounts, not against root or other
    processes running as the same account, which can read the file while it
    exists and the connector's own traffic.
    """

    def __init__(self, options):
        import dataclasses
        import os
        import tempfile

        self.options, self.path = options, None
        servers = getattr(options, "mcp_servers", None)
        servers = servers if isinstance(servers, dict) else {}
        external = {n: c for n, c in servers.items()
                    if not (isinstance(c, dict) and c.get("type") == "sdk")}
        if not external:
            return
        fd, self.path = tempfile.mkstemp(prefix="hubzoid-mcp-", suffix=".json")  # 0600
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"mcpServers": external}, f)
        except BaseException:
            self.close()
            raise
        self.options = dataclasses.replace(
            options,
            mcp_servers={n: c for n, c in servers.items() if n not in external},
            extra_args={**(options.extra_args or {}), "mcp-config": self.path},
        )

    def close(self) -> None:
        import contextlib
        import os

        if self.path:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self.path)
            self.path = None

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def tool_free_options(system: str, model_pin: str | None = None, model: str | None = None,
                      effort: str | None = None):
    """One plain model turn: no tools, no MCP servers, no settings, one turn.
    Used by `hub.call_llm` on claude-local and the eval judge. `model` is the
    call's own model setting, which decides whether an inherited key is blanked.
    `effort` becomes Claude's effort setting plus a thinking budget for older
    models, as REASONING_EFFORT does for agent turns."""
    opts: dict[str, Any] = dict(
        system_prompt=system, tools=[], allowed_tools=[], mcp_servers={},
        setting_sources=[], max_turns=1,
    )
    budget = reasoninglib.claude_thinking_budget(effort)
    if budget is not None:
        opts["max_thinking_tokens"] = budget
    if effort:
        opts["effort"] = effort
    if model_pin is not None:
        opts["model"] = model_pin
    child_env = _child_env(model)
    _pin_effort(child_env, effort)
    if child_env:
        opts["env"] = child_env
    return claude_options(**opts)


def _pin_effort(child_env: dict[str, str], effort: str | None) -> None:
    """With a hub-chosen effort, set CLAUDE_CODE_EFFORT_LEVEL to it too: the CLI
    ranks an inherited one above --effort, so a host's `max` would otherwise
    override a call's `low`. Unset, whatever the host has is left alone."""
    if effort:
        child_env["CLAUDE_CODE_EFFORT_LEVEL"] = effort


_billing_logged = False


def _child_env(model: str | None = None) -> dict[str, str]:
    """The claude child's environment overrides. An explicit
    HUBZOID_MCP_TIMEOUT (seconds) becomes the CLI's MCP_TOOL_TIMEOUT
    (milliseconds) unless that is set; unset, the CLI keeps its own default.

    On claude-local with a subscription login (or CLAUDE_CODE_OAUTH_TOKEN), an
    inherited ANTHROPIC_API_KEY / ANTHROPIC_AUTH_TOKEN is blanked so the CLI
    never bills the API silently. To use a key on purpose, set MODEL=anthropic/<model>.
    With ANTHROPIC_BASE_URL set (a deliberate gateway), the keys are left alone."""
    global _billing_logged
    from . import bedrock

    raw = (model or os.environ.get("MODEL") or "claude-local").strip()
    if bedrock.is_bedrock(raw):
        # AWS only: the AWS credentials are kept, the subscription token, its
        # backups and any key are blanked, and no login is probed.
        out = config_secrets.child_env_overrides(os.environ, bedrock=True)
        out.update(bedrock.child_env(raw))
    else:
        # A subscription call on a hub whose own model is bedrock/...: the call
        # names the subscription on purpose, so nothing of Bedrock reaches it,
        # even a CLAUDE_CODE_USE_BEDROCK set by hand. Without that hub model, a
        # hand-set flag is the older manual Bedrock setup and is kept as before.
        mixed = raw.lower().startswith("claude-local") and bedrock.is_bedrock(os.environ.get("MODEL"))
        out = config_secrets.child_env_overrides(os.environ, bedrock=False if mixed else None)
        if mixed:
            out.update({k: "" for k in ("CLAUDE_CODE_USE_BEDROCK", "AWS_BEARER_TOKEN_BEDROCK")
                        if os.environ.get(k)})
        if mixed or not config_secrets._truthy(os.environ.get("CLAUDE_CODE_USE_BEDROCK")):
            out.update(bedrock.subscription_scrub())
    model = raw.lower()
    if model.startswith("claude-local") and not os.environ.get("ANTHROPIC_BASE_URL"):
        reason = "CLAUDE_CODE_OAUTH_TOKEN" if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") else None
        if reason is None:
            login = claude_login()
            reason = "the claude login" if login and login.signed_in and login.method == "subscription" else None
        if reason is None and mixed:
            raise RuntimeError(
                f"{raw} runs on the Claude subscription, and this hub has no CLAUDE_CODE_OAUTH_TOKEN or "
                "`claude` login. Add the token to the hub's .env, or use bedrock/<tier> for this task.")
        if reason:
            keys = [k for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN") if os.environ.get(k)]
            out["ANTHROPIC_API_KEY"] = out["ANTHROPIC_AUTH_TOKEN"] = ""
            if keys and not _billing_logged:
                _billing_logged = True
                log.warning("Using the Claude subscription (%s); ignoring %s", reason, " and ".join(keys))
    if os.environ.get("HUBZOID_MCP_TIMEOUT", "").strip() and not os.environ.get("MCP_TOOL_TIMEOUT"):
        from .loaders.mcp import call_timeout

        out["MCP_TOOL_TIMEOUT"] = str(int(call_timeout() * 1000))
    # Hubzoid's usage counts off: Claude Code's own telemetry off too.
    from .telemetry import dependency_env

    out.update(dependency_env())
    return out


# ---------------------------------------------------------------------------
# Tool adapter: openai-agents FunctionTool -> claude-agent-sdk @tool
# ---------------------------------------------------------------------------
def _to_claude_tool(ft):
    """Wrap a single FunctionTool as a Claude SDK in-process tool.

    The FunctionTool exposes four runtime-neutral fields:
      - name                 -> Claude tool name
      - description          -> Claude tool description
      - params_json_schema   -> Claude tool input schema (raw JSON Schema)
      - on_invoke_tool(ctx, json_args_str) -> the actual work

    Hubzoid's tools close over their HubContext at construction time and do
    not consult the run-context at call time. BUT the openai-agents
    FunctionTool dispatcher and error-reporter chain reach for
    ``ctx.run_config.trace_include_sensitive_data`` even on the happy path
    in some code paths. Passing ``None`` crashes inner errors with
    ``'NoneType' object has no attribute 'run_config'``.

    We construct a minimal valid ToolContext per call: real tool_name,
    a generated tool_call_id, the raw args JSON, and ``run_config=None``
    (which the dispatcher handles gracefully — only a missing attribute
    is the problem).
    """
    from agents import RunConfig
    from agents.tool_context import ToolContext
    from claude_agent_sdk import tool
    import uuid

    name = ft.name
    description = ft.description or f"Tool: {name}"
    schema = ft.params_json_schema or {"type": "object", "properties": {}}

    @tool(name, description, schema)
    async def _wrapper(args: dict[str, Any]) -> dict[str, Any]:
        args_json = json.dumps(args or {})
        ctx = ToolContext(
            context=None,
            tool_name=name,
            tool_call_id=f"hubzoid-{uuid.uuid4().hex[:12]}",
            tool_arguments=args_json,
            run_config=RunConfig(),
        )
        try:
            result = await ft.on_invoke_tool(ctx, args_json)
        except Exception as exc:  # noqa: BLE001
            log.exception("tool %s failed", name)
            text = f"[tool {name} error: {type(exc).__name__}: {exc}]"
        else:
            text = result if isinstance(result, str) else json.dumps(result, default=str)
        return {"content": [{"type": "text", "text": text}]}

    return _wrapper


def _build_mcp_server(registry: dict):
    """Bundle the FunctionTool registry into a single in-process MCP server."""
    from claude_agent_sdk import create_sdk_mcp_server

    tools = [_to_claude_tool(ft) for ft in registry.values()]
    return create_sdk_mcp_server(name=_MCP_NAMESPACE, version="0.1.0", tools=tools)


def _identity_preamble() -> str:
    """A short note prepended to the USER turn naming the real end user.

    `claude -p` authenticates via the box's local subscription account, so with
    no other identity signal the model assumes it *is* that account holder and
    answers "who am I" with the Claude login rather than the Open WebUI user.
    Hubzoid already resolves the true caller into `current_identity()`; we
    surface it here. Deliberately injected into the user turn (not the system
    prompt) so the cached system-prompt prefix stays byte-identical across users
    and prompt caching still hits.
    """
    from .access.identity import current_identity

    ident = current_identity()
    if ident.is_anonymous:
        return (
            "[Session context] This is an automated run with no interactive end "
            "user (scheduled task or CLI). Do not attribute an identity to the "
            "request.\n\n"
        )
    groups = ", ".join(sorted(ident.groups)) or "none"
    return (
        "[Session context] You are serving one end user through "
        f"{ident.surface}. The current user is {ident.user} (groups: {groups}). "
        "This is the real person you are helping. The operating-system account "
        "and Claude subscription this process runs under are infrastructure, not "
        "the user, never present yourself as, or answer 'who am I' with, that "
        "account. Use the identity above for any identity-scoped decision.\n\n"
    )


def _allowed_tool_names(registry: dict, mcp_specs: dict[str, dict]) -> list[str]:
    """Build the `allowed_tools` whitelist Claude sees.

    Includes:
      - mcp__hubzoid__<name> for every wrapped FunctionTool
      - mcp__<server>__* for every external MCP server (let the SDK expand)

    No 'Agent' entry. Hubzoid no longer wires Claude SDK sub-agents — the
    `agents/` folder is promoted to skills, which the main agent loads
    inline via `load_skill`.
    """
    out = [f"mcp__{_MCP_NAMESPACE}__{name}" for name in registry]
    for server in mcp_specs:
        out.append(f"mcp__{server}__*")
    return out


# ---------------------------------------------------------------------------
# Public entry: build a ClaudeRuntime for the hub.
# ---------------------------------------------------------------------------
def _budget_caps(options):
    """The hub's usage limits as the Claude Agent SDK's own caps for this run
    (`max_turns`, `max_budget_usd`), when budgets.yaml sets them."""
    import dataclasses

    from . import budgets

    ticket = budgets.current()
    if ticket is None or (ticket.max_turns is None and ticket.max_budget_usd is None):
        return options
    changes = {}
    if ticket.max_turns is not None:
        changes["max_turns"] = min(options.max_turns or ticket.max_turns, ticket.max_turns)
    if ticket.max_budget_usd is not None:
        current = getattr(options, "max_budget_usd", None)
        changes["max_budget_usd"] = min(current, ticket.max_budget_usd) if current else ticket.max_budget_usd
    return dataclasses.replace(options, **changes)


def build_claude_runtime(hub_dir: Path, *, extra_tools: dict | None = None,
                         max_turns: int | None = None,
                         model_override: str | None = None) -> "ClaudeRuntime":
    try:
        import claude_agent_sdk  # noqa: F401
    except ImportError as exc:
        raise RuntimeError(
            "MODEL=claude-local requires the claude-agent-sdk package, which is\n"
            "bundled with hubzoid. Reinstall to repair:\n"
            "    pip install --force-reinstall hubzoid"
        ) from exc

    hub_dir = Path(hub_dir).resolve()
    if not hub_dir.is_dir():
        raise FileNotFoundError(f"hub directory not found: {hub_dir}")

    settings = settingslib.load(hub_dir)
    session_id = memlib.make_session_id()
    output_dir = memlib.session_output_dir(hub_dir, session_id)

    # Resolve the hub model first — it decides which sub-agents are delegates.
    # A caller-supplied override (a scheduled task's `model:`) wins over both
    # .env MODEL and AGENTS.md `model:`, and sets the model pin the main agent
    # actually runs on.
    main_spec = agents_loader.load_main(hub_dir)
    hub_model = (model_override or "").strip() or settings.model or main_spec.spec.model or "claude-local"
    skills, delegate_agents = _load_skills_and_delegates(hub_dir, hub_model)
    from .factory import _with_core_skills
    skills = _with_core_skills(skills)     # chat runtime gets core skills
    knowledge = knowledge_loader.load_all(hub_dir)
    log.info(
        "hub %s (%s): %d skill(s), %d delegate(s), %d knowledge doc(s)",
        hub_dir.name, "bedrock" if hub_model.lower().startswith("bedrock/") else "claude-local",
        len(skills), len(delegate_agents), len(knowledge),
    )

    ctx = HubContext(
        hub_dir=hub_dir,
        output_dir=output_dir,
        session_id=session_id,
        settings=settings,
        skills=skills,
        knowledge=knowledge,
        delegates=delegate_agents,
    )

    # Per-user connections gate (Composio-backed), same as the OpenAI path.
    # Inert unless the hub set CONNECTIONS. Tools reach it via ctx.connections.
    from . import connections as connlib
    connlib.attach(ctx)

    # Same registry as the OpenAI path. Built-ins + hub-local; local shadows
    # built-ins on name conflicts; caller-injected extras (scheduled-task
    # internals) win over both.
    builtin = make_builtin_tools(ctx)
    local = tools_local_loader.load_all(hub_dir)
    overlap = set(builtin) & set(local)
    if overlap:
        log.info("hub-local tools override built-ins: %s", sorted(overlap))
    registry: dict = {**builtin, **local, **(extra_tools or {})}

    # Gate access-controlled tools from <hub>/restricted/ (same shared registry
    # as the OpenAI path). The deny check runs at on_invoke, which the Claude
    # adapter calls, so it holds here too. No-op when there is no restricted/.
    from . import access
    from .apps import cards
    registry = cards.wrap(hub_dir, access.apply(hub_dir, registry))
    from .factory import _add_curator_tool, _add_jev_tool
    _add_curator_tool(ctx, registry, access)
    _add_jev_tool(ctx, registry, access)
    from . import hitl, tool_fakes
    # evals: fake tool results (and stand-ins for faked tools not connected yet), inert otherwise
    registry = tool_fakes.wrap_registry(registry, stand_ins=True)
    # Approval rules apply before a fake; the tools they add (ask_question) are faked too.
    registry = tool_fakes.wrap_added(registry, hitl.equip(hub_dir, registry))

    # MCP: external servers from the hub's connectors/.mcp.json PLUS the
    # auto-injected shared browser (HUBZOID_BROWSER). load_all_claude translates
    # the neutral specs into the Claude SDK's {type, url|command, ...} shape.
    # Our in-process hubzoid server (the FunctionTool registry) is added on top.
    external_mcp = mcp_loader.load_all_claude(hub_dir)
    # The same configuration the CLI runs, for the servers' read-only hints.
    raw_mcp = {k: v for k, v in mcp_loader.load_all_raw(hub_dir).items() if k in external_mcp}
    hubzoid_mcp = _build_mcp_server(registry)
    mcp_servers = {**external_mcp, _MCP_NAMESPACE: hubzoid_mcp}

    main_name = main_spec.spec.name
    main_instructions = _compose_instructions(main_spec.instructions, ctx, backend="claude-local")

    allowed = _allowed_tool_names(registry, mcp_specs=external_mcp)
    # Pin from the SAME resolved model used for delegate classification (honors
    # AGENTS.md `model:` frontmatter, not just .env MODEL) so the tier we
    # classify against is the tier the main agent actually runs on.
    from . import bedrock as bedrocklib

    on_bedrock = bedrocklib.is_bedrock(hub_model)
    model_pin = _validate_model_pin(_parse_model_pin(hub_model), hub=hub_dir.name, bedrock=on_bedrock)

    # Delegates: sub-agents whose model differs from the hub. Each becomes a
    # native Claude subagent on its own tier, dispatched via the Agent tool.
    # We enable ONLY the Agent tool (not the claude_code preset), so Bash/Read/
    # etc. stay disabled — the tools=[] safety gate is otherwise intact.
    from . import handover
    from claude_agent_sdk import AgentDefinition

    reg_names = list(registry.keys())
    agent_defs: dict[str, Any] = {}
    for loaded in delegate_agents:
        scoped = handover.scoped_tool_names(loaded.spec.tools, reg_names)
        agent_defs[loaded.spec.name] = AgentDefinition(
            description=loaded.spec.description,
            prompt=loaded.instructions,
            model=handover.resolve_tier(handover.follow(loaded.spec.model, hub_model)),
            tools=[f"mcp__{_MCP_NAMESPACE}__{n}" for n in scoped],
        )

    base_tools: list[str] = []
    if agent_defs:
        base_tools = [SUBAGENT_SPAWN_TOOL]
        allowed = [*allowed, SUBAGENT_SPAWN_TOOL]

    # We deliberately do NOT pass setting_sources — hubzoid is the source of
    # truth for what a hub means. Filesystem auto-discovery from .claude/
    # is disabled to keep parity with the OpenAI backend.
    #
    # `tools=[]` disables every SDK built-in (Bash, Read, Edit, Write, Task,
    # WebFetch, Grep, Glob, ...). Without this, the SDK falls back to its
    # `claude_code` preset and the agent has the FULL Claude Code tool
    # surface, which (a) breaks parity with the OpenAI backend that has
    # none of those, and (b) is the bug behind the rabbit hole where the
    # agent escapes `read_upload` and tries to Bash/Read uploaded files
    # on hallucinated paths under ~/.claude/projects/. `allowed_tools`
    # is NOT a restriction list — it only controls permission prompting;
    # `tools` is the gate. See test_factory_claude_tool_gating.py.
    opts_kwargs: dict[str, Any] = dict(
        system_prompt=main_instructions,
        tools=base_tools,
        allowed_tools=allowed,
        mcp_servers=mcp_servers,
        setting_sources=[],  # explicit: no Claude Code config discovery
        include_partial_messages=True,  # token-level deltas via StreamEvent
    )
    child_env = _child_env(hub_model)
    _pin_effort(child_env, settings.reasoning_effort)
    if agent_defs:
        # A delegate answers within the turn, as on the other backends.
        child_env["CLAUDE_CODE_DISABLE_BACKGROUND_TASKS"] = "1"
    if child_env:
        opts_kwargs["env"] = child_env
    if agent_defs:
        opts_kwargs["agents"] = agent_defs
    if model_pin is not None:
        opts_kwargs["model"] = model_pin
    if max_turns is not None:
        opts_kwargs["max_turns"] = max_turns
    # REASONING_EFFORT (how much) + SHOW_THINKING (how much to surface) ->
    # Claude's effort setting plus the thinking config. `display="summarized"`
    # is what makes the reasoning text streamable; without it Opus 4.7+ returns
    # signature-only thinking and the panel stays empty. See hubzoid.reasoning.
    if settings.reasoning_effort:
        opts_kwargs["effort"] = settings.reasoning_effort
    thinking_mode = settings.thinking_mode  # off | indicator | full
    thinking_cfg = reasoninglib.claude_thinking_config(
        settings.reasoning_effort, thinking_mode
    )
    if thinking_cfg is not None:
        opts_kwargs["thinking"] = thinking_cfg
    else:
        # mode 'off': keep the legacy budget-only knob if an effort is set.
        budget = reasoninglib.claude_thinking_budget(settings.reasoning_effort)
        if budget is not None:
            opts_kwargs["max_thinking_tokens"] = budget
    try:
        options = claude_options(**opts_kwargs)
    except TypeError:
        # Older claude-agent-sdk without these fields — drop rather than die.
        opts_kwargs.pop("max_turns", None)
        opts_kwargs.pop("max_thinking_tokens", None)
        opts_kwargs.pop("thinking", None)
        opts_kwargs.pop("effort", None)
        # If the SDK is too old for `agents`, delegates can't be dispatched.
        # Revert the spawn-tool gate too, so we never leave the Agent tool
        # enabled with no AgentDefinitions behind it (which would let the model
        # spawn a default subagent with the full Claude Code tool surface).
        if opts_kwargs.pop("agents", None) is not None:
            opts_kwargs["tools"] = []
            opts_kwargs["allowed_tools"] = [
                t for t in opts_kwargs.get("allowed_tools", [])
                if t != SUBAGENT_SPAWN_TOOL
            ]
        options = claude_options(**opts_kwargs)

    # Approvals for MCP tools Claude calls itself (hub tools are wrapped above).
    import dataclasses

    from claude_agent_sdk import HookMatcher

    from .hitl import gate as hitl_gate
    hooks = dict(getattr(options, "hooks", None) or {})
    hooks["PreToolUse"] = [*hooks.get("PreToolUse", []),
                           HookMatcher(hooks=[hitl_gate.claude_hook(hub_dir, _MCP_NAMESPACE,
                                                                    read_only=_read_only_hints(raw_mcp))])]
    options = dataclasses.replace(options, hooks=hooks)

    # When HUBZOID_OTEL_NORMALIZE is on, point the subprocess at the bridge's
    # own loopback intercept (it renames token attrs -> gen_ai.usage.* so
    # Langfuse computes cost, then forwards). Off -> straight to the backend.
    from . import otel as otellib
    otel_endpoint = otellib.claude_export_endpoint(
        otel_endpoint=settings.otel_endpoint,
        normalize=settings.otel_normalize,
        bridge_port=settings.bridge_port,
    )

    return ClaudeRuntime(
        name=main_name, options=options, thinking_mode=thinking_mode,
        tool_mode=settings.show_tools,
        hub=hub_dir.name, otel_endpoint=otel_endpoint, hub_dir=hub_dir,
        vision=(settings.vision_enabled, settings.vision_max_edge,
                settings.vision_max_images),
        registry=registry, model_setting=hub_model,
    )


def _read_only_hints(specs: dict):
    """``(server, tool) -> readOnlyHint`` for the hub's own MCP servers, which
    the Claude CLI connects itself. Each server is listed once, with the same
    client the other runtimes use, so ``ask: writes`` lets a read-only tool run
    without asking on Claude too. A server that can't be listed gives no hints
    (every tool counts as a write, as before)."""
    import asyncio

    cache: dict[str, dict] = {}
    locks: dict[str, asyncio.Lock] = {}

    async def listed(server_key: str) -> dict:
        from .factory import load_mcp_servers
        from .factory_codex import _read_only_tools

        spec = specs.get(server_key)
        if spec is None:
            return {}
        servers = load_mcp_servers({server_key: spec})
        if not servers:
            return {}
        try:
            async with servers[0] as server:
                return await _read_only_tools(server)
        except Exception:  # noqa: BLE001
            log.warning("MCP server %r: could not read its read-only hints", server_key)
            return {}

    async def hint(server_key: str, tool: str):
        if server_key not in cache:
            async with locks.setdefault(server_key, asyncio.Lock()):
                if server_key not in cache:
                    cache[server_key] = await listed(server_key)
        return cache[server_key].get(tool)

    return hint


def _answering_model(message, answered_by: str | None = None) -> str | None:
    """The model that answered. The CLI's `model_usage` also lists its own
    background calls (a small Haiku request on every turn), often first, so its
    first key is not the chat's model. Prefer the model on the turn's own
    assistant messages; else the entry that cost the most."""
    if answered_by:
        return answered_by
    model_usage = getattr(message, "model_usage", None) or {}
    if not isinstance(model_usage, dict) or not model_usage:
        return None

    def weight(item):
        v = item[1] if isinstance(item[1], dict) else {}
        return (float(v.get("costUSD") or 0), int(v.get("outputTokens") or 0))

    return max(model_usage.items(), key=weight)[0]


def claude_usage(message, answered_by: str | None = None, model_setting: str | None = None) -> dict:
    """One conversion of the CLI's final `ResultMessage` into a usage row, for
    chat, `hub.call_llm` and stations alike.

    `ResultMessage.usage` is an Anthropic usage mapping (input_tokens,
    output_tokens, cache_*). Cache tokens are reported separately from
    input_tokens and summed in here. `total_cost_usd` is None on the
    subscription (claude-local) and the CLI's own dollar figure with an API key
    or on Bedrock. On Bedrock the row names the provider (`bedrock/<model>`) and
    keeps a missing cost unknown: it is never repriced at one model's rate,
    because a turn also holds background and delegate calls."""
    usage = getattr(message, "usage", None) or {}
    get = usage.get if isinstance(usage, dict) else (lambda k, d=0: getattr(usage, k, d))
    inp = (int(get("input_tokens", 0) or 0)
           + int(get("cache_read_input_tokens", 0) or 0)
           + int(get("cache_creation_input_tokens", 0) or 0))
    out = int(get("output_tokens", 0) or 0)
    model = _answering_model(message, answered_by)
    if (model_setting or "").strip().lower().startswith("bedrock/"):
        from . import bedrock

        model = bedrock.PREFIX + bedrock.inner(model or model_setting or "")
    return {"input_tokens": inp, "output_tokens": out, "total_tokens": inp + out,
            "cost_usd": getattr(message, "total_cost_usd", None), "model": model,
            "num_turns": getattr(message, "num_turns", None),
            # Parts of input_tokens above. Claude reports no reasoning split:
            # thinking is inside output_tokens.
            "cache_read_tokens": int(get("cache_read_input_tokens", 0) or 0),
            "cache_write_tokens": int(get("cache_creation_input_tokens", 0) or 0)}


# (ResultMessage.usage key, model_usage key, weight relative to an input token)
# for estimating a turn's share of a session total when its start is unknown.
_UNSET = object()

_TOKEN_KINDS = (
    ("input_tokens", "inputTokens", 1.0),
    ("output_tokens", "outputTokens", 5.0),
    ("cache_creation_input_tokens", "cacheCreationInputTokens", 1.25),
    ("cache_read_input_tokens", "cacheReadInputTokens", 0.1),
)


def _resume_prior(options) -> float | None:
    """The bound session's running cost before this turn, when this query
    resumes the chat run's bound session and the cost is known."""
    slot = _request_ctx.native_session()
    resume = getattr(options, "resume", None)
    if slot is None or not resume or resume != getattr(slot, "resume_id", None):
        return None
    return getattr(slot, "resume_cost", None)


def _turn_cost(message, prior: float | None, resumed: bool, answered_by: str | None = None) -> float | None:
    """This turn's own cost. A query that resumes a session gets the whole
    session's ``total_cost_usd`` (and ``model_usage``) back from Claude Code,
    while ``usage`` holds only this turn (seen with SDK 0.2.159 and 0.2.178:
    the CLI restores the session's cost on resume). The turn then costs the
    total less ``prior``, the session's total after the last turn. Without a
    usable ``prior`` (a binding from before op_0082, or a start above the
    total) the total is shared out by the answering model's token counts, an
    estimate. A result the failover wrapper already combined carries its own
    cost (``_hubzoid_turn_cost``)."""
    own = getattr(message, "_hubzoid_turn_cost", _UNSET)
    if own is not _UNSET:
        return own
    total = getattr(message, "total_cost_usd", None)
    if total is None or not resumed:
        return total
    if prior is not None and total >= prior:
        return total - prior
    model_usage = getattr(message, "model_usage", None) or {}
    usage = getattr(message, "usage", None) or {}
    if not isinstance(model_usage, dict) or not isinstance(usage, dict):
        return total
    model = answered_by if answered_by in model_usage else _answering_model(message)
    entry = model_usage.get(model) if model else None
    if not isinstance(entry, dict):
        return total
    turn_w = sum(int(usage.get(k) or 0) * w for k, _, w in _TOKEN_KINDS)
    seen_w = sum(int(entry.get(k) or 0) * w for _, k, w in _TOKEN_KINDS)
    return total * min(1.0, turn_w / seen_w) if seen_w > 0 else total


def _native_total(message) -> float | None:
    """The session total Claude Code reported for the run's last query: the
    start of the next resumed turn. A failover-combined result keeps it apart
    from the turn's combined cost."""
    return getattr(message, "_hubzoid_native_total", getattr(message, "total_cost_usd", None))


def _record_claude_usage(message, answered_by: str | None = None, prior: float | None = None,
                         resumed: bool = False, *, model_setting: str | None = None) -> None:
    """Surface the Claude SDK's final usage/cost for the usage envelope + OTel.
    Best-effort: a shape change in the SDK must never break the stream.
    ``resumed`` and ``prior``: the query resumed a session whose running cost
    was ``prior``, so the row keeps only this turn's own cost (see ``_turn_cost``)."""
    try:
        row = claude_usage(message, answered_by, model_setting)
        row["cost_usd"] = _turn_cost(message, prior, resumed, answered_by)
        row["status"] = "error" if getattr(message, "is_error", False) else "ok"
        _request_ctx.record_usage(row)
    except Exception as exc:  # noqa: BLE001 — telemetry must never break chat
        log.debug("claude usage capture skipped: %s", exc)


def turn_model(chosen: str, model_setting: str) -> str:
    """A chat catalog model as the CLI's ``--model``. ``claude-local/<x>`` and
    ``bedrock/<x>`` lose Hubzoid's prefix. A model on another provider than this
    runtime's is refused: switching provider within a conversation is not supported."""
    from . import bedrock

    from .runtime import _apply_model_override, classify

    on_bedrock = model_setting.strip().lower().startswith("bedrock/")
    resolved = _apply_model_override(model_setting, chosen)[0]
    eff = classify(resolved)
    if eff.engine != "claude" or eff.provider != ("bedrock" if on_bedrock else "subscription"):
        where = "Bedrock" if eff.provider == "bedrock" else "the Claude subscription" \
            if eff.provider == "subscription" else "another engine"
        raise RuntimeError(
            f"The model {chosen!r} runs on {where}, and this agent runs on "
            f"{'Claude on Bedrock' if on_bedrock else 'the Claude subscription'}. "
            "Choose another model, or ask an administrator to fix the chat model list.")
    return bedrock.cli_model(resolved) if on_bedrock else (_parse_model_pin(resolved) or chosen)


_CLAUDE_LOCAL_DEFAULT = "sonnet"


def _parse_model_pin(model_setting: str | None) -> str | None:
    """Extract the model suffix from `MODEL=claude-local[/<pin>]`.

    Bare `claude-local` (no suffix) defaults to **Sonnet 4.x**. We
    originally defaulted to Haiku for low TTFT, but Haiku tends to ask
    the user to choose between options instead of executing documented
    workflows — reproducibly broke a production hub's QA pipeline that the
    prs-agent Claude Code session handled cleanly on Sonnet. Sonnet's
    decisiveness on routing rules matters more than Haiku's latency for
    agentic hubs. Operators who specifically want Haiku speed opt in
    explicitly via `claude-local/haiku`.

    Returns None when MODEL isn't set or isn't a claude-local variant.
    Examples:
      claude-local                -> "sonnet"            (default)
      claude-local/sonnet         -> "sonnet"            (explicit, same effect)
      claude-local/haiku          -> "haiku"             (opt in for low TTFT)
      claude-local/opus           -> "opus"
      claude-local/claude-opus-4-7 -> "claude-opus-4-7"  (full ids pass through)
    """
    if not model_setting:
        return None
    stripped = model_setting.strip()
    if stripped == "claude-local":
        return _CLAUDE_LOCAL_DEFAULT
    if "/" not in stripped:
        return None
    suffix = stripped.split("/", 1)[1].strip()
    return suffix or None


def _validate_model_pin(pin: str | None, *, hub: str, bedrock: bool = False) -> str | None:
    """Guard an unattended run against a typo'd model pin.

    A recognized pin is a bare Claude tier (``opus``/``sonnet``/``haiku``) or a
    full ``claude-*`` id. An unrecognized pin (e.g. a scheduled task's
    ``model: claude-local/opus-typo``) would be handed to the ``claude`` CLI,
    which either rejects it — burning the run's consecutive-error budget over a
    few wasted rounds — or silently falls back to its own default and runs the
    job on the wrong tier with no signal. Neither is acceptable for an
    unattended job, so warn loudly and fall back to the known-good default tier
    for this build. Returns the pin unchanged when it is recognized (or None).
    """
    if pin is None:
        return None
    from .runtime import _CLAUDE_TIERS  # local import: avoids a runtime<->factory cycle
    low = pin.strip().lower()
    if low in _CLAUDE_TIERS or low.startswith("claude-"):
        return pin
    if bedrock:
        from . import bedrock as bedrocklib

        if bedrocklib.valid_pin(pin):
            return pin
    log.warning(
        "hub %s: unrecognized model pin %r — expected a Claude tier (%s) or a "
        "claude-* id. Falling back to the default tier %r for this run.",
        hub, pin, ", ".join(sorted(_CLAUDE_TIERS)), _CLAUDE_LOCAL_DEFAULT,
    )
    return _CLAUDE_LOCAL_DEFAULT


# ---------------------------------------------------------------------------
# Runtime implementation.
# ---------------------------------------------------------------------------
class _ThinkStream:
    """Wrap interleaved thinking/answer text into Open WebUI `<think>` blocks.

    Open WebUI renders any text between `<think>` and `</think>` as a collapsible
    "Thinking…" panel with a live timer. We open the block on the first thinking
    delta and close it as soon as visible output (answer text or a tool line)
    arrives, so the dead reasoning gap shows activity.

    mode:
      - 'full'      -> stream the model's summarized reasoning text verbatim,
                       one panel per reasoning burst.
      - 'indicator' -> no reasoning content is exposed. The first burst,
                       before anything is shown, is an empty block: the chat
                       app's own "Thinking…" line and timer, then "Thought
                       for N seconds". A later burst (between tool rounds)
                       is the status line `tool_events.THINKING` instead, so
                       tool rows are not broken up by empty panels.
    """

    def __init__(self, mode: str):
        self.mode = mode  # 'indicator' | 'full' (never 'off' — no deltas then)
        self._open = False
        self._shown_any = False
        self._status_on = False

    def thinking(self, text: str) -> str:
        if self.mode == "indicator" and self._shown_any:
            if self._status_on:
                return ""
            self._status_on = True
            return tool_events.Status(tool_events.THINKING)
        out = ""
        if not self._open:
            out += "<think>\n"
            self._open = True
        if self.mode == "full":
            out += text
        return out

    def visible(self, text: str) -> str:
        """Return `text` for display, closing any open thinking block first."""
        self._shown_any = True
        self._status_on = False
        return self.close() + text

    def close(self) -> str:
        if self._open:
            self._open = False
            return "\n</think>\n"
        return ""


class _StderrTail:
    """The last lines the `claude` CLI wrote to stderr during one turn.

    A run that fails before the CLI reports a result ends in a bare
    `ProcessError` ("exit code 1"), and its cause (a usage limit, say) is only in
    the CLI's stderr. The SDK pipes stderr only to a registered callback, so the
    lines are also logged, where the inherited stderr used to show them."""

    def __init__(self, keep: int = 40):
        import collections

        self._lines: collections.deque[str] = collections.deque(maxlen=keep)

    def __call__(self, line: str) -> None:
        from .claude_credentials import redact

        line = redact((line or "").rstrip())
        if line:
            self._lines.append(line)
            log.info("claude cli: %s", line)

    def attach(self, options):
        """`options` with this callback, unless it already has one (or is not
        the SDK's options dataclass)."""
        import dataclasses

        if (not dataclasses.is_dataclass(options) or getattr(options, "stderr", None) is not None
                or "stderr" not in {f.name for f in dataclasses.fields(options)}):
            return options
        return dataclasses.replace(options, stderr=self)

    def text(self) -> str:
        return "\n".join(self._lines)


def _guarded(options, guard):
    """A PreToolUse hook that refuses a tool step once the chat run was stopped
    or lost its branch lease (``SessionSlot.guard``)."""
    import asyncio
    import dataclasses

    from claude_agent_sdk import HookMatcher

    async def admit(_input, _tool_use_id, _context):
        try:
            ok = await asyncio.to_thread(guard)
        except Exception:  # noqa: BLE001 - fail closed: no step without a known owner
            ok = False
        if ok:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": "This reply was stopped."}}

    hooks = dict(getattr(options, "hooks", None) or {})
    hooks["PreToolUse"] = [HookMatcher(hooks=[admit]), *hooks.get("PreToolUse", [])]
    return dataclasses.replace(options, hooks=hooks)


def _connector_allowlists(options) -> dict[str, set[str]]:
    """``{server key: allowed tools}`` for MCP servers limited by a connector's ``tools:``."""
    out: dict[str, set[str]] = {}
    keys = sorted((str(k) for k in (getattr(options, "mcp_servers", None) or {}) if k != _MCP_NAMESPACE),
                  key=len, reverse=True)
    allowed = [str(t) for t in getattr(options, "allowed_tools", None) or []]
    for key in keys:
        prefix = f"mcp__{key}__"
        names = {t[len(prefix):] for t in allowed if t.startswith(prefix)}
        if names and "*" not in names:
            out[key] = names
    return out


async def _list_server_tools(spec: dict) -> list[str]:
    """The tool names an HTTP MCP server offers this caller."""
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    from .loaders.mcp import call_timeout

    async def fetch() -> list[str]:
        names: list[str] = []
        async with streamablehttp_client(str(spec["url"]), headers=dict(spec.get("headers") or {})) as (r, w, _):
            async with ClientSession(r, w) as session:
                await session.initialize()
                cursor = None
                while True:
                    page = await session.list_tools(cursor=cursor)
                    names += [t.name for t in page.tools]
                    cursor = page.nextCursor
                    if not cursor:
                        return names

    # Its own task: the MCP client's cancel scopes must open and close in one task.
    return await asyncio.wait_for(asyncio.ensure_future(fetch()), timeout=min(call_timeout(), 10.0))


async def _hide_unlisted_connector_tools(options):
    """Hide a connector's tools outside its allow-list (``disallowed_tools``), as the
    other backends do; a connector that can't be listed is left out of the turn."""
    import dataclasses

    limits = _connector_allowlists(options)
    if not limits:
        return options
    servers = dict(options.mcp_servers or {})
    allowed = list(options.allowed_tools or [])
    hidden = list(getattr(options, "disallowed_tools", None) or [])
    for key, names in limits.items():
        try:
            listed = await _list_server_tools(servers[key])
        except Exception as exc:  # noqa: BLE001 - can't tell what to hide: leave the connector out
            log.warning("connector %s: its tools could not be listed (%s), so it is left out of this turn",
                        key, type(exc).__name__)
            servers.pop(key, None)
            longer = tuple(f"mcp__{k}__" for k in servers if len(str(k)) > len(key))  # erp__admin isn't erp
            allowed = [t for t in allowed if not str(t).startswith(f"mcp__{key}__") or str(t).startswith(longer)]
            continue
        hidden += [f"mcp__{key}__{t}" for t in listed if t not in names]
    return dataclasses.replace(options, mcp_servers=servers, allowed_tools=allowed,
                               disallowed_tools=list(dict.fromkeys(hidden)))


def _identity_checked(options, hub_dir, ident):
    """A PreToolUse hook for the tools Hubzoid does not wrap itself (outside
    MCP servers, Claude's own tools): the same per-call check as every hub
    tool (``access.evaluator.check_run``). Hub tools check inside their own
    wrapper, so they are skipped here.

    For a person an embedding app vouched for, the tool must also be within
    their access: ``mcp__<server>__<tool>`` is read against the servers this
    turn knows, longest name first (``erp__admin`` is never taken for
    ``erp``), and a delegate by its own tool name. A PostToolUse hook then
    removes their app token from any tool output before the model sees it."""
    import asyncio
    import dataclasses
    from pathlib import Path

    from claude_agent_sdk import HookMatcher

    from .access.evaluator import check_run
    from .access.guard import server_source
    from .embed import scope as app_scope

    servers = sorted({str(k) for k in (getattr(options, "mcp_servers", None) or {})} | {_MCP_NAMESPACE},
                     key=len, reverse=True)
    for_app = getattr(ident, "app", None) is not None

    def owners(full: str) -> list[str]:
        """The servers whose ``mcp__<server>__`` prefix ``full`` has, longest first."""
        rest = full[len("mcp__"):]
        return [key for key in servers if rest.startswith(key + "__")]

    def named(hook_input) -> dict:
        full = str((hook_input or {}).get("tool_name") or "")
        if full == SUBAGENT_SPAWN_TOOL:
            from . import handover

            kind = str(((hook_input or {}).get("tool_input") or {}).get("subagent_type") or "")
            return {"tool": handover.tool_name(kind) if kind else full}
        if not full.startswith("mcp__"):
            return {"tool": full}
        found = owners(full)
        if not found:
            return {"tool": full, "server": "?unknown"}   # a server this turn doesn't know: never within a limit
        key = found[0]
        hub_server, connector = server_source(Path(hub_dir), key)
        return {"tool": full[len("mcp__") + len(key) + 2:], "server": hub_server, "connector": connector}

    limits = _connector_allowlists(options)
    from . import audit_log

    auditing = audit_log.enabled()
    started: dict[str, tuple[float, dict, object]] = {}

    def _deny(tool_input, reason: str):
        if auditing:
            audit_log.tool_call(**_audit_where(named(tool_input)), hub_dir=hub_dir, decision="deny",
                                reason=reason, arguments=(tool_input or {}).get("tool_input"))

    async def admit(tool_input, tool_use_id, _context):
        decision_out = await _admit(tool_input)
        if decision_out:
            _deny(tool_input, decision_out["hookSpecificOutput"].get("permissionDecisionReason") or "denied")
        elif auditing and tool_use_id and not _hub_own(tool_input):
            started[str(tool_use_id)] = (time.monotonic(), named(tool_input), (tool_input or {}).get("tool_input"))
        return decision_out

    def _hub_own(tool_input) -> bool:
        full = str((tool_input or {}).get("tool_name") or "")
        found = owners(full) if full.startswith("mcp__") else []
        return bool(found) and found[-1] == _MCP_NAMESPACE and len(found) == 1

    async def _admit(tool_input):
        full = str((tool_input or {}).get("tool_name") or "")
        found = owners(full) if full.startswith("mcp__") else []
        if found and found[0] in limits and full[len("mcp__") + len(found[0]) + 2:] not in limits[found[0]]:
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": "This connector does not allow this tool."}}
        if for_app and len(found) > 1:
            # "erp" and "erp__admin" both fit "mcp__erp__admin__x": which server
            # owns the tool can't be told from its name, so an app may not use it.
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": "This tool's server can't be told apart "
                                           "from another server's, so this app may not use it."}}
        if found and found[-1] == _MCP_NAMESPACE and (len(found) == 1 or not for_app):
            return {}   # Hubzoid's own tools check inside their own wrapper
        try:
            decision = await asyncio.to_thread(check_run, Path(hub_dir), ident, **named(tool_input))
        except Exception:  # noqa: BLE001 - fail closed
            decision = None
        if decision is not None and decision.allowed:
            return {}
        reason = ("This tool is not one of the tools this app allows."
                  if decision is not None and decision.reason == "app_tool" else "This account no longer has access.")
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}

    hooks = dict(getattr(options, "hooks", None) or {})
    hooks["PreToolUse"] = [HookMatcher(hooks=[admit]), *hooks.get("PreToolUse", [])]
    if auditing:
        async def audited(hook_input, tool_use_id, _context):
            begun = started.pop(str(tool_use_id or ""), None)
            if begun is not None:
                at, where, arguments = begun
                response = (hook_input or {}).get("tool_response")
                failed = isinstance(response, dict) and bool(response.get("is_error") or response.get("isError"))
                audit_log.tool_call(**_audit_where(where), hub_dir=hub_dir, outcome="error" if failed else "ok",
                                    duration_ms=(time.monotonic() - at) * 1000,
                                    result=response, arguments=arguments, call_id=str(tool_use_id))
            return {}

        async def audited_failure(hook_input, tool_use_id, _context):
            # A tool that failed or was interrupted (Stop): no PostToolUse comes.
            begun = started.pop(str(tool_use_id or ""), None)
            if begun is not None:
                at, where, arguments = begun
                interrupted = bool((hook_input or {}).get("is_interrupt"))
                audit_log.tool_call(**_audit_where(where), hub_dir=hub_dir, outcome="error",
                                    error="interrupted" if interrupted else "tool_error",
                                    duration_ms=(time.monotonic() - at) * 1000, arguments=arguments,
                                    call_id=str(tool_use_id))
            return {}

        hooks["PostToolUse"] = [HookMatcher(hooks=[audited]), *hooks.get("PostToolUse", [])]
        hooks["PostToolUseFailure"] = [HookMatcher(hooks=[audited_failure]), *hooks.get("PostToolUseFailure", [])]
    token = app_scope.live_token()
    if token:
        async def scrubbed(hook_input, _tool_use_id, _context):
            name = str((hook_input or {}).get("tool_name") or "")
            response = (hook_input or {}).get("tool_response")
            clean = app_scope.scrub(response, token)
            if clean == response:
                return {}
            key = "updatedMCPToolOutput" if name.startswith("mcp__") else "updatedToolOutput"
            return {"hookSpecificOutput": {"hookEventName": "PostToolUse", key: clean}}

        hooks["PostToolUse"] = [HookMatcher(hooks=[scrubbed]), *hooks.get("PostToolUse", [])]
    return dataclasses.replace(options, hooks=hooks)


def _audit_where(named: dict) -> dict:
    """``named``'s tool, server and connector as an audit record takes them."""
    server = named.get("server")
    return {"tool": named.get("tool") or "", "server": None if server == "?unknown" else server,
            "connector": named.get("connector")}


def _only_tools(options, allowed: list[str]):
    """A PreToolUse hook that refuses every tool outside ``allowed`` (hub tool
    names; the SDK prefixes them with their MCP namespace)."""
    import dataclasses

    from claude_agent_sdk import HookMatcher

    # Only Hubzoid's own tools, by their full identity: an outside MCP server's
    # tool that merely shares a name is not on the list.
    names = {f"mcp__{_MCP_NAMESPACE}__{n}" for n in allowed}

    async def admit(tool_input, _tool_use_id, _context):
        if str((tool_input or {}).get("tool_name") or "") in names:
            return {}
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": "A comparison answer may only read."}}

    hooks = dict(getattr(options, "hooks", None) or {})
    hooks["PreToolUse"] = [HookMatcher(hooks=[admit]), *hooks.get("PreToolUse", [])]
    return dataclasses.replace(options, hooks=hooks)


_HOOK_TIMEOUT = 60  # seconds: the Claude SDK's default per hook


def _in_order(options):
    """Hubzoid's PreToolUse hooks as one hook that runs them one after
    another and stops at the first refusal.

    The Claude CLI runs the hooks of an event in parallel, so the approval hook
    would raise a card for a step the Stop or access hook refuses. In order
    (comparison limit, Stop, access, then approval), a stopped or revoked run
    never asks a person, as on the other runtimes (``hitl.equip``)."""
    import dataclasses

    from claude_agent_sdk import HookMatcher

    matchers = list((getattr(options, "hooks", None) or {}).get("PreToolUse") or [])
    if len(matchers) < 2 or any(getattr(m, "matcher", None) for m in matchers):
        return options
    callbacks = [h for m in matchers for h in (m.hooks or [])]

    async def ordered(tool_input, tool_use_id, context):
        for callback in callbacks:
            out = await callback(tool_input, tool_use_id, context)
            decision = ((out or {}).get("hookSpecificOutput") or {}).get("permissionDecision")
            if decision == "deny":
                return out
        return {}

    # One deadline for the chain: each hook keeps its own budget (the SDK's
    # default for a hook without one), so no hook gets less time than before.
    budget = sum((getattr(m, "timeout", None) or _HOOK_TIMEOUT) * len(m.hooks or []) for m in matchers)
    matcher = HookMatcher(hooks=[ordered], timeout=budget)
    return dataclasses.replace(options, hooks={**options.hooks, "PreToolUse": [matcher]})


async def _query_with_failover(*, prompt, options, hub_dir=None):
    """Rotate explicit credentials only on confirmed model-account failure.

    PreToolUse observes execution even before the SDK emits a ToolUseBlock.
    No query is replayed after any content or tool activity. No SDK-internal
    retry, model selection or permission policy is replaced here.
    """
    import asyncio
    import dataclasses
    import math

    from claude_agent_sdk import query
    from .claude_credentials import Pool, TOKEN_KEYS, Unavailable, redact

    # A Bedrock call (the child's own CLAUDE_CODE_USE_BEDROCK, set by _child_env
    # for this call) never takes a subscription token: no failover pool.
    on_bedrock = str((getattr(options, "env", None) or {}).get("CLAUDE_CODE_USE_BEDROCK", "")) == "1"
    pool = None if on_bedrock else await asyncio.to_thread(Pool.configured, hub_dir)
    if pool:
        from claude_agent_sdk import AssistantMessage, HookMatcher, ResultMessage, UserMessage
        from claude_agent_sdk.types import StreamEvent, SystemMessage
        from claude_agent_sdk import types as sdk_types
    attempted = set()
    previous_results = []
    resumed = bool(getattr(options, "resume", None))  # each attempt resumes the same session
    prior = _resume_prior(options)
    while True:
        credential = claim = None
        turn_options = options
        progress = False
        if pool:
            selected = await asyncio.to_thread(pool.select, attempted)
            if selected is None:
                if previous_results:
                    _record_claude_usage(previous_results[-1], prior=prior, resumed=resumed)
                raise await asyncio.to_thread(pool.unavailable)
            credential, claim = selected
            attempted.add(credential.key)

            async def before_tool(_input, _tool_use_id, _context):
                nonlocal progress
                progress = True
                return {}

            hooks = dict(getattr(options, "hooks", None) or {})
            hooks["PreToolUse"] = [HookMatcher(hooks=[before_tool]), *hooks.get("PreToolUse", [])]
            turn_options = dataclasses.replace(options, hooks=hooks, env={
                **(options.env or {}), **{key: "" for key in TOKEN_KEYS},
                TOKEN_KEYS[0]: credential.token,
            })
        messages = None
        config = None
        failure = None
        confirmed = False
        quota_reset = None
        try:
            config = PrivateMcpConfig(turn_options)
            messages = query(prompt=prompt() if callable(prompt) else prompt, options=config.options)
            async for message in messages:
                if pool:
                    if isinstance(message, getattr(sdk_types, "RateLimitEvent", ())):
                        info = message.rate_limit_info
                        reset = info.resets_at
                        if info.status == "rejected" and type(reset) in (int, float) and math.isfinite(reset):
                            quota_reset = reset
                    kind = None
                    if isinstance(message, AssistantMessage) and message.parent_tool_use_id is None:
                        kind = {"rate_limit": "usage_limit", "authentication_failed": "auth"}.get(
                            getattr(message, "error", None))
                        failure = None  # a later SDK attempt supersedes its previous error
                    elif isinstance(message, ResultMessage) and message.is_error:
                        kind = {429: "usage_limit", 401: "auth"}.get(
                            getattr(message, "api_error_status", None))
                    if kind:
                        # Text is used only for a reset time AFTER a structured
                        # provider error classified the failure, never as a trigger.
                        detail = " ".join(str(getattr(b, "text", "")) for b in
                                          (getattr(message, "content", None) or []))
                        detail += " " + str(getattr(message, "result", "") or "")
                        detail += " " + " ".join(getattr(message, "errors", None) or [])
                        reset = agent_errors.reset_time(detail) if kind == "usage_limit" else None
                        failure = Unavailable(kind, (quota_reset or (reset.timestamp() if reset else None))
                                              if kind == "usage_limit" else None)
                    if isinstance(message, AssistantMessage) and getattr(message, "error", None):
                        if kind:
                            continue  # don't leak an intermediate limit message into chat
                    if isinstance(message, ResultMessage):
                        progress = progress or message.num_turns > 1 or bool(message.permission_denials)
                        if getattr(message, "terminal_reason", None) in {"aborted_streaming", "aborted_tools"}:
                            failure = None  # an interrupted run must never start another query
                        if previous_results:
                            attempts = [*previous_results, message]
                            usage = dict(message.usage or {})
                            for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                                usage[key] = sum(int((m.usage or {}).get(key, 0) or 0) for m in attempts)
                            # Each attempt that resumed reports the session's total so
                            # far: add up each attempt's own cost, and keep the last
                            # one's session total apart for the next turn's start.
                            costs = [_turn_cost(m, prior, resumed) for m in attempts]
                            own = sum(costs) if all(c is not None for c in costs) else None
                            native = _native_total(message)
                            message = dataclasses.replace(message, usage=usage, total_cost_usd=own)
                            message._hubzoid_turn_cost = own
                            message._hubzoid_native_total = native
                        if message.is_error and failure:
                            confirmed = True
                            previous_results = [message]
                            break
                        if not message.is_error:
                            failure = None
                            await asyncio.to_thread(pool.recovered, credential, claim)
                            claim = None
                    elif isinstance(message, (AssistantMessage, UserMessage)):
                        progress = progress or bool(message.content)
                    elif isinstance(message, StreamEvent):
                        event = message.event or {}
                        block = event.get("content_block") or event.get("delta") or {}
                        progress = progress or bool(block.get("text") or block.get("thinking")) or (
                            block.get("type") in {"tool_use", "input_json_delta"})
                    elif isinstance(message, SystemMessage):
                        progress = progress or message.subtype.startswith("task_")
                yield message
        except BaseException as exc:
            if pool and previous_results:
                _record_claude_usage(previous_results[-1], prior=prior, resumed=resumed)
            if not pool or not isinstance(exc, Exception):
                raise
            # A prior error event does not make a later process crash safe to
            # replay. Require a terminal SDK result before rotating credentials.
            wrapped = RuntimeError(f"{type(exc).__name__}: {redact(str(exc))}")
            wrapped.api_error_status = getattr(exc, "api_error_status", None)
            raise wrapped from None
        finally:
            try:
                if messages is not None:
                    await run_events.aclose(messages)
            finally:
                if config is not None:
                    config.close()
                if pool and claim and not confirmed:
                    await asyncio.to_thread(pool.release, credential, claim)
        if failure is None:
            return
        if not confirmed:
            if previous_results:
                _record_claude_usage(previous_results[-1], prior=prior, resumed=resumed)
            raise failure  # no terminal result: the retry boundary is unknown
        await asyncio.to_thread(pool.failed, credential, failure)
        if progress:
            _record_claude_usage(previous_results[-1], prior=prior, resumed=resumed)
            raise failure  # next independent turn may use a backup; this one cannot be replayed
        log.info("Claude credential slot %s failed before work; selecting backup", credential.slot)


class ClaudeRuntime:
    """Thin async-iterator adapter around `claude_agent_sdk.query(...)`."""

    def __init__(self, *, name: str, options, thinking_mode: str = "indicator",
                 tool_mode: str = "compact", hub: str = "",
                 otel_endpoint: str | None = None, hub_dir: Path | None = None,
                 vision: tuple[bool, int, int] = (True, 1568, 4),
                 registry: dict | None = None, model_setting: str = "claude-local"):
        self.name = name
        # The hub's model (`claude-local[/x]` or `bedrock/x`): budget admission,
        # the usage row and which chat model choices this runtime can take.
        self._model_setting = model_setting or "claude-local"
        # The tool registry behind the in-process hubzoid MCP server, so each
        # turn can leave out the gated tools this caller may not see.
        self._registry = registry or {}
        self._options = options
        self._thinking_mode = thinking_mode
        self._tool_mode = tool_mode
        self._hub = hub
        self._otel_endpoint = otel_endpoint
        self._hub_dir = hub_dir
        self._vision = vision
        # Set when the last run failed. Chat still shows the error text; a
        # one-shot caller (runtime.run_once) raises instead.
        self.last_error: BaseException | None = None

    def _options_for_turn(self):
        """Per-turn options, cloned from the shared base for THIS caller.

        Three per-turn concerns fold in here, all keyed on `current_identity()`:

          * Gated tools (restricted/, `remember`, `call_jev`): the model is shown
            only those this caller may use, the same decision the access guard
            makes at call time. Claude does not consult `is_enabled`, so the
            in-process server is rebuilt without the hidden ones.
          * OTel env: carry the caller (hubzoid.user/hub/surface) into the
            `claude` subprocess so its telemetry is attributed.
          * OWUI-connected MCP servers: inject the servers this user connected
            in Open WebUI, each with their own Bearer, so the agent reaches
            them as the caller (see `personal_mcp`).

        Returns the shared options untouched when none applies (the common
        no-op path), so hubs using none pay nothing."""
        import dataclasses
        import os
        from .access.guard import visible_map
        from .access.identity import current_identity
        from . import otel as otellib
        from . import personal_mcp

        ident = current_identity()
        hidden = {n for n, shown in visible_map(self._registry).items() if not shown}

        extra_specs: dict = {}
        extra_allowed: list[str] = []
        if self._hub_dir is not None:
            try:
                extra_specs, extra_allowed = personal_mcp.per_user_specs(
                    self._hub_dir, ident, reserved=set(self._options.mcp_servers or {}))
            except Exception:  # noqa: BLE001 — a DB/token hiccup must never break chat
                log.warning("owui-mcp per-user injection skipped", exc_info=True)

        env = otellib.claude_otel_env(
            endpoint=self._otel_endpoint,
            user=ident.user, hub=self._hub, surface=ident.surface,
        )

        if not env and not extra_specs and not hidden:
            return self._options

        changes: dict[str, Any] = {}
        if env:
            changes["env"] = {**os.environ, **(self._options.env or {}), **env}
        mcp_servers = dict(self._options.mcp_servers or {})
        allowed = list(self._options.allowed_tools or [])
        if hidden:
            gone = {f"mcp__{_MCP_NAMESPACE}__{n}" for n in hidden}
            mcp_servers[_MCP_NAMESPACE] = _build_mcp_server(
                {n: ft for n, ft in self._registry.items() if n not in hidden})
            allowed = [t for t in allowed if t not in gone]
            if self._options.agents:
                changes["agents"] = {
                    name: dataclasses.replace(a, tools=[t for t in (a.tools or []) if t not in gone])
                    for name, a in self._options.agents.items()}
        if extra_specs:
            mcp_servers.update(extra_specs)
            allowed.extend(extra_allowed)
        if hidden or extra_specs:
            changes["mcp_servers"] = mcp_servers
            changes["allowed_tools"] = allowed
        return dataclasses.replace(self._options, **changes)

    async def aopen(self) -> None:
        """No-op: the Claude Agent SDK manages MCP lifecycle internally.
        Present so callers can drive both backends uniformly."""

    async def aclose(self) -> None:
        """No-op counterpart to aopen() — see above."""

    def stream(self, prompt: str) -> AsyncIterator[str]:
        """The 1.0.x text of one turn (the typed stream, rendered): answer text,
        `<think>` blocks, one tool line per call, a ⚠ line per tool error, the
        download footer and `[agent error: ...]` (or the plain sentence for a usage
        limit, refused login or overload, see `agent_errors`)."""
        return run_events.as_text(self.stream_events(prompt), tool_mode=self._tool_mode)

    async def stream_events(self, prompt: str) -> AsyncIterator[run_events.StreamItem]:
        """One turn, after the hub's usage limits admit it (`hubzoid.budgets`)."""
        from . import budgets

        def refuse(exc):
            self.last_error = exc

        # Closed at once when the turn is cut off, so the budget hold reaches
        # the usage row (a bare loop leaves it to garbage collection).
        from contextlib import aclosing

        async with aclosing(budgets.guarded(self._hub_dir, self._model_setting, lambda: self._turn_events(prompt),
                                            refuse)) as items:
            async for item in items:
                yield item

    async def _turn_events(self, prompt: str) -> AsyncIterator[run_events.StreamItem]:
        """Yield answer text and typed run events as they arrive.

        Four event streams are interleaved:

        1. **Assistant text**: token-level deltas from `StreamEvent` (`str`).
        2. **Reasoning**: thinking deltas (`ReasoningDelta`, `ReasoningEnd`),
           rendered in 1.0.x as `<think>` blocks. None in 'off' mode.
        3. **Tool calls**: a `ToolCall` per `ToolUseBlock`, at call start.
        4. **Tool results**: a `ToolResult` per `ToolResultBlock`; an error
           result renders the 1.0.x ⚠ line.

        Fallback: if partial events don't arrive (older SDK?), we surface
        the final `ResultMessage.result` so the user still sees the reply.
        Each event's `legacy` text is exactly what 1.0.x printed, so `stream()`
        is unchanged.
        """
        from claude_agent_sdk import AssistantMessage, ResultMessage, UserMessage
        from claude_agent_sdk.types import StreamEvent, ToolResultBlock, ToolUseBlock

        self.last_error = None
        streamed_any = False
        stepped = False
        final_result: str | None = None
        shown: list[str] = []
        # Surface Claude's thinking as an Open WebUI <think> panel. 'off' never
        # opens one (and build() requests no thinking deltas in that mode).
        tw = _ThinkStream(self._thinking_mode)
        surface_thinking = self._thinking_mode != "off"
        # True once a reasoning item went out since the last visible item, so
        # the web app hears when reasoning resumes inside a still-open block.
        reasoning_signalled = False
        # tool_use_id -> short name, to name each result block.
        tool_use_names: dict[str, str] = {}
        answered_by: str | None = None
        # Native image vision: the turn's images (``_request_ctx.turn_images``)
        # join the prompt as one multimodal message (text + Anthropic image
        # blocks). The plain string when there are none.
        # Tell the model who the real end user is. `claude -p` authenticates via
        # the box's subscription account, so with no other signal it assumes it
        # *is* that account holder. We prepend the resolved caller
        # (current_identity()) to the USER turn — not the cached system prompt —
        # so the model serves the OWUI user while prompt caching still hits.
        # A chat branch bound to a Claude session resumes it with only the new
        # turn (``_request_ctx.SessionSlot``); the full prompt is the fallback.
        slot = _request_ctx.native_session()
        full_prompt = prompt
        resuming = bool(slot is not None and slot.resume_id and slot.delta_prompt)
        if slot is not None:
            slot.runtime = "claude"
        if resuming:
            prompt = slot.delta_prompt
        prompt = _identity_preamble() + prompt
        qprompt = prompt
        if self._hub_dir is not None:
            from . import vision_inject
            enabled, max_edge, max_images = self._vision
            # An image prompt is an async iterator; recreate it for each safe
            # credential attempt instead of retrying an already consumed iterator.
            qprompt = lambda: vision_inject.claude_prompt(
                prompt, self._hub_dir, _request_ctx.get_chat_id(),
                enabled=enabled, max_edge=max_edge, max_images=max_images, resuming=resuming,
            )
        messages = None
        stderr = _StderrTail()
        error_status: int | None = None
        try:
            turn_options = await _hide_unlisted_connector_tools(self._options_for_turn())
            if self._hub_dir is not None:
                from .access import current_identity

                turn_options = _identity_checked(turn_options, self._hub_dir, current_identity())
            if resuming:
                import dataclasses as _dc

                turn_options = _dc.replace(turn_options, resume=slot.resume_id)
            if slot is not None and slot.guard is not None:
                turn_options = _guarded(turn_options, slot.guard)
            if slot is not None and slot.tool_allowlist is not None:
                turn_options = _only_tools(turn_options, slot.tool_allowlist)
            if slot is not None and (slot.web_search or slot.model):
                import dataclasses as _dc

                changes = {}
                if slot.web_search and not self._model_setting.lower().startswith("bedrock/"):
                    # Claude's own server-side search only. WebFetch is not
                    # enabled: it would fetch from this machine's network.
                    # Bedrock has no WebSearch tool, so a Bedrock hub never adds it.
                    changes["tools"] = [*(turn_options.tools or []), "WebSearch"]
                    changes["allowed_tools"] = [*(turn_options.allowed_tools or []), "WebSearch"]
                if slot.model:
                    changes["model"] = turn_model(slot.model, self._model_setting)
                turn_options = _dc.replace(turn_options, **changes)
            turn_options = _in_order(turn_options)
            messages = _query_with_failover(prompt=qprompt, options=stderr.attach(_budget_caps(turn_options)),
                                            hub_dir=self._hub_dir)
            async for message in messages:
                # --- Token-level deltas: thinking + assistant text ---
                if isinstance(message, StreamEvent):
                    event = getattr(message, "event", None) or {}
                    if event.get("type") == "content_block_delta":
                        delta = event.get("delta") or {}
                        dtype = delta.get("type")
                        if dtype == "thinking_delta" and surface_thinking:
                            thought = delta.get("thinking") or ""
                            chunk = tw.thinking(thought)
                            text = thought if self._thinking_mode == "full" else ""
                            if chunk or text or not reasoning_signalled:
                                reasoning_signalled = True
                                yield run_events.ReasoningDelta(text=text, legacy=chunk)
                        elif dtype == "text_delta":
                            text = delta.get("text") or ""
                            if text:
                                streamed_any = True
                                shown.append(text)
                                closing = tw.visible("")
                                if closing:
                                    yield run_events.ReasoningEnd(legacy=closing)
                                reasoning_signalled = False
                                yield text
                    continue

                # --- Tool calls announced as full assistant message blocks ---
                if isinstance(message, AssistantMessage):
                    if getattr(message, "parent_tool_use_id", None) is None and getattr(message, "model", None):
                        answered_by = message.model
                    for block in getattr(message, "content", []) or []:
                        if isinstance(block, ToolUseBlock):
                            tid = getattr(block, "id", None) or ""
                            if tid in tool_use_names:
                                continue
                            short = tool_events.short_name(block.name)
                            tool_use_names[tid] = short
                            args = getattr(block, "input", None)
                            # Record before formatting: `format_call` returns
                            # "" when SHOW_TOOLS=off, but an eval's
                            # expect_tools must still see the call.
                            _request_ctx.record_tool_call(short, args)
                            line = tool_events.format_call(short, args, mode=self._tool_mode)
                            # A shown tool line closes the thinking block
                            # first; with SHOW_TOOLS=off the block stays open.
                            if line:
                                closing = tw.visible("")
                                if closing:
                                    yield run_events.ReasoningEnd(legacy=closing)
                            reasoning_signalled = False
                            stepped = True  # a step ran: never replay this turn
                            yield run_events.ToolCall(id=tid, name=short, args=args, legacy=line)
                    continue

                # --- Tool results: a success prints nothing (the call line was
                #     already shown); an error prints a ⚠ line.
                if isinstance(message, UserMessage):
                    for block in getattr(message, "content", []) or []:
                        if isinstance(block, ToolResultBlock):
                            tid = getattr(block, "tool_use_id", "") or ""
                            tool_name = tool_use_names.get(tid, "tool")
                            # For an eval's result preview; a no-op in chat.
                            _request_ctx.record_tool_result(tid, getattr(block, "content", None))
                            # A hub tool reports a failure in its text (a tool that raised,
                            # an access refusal), not with the SDK's error flag: the same
                            # rule as Codex (`tool_events.failed_output`).
                            if not (bool(getattr(block, "is_error", False))
                                    or tool_events.failed_output(getattr(block, "content", None))):
                                yield run_events.ToolResult(
                                    id=tid, name=tool_name, ok=True,
                                    card=_request_ctx.take_card(getattr(block, "content", None), tool=tool_name))
                                continue
                            closing = tw.close()
                            if closing:
                                yield run_events.ReasoningEnd(legacy=closing)
                            reasoning_signalled = False
                            yield run_events.ToolResult(
                                id=tid, name=tool_name, ok=False,
                                message=run_events.TOOL_FAILED,
                                legacy=tool_events.format_error(tool_name))
                    continue

                # --- Final aggregate (fallback if partials are missing) ---
                if isinstance(message, ResultMessage):
                    final_result = getattr(message, "result", None)
                    _record_claude_usage(message, answered_by, prior=_resume_prior(turn_options),
                                         resumed=bool(getattr(turn_options, "resume", None)),
                                         model_setting=self._model_setting)
                    if slot is not None and not getattr(message, "is_error", False):
                        slot.session_id = getattr(message, "session_id", None)
                        slot.session_cost = _native_total(message)
                        slot.resumed = resuming
                    if getattr(message, "is_error", False):
                        detail = (getattr(message, "errors", None) or [final_result or ""])[0]
                        self.last_error = RuntimeError(
                            f"claude run ended with {getattr(message, 'subtype', 'error')}"
                            + (f": {detail}" if detail else "")
                        )
                        error_status = getattr(message, "api_error_status", None)
        except Exception as exc:  # noqa: BLE001
            if resuming and not streamed_any and not stepped:
                # The bound session is gone or refused: run the turn in full instead.
                log.warning("claude: resuming session failed (%s); sending the full history", exc)
                slot.resume_id = None
                async for item in self.stream_events(full_prompt):
                    yield item
                return
            log.exception("claude stream failed")
            self.last_error = exc
            _request_ctx.note_usage(status="error")
            closing = tw.close()
            if closing:
                yield run_events.ReasoningEnd(legacy=closing)
            # A usage limit, refused login or overload reads as a plain sentence;
            # any other error as `[agent error: ...]` (see agent_errors).
            yield agent_errors.notice(f"{type(exc).__name__}: {exc}", stderr=stderr.text(),
                                      status=getattr(exc, "api_error_status", None))
            return
        finally:
            # Close in this task so the SDK process and private MCP file are
            # cleaned up immediately on cancellation or an early consumer exit.
            if messages is not None:
                await run_events.aclose(messages)

        # The SDK reported a failed run (ResultMessage.is_error): surface it the
        # same way as an exception, as the OpenAI backend does.
        if self.last_error is not None and resuming and not streamed_any and not stepped:
            log.warning("claude: resumed session ended with an error; sending the full history")
            slot.resume_id = None
            async for item in self.stream_events(full_prompt):
                yield item
            return
        if self.last_error is not None:
            closing = tw.close()
            if closing:
                yield run_events.ReasoningEnd(legacy=closing)
            yield agent_errors.notice(str(self.last_error), stderr=stderr.text(),
                                      status=error_status)
            return

        # Close any thinking block left open (e.g. reasoning with no final text).
        closing = tw.close()
        if closing:
            yield run_events.ReasoningEnd(legacy=closing)

        if not streamed_any and final_result:
            shown.append(final_result)
            yield final_result

        # Surface any download link the model did not echo itself.
        footer = tool_events.format_artifact_footer(
            _request_ctx.drain_artifacts(), "".join(shown))
        if footer:
            yield run_events.Notice(kind="artifacts", text=footer, legacy=footer)

    async def run(self, prompt: str) -> str:
        pieces: list[str] = []
        async for chunk in self.stream(prompt):
            pieces.append(chunk)
        return "".join(pieces)




# Turns one structured call may take: the answer, and room to correct it.
STRUCTURED_TURNS = 6


async def claude_complete(prompt: str, *, system: str | None = None,
                          model_setting: str | None = None, hub_dir: Path | None = None,
                          output_schema: dict | None = None,
                          effort: str | None = None) -> tuple[str, dict]:
    """One tool-free Claude call for `hub.call_llm` on claude-local: a single turn, or up to
    ``STRUCTURED_TURNS`` when it must fit ``output_schema``.

    No tools, no MCP servers (strictly: not even the host account's), no
    skills and no hub instructions: a plain model call through the Claude Agent
    SDK (claude-local has no API key, so this is the direct route). Returns the
    text and a usage dict. With ``output_schema`` the SDK's native structured
    output (``output_format``) is requested; the structured object is returned
    as JSON text and usage carries ``structured: "native"``. Raises when the SDK
    reports the run failed."""
    from claude_agent_sdk import AssistantMessage, ResultMessage
    from claude_agent_sdk.types import TextBlock

    pin = _validate_model_pin(_parse_model_pin(model_setting), hub="call_llm",
                              bedrock=(model_setting or "").lower().startswith("bedrock/"))
    options = tool_free_options(
        system or "You are a precise assistant. Answer the request directly.", pin, model_setting,
        effort=effort)
    if output_schema is not None:
        import dataclasses

        # The SDK takes the object as a tool call. When the model writes a sentence first, or its
        # first object misses the schema, it needs another turn: with one, the call would end in
        # error_max_turns and the work is lost. There are still no other tools to call.
        options = dataclasses.replace(options, max_turns=STRUCTURED_TURNS,
                                      output_format={"type": "json_schema", "schema": output_schema})
    structured_out = None
    parts: list[str] = []
    final: str | None = None
    usage: dict = {}
    answered_by: str | None = None
    failed: ClaudeRunError | None = None
    assistant_error, assistant_text = None, ""
    options = _budget_caps(options)
    messages = _query_with_failover(prompt=prompt, options=options, hub_dir=hub_dir)
    from contextlib import aclosing
    try:
        async with aclosing(messages):
            async for message in messages:
                if isinstance(message, AssistantMessage):
                    texts = [b.text for b in message.content if isinstance(b, TextBlock)]
                    if getattr(message, "error", None):
                        # A failed call's text is the CLI's error, not an answer.
                        assistant_error, assistant_text = message.error, " ".join(texts)
                        continue
                    answered_by = getattr(message, "model", None) or answered_by
                    parts += texts
                elif isinstance(message, ResultMessage):
                    final = getattr(message, "result", None)
                    structured_out = getattr(message, "structured_output", None)
                    full = claude_usage(message, answered_by, model_setting)
                    usage = {k: full[k] for k in ("input_tokens", "output_tokens", "cost_usd", "model",
                                                   "cache_read_tokens", "cache_write_tokens")}
                    if getattr(message, "is_error", False):
                        # Read on to the end, so the SDK closes the CLI itself;
                        # closing early leaves its inner generator to the loop.
                        failed = _run_error(message, assistant_error, assistant_text)
    except Exception as exc:
        _after_failed_result(failed, exc)
    if failed is not None:
        raise failed
    if output_schema is not None and structured_out is not None:
        import json as _json

        usage["structured"] = "native"
        return _json.dumps(structured_out), usage
    return ("".join(parts) or final or ""), usage


async def claude_station(message: str, *, instructions: str, registry: dict, schema: dict | None,
                         model_setting: str | None = None, hub_dir: Path | None = None,
                         max_turns: int = 40) -> tuple[str, Any, dict]:
    """One run of an isolated agent (a station) on claude-local.

    Only the station's own instructions and exactly the tools in `registry`:
    no Claude Code built-ins, no settings or skills discovery, no host MCP
    servers (strict isolation), no parent conversation. With `schema`, the
    Claude Agent SDK's structured output (`output_format`) constrains the final
    result, returned as the second value. Returns (text, structured, usage)
    and raises when the SDK reports the run failed."""
    from claude_agent_sdk import AssistantMessage, ResultMessage
    from claude_agent_sdk.types import TextBlock

    pin = _validate_model_pin(_parse_model_pin(model_setting), hub="station",
                              bedrock=(model_setting or "").lower().startswith("bedrock/"))
    opts: dict[str, Any] = dict(
        system_prompt=instructions, tools=[], setting_sources=[], max_turns=max_turns,
        allowed_tools=[f"mcp__{_MCP_NAMESPACE}__{n}" for n in registry],
        mcp_servers={_MCP_NAMESPACE: _build_mcp_server(registry)} if registry else {},
    )
    if schema is not None:
        opts["output_format"] = {"type": "json_schema", "schema": schema}
    if pin is not None:
        opts["model"] = pin
    child_env = _child_env(model_setting)
    if child_env:
        opts["env"] = child_env
    options = _budget_caps(claude_options(**opts))
    parts: list[str] = []
    structured: Any = None
    final: str | None = None
    usage: dict = {}
    answered_by: str | None = None
    failed: ClaudeRunError | None = None
    assistant_error, assistant_text = None, ""
    messages = _query_with_failover(prompt=message, options=options, hub_dir=hub_dir)
    from contextlib import aclosing
    try:
        async with aclosing(messages):
            async for item in messages:
                if isinstance(item, AssistantMessage):
                    texts = [b.text for b in item.content if isinstance(b, TextBlock)]
                    if getattr(item, "error", None):
                        assistant_error, assistant_text = item.error, " ".join(texts)
                        continue
                    answered_by = getattr(item, "model", None) or answered_by
                    parts += texts
                elif isinstance(item, ResultMessage):
                    final = getattr(item, "result", None)
                    structured = getattr(item, "structured_output", None)
                    full = claude_usage(item, answered_by, model_setting)
                    usage = {k: full[k] for k in ("input_tokens", "output_tokens", "cost_usd", "model",
                                                   "cache_read_tokens", "cache_write_tokens")}
                    usage["turns"] = full["num_turns"]
                    if getattr(item, "is_error", False):
                        failed = _run_error(item, assistant_error, assistant_text)   # read on to the end
    except Exception as exc:
        _after_failed_result(failed, exc)
    if failed is not None:
        raise failed
    return (final or "".join(parts) or ""), structured, usage
