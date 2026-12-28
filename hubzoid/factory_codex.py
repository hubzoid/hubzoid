"""Codex app-server adapter. Only Hubzoid executes tools; no native environment.

Any Codex CLI from MIN_CODEX_VERSION on is accepted once Hubzoid has checked it
(`hubzoid.codex_check`): a new version must not silently give the model native
tools. Every request uses an ephemeral thread and an isolated configuration
directory, with only the operator's login copied in.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import AsyncExitStack
from contextvars import ContextVar
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile

from . import __version__, _request_ctx, agent_errors, run_events, tool_events

log = logging.getLogger(__name__)
MIN_CODEX_VERSION = "0.147.0"            # the oldest app-server protocol Hubzoid speaks
SUPPORTED_CODEX_VERSION = MIN_CODEX_VERSION   # kept for callers
# Versions run against the real isolation test (CI, nightly runs the latest).
# Only for install suggestions: every version is checked before use.
TESTED_CODEX_VERSIONS = ("0.147.0", "0.163.0", "0.180.0")
_usage_rollup: ContextVar[list | None] = ContextVar("codex_usage_rollup", default=None)
# What `_exchange` yields: typed run events when `_stream` asks for them (every
# turn does), the 1.0.x text otherwise (a direct caller, such as a protocol
# test, gets exactly what it always got).
_typed_exchange: ContextVar[bool] = ContextVar("codex_typed_exchange", default=False)
# What the Codex model is told when a Hubzoid tool raises (the chat shows
# run_events.TOOL_FAILED instead).
_TOOL_FAILED = "Tool failed. Check the hub server logs."
# In addition to environments=[], turn off every optional native tool source,
# and features that reach outside the hub. One list for every version: Codex
# ignores a name it does not know. Names were added as versions were reviewed:
# 0.163.0 (23 Oct 2026, HUB-140) from "sleep_tool", 0.180.0 (28 Dec 2026) from
# "statsig_gates". Whatever a newer Codex turns on by default, the model must
# still be offered only the hub's tools: `codex_check` proves that before use.
_DISABLED_FEATURES = (
    "shell_tool", "unified_exec", "apply_patch_freeform", "view_image", "apps",
    "connectors", "plugins", "plugin_hooks", "hooks", "codex_hooks", "browser_use",
    "browser_use_external", "computer_use", "in_app_browser", "image_generation",
    "imagegenext", "js_repl", "code_mode", "code_mode_only",
    "multi_agent", "multi_agent_v2", "collab", "memories", "memory_tool",
    "chronicle", "goals", "token_budget", "current_time_reminder", "deferred_executor",
    "tool_search", "tool_suggest", "recommended_plugins", "skill_search",
    "skill_mcp_dependency_install", "workspace_dependencies", "remote_control",
    "external_migration", "external_agent_memory_import", "request_permissions_tool",
    "default_mode_request_user_input", "realtime_conversation",
    "sleep_tool", "browser_annotation_api", "browser_use_full_cdp_access",
    "in_app_local_automation", "remote_plugin", "plugin_sharing", "worktrees",
    "shell_snapshot", "unified_exec_tty", "write_stdin_approval", "guardian_approval",
    "auth_elicitation", "tool_call_mcp_elicitation", "mentions_v2", "agent_message_board",
    "artifact", "enable_mcp_apps", "incremental_tools", "codex_apps_mcp_2026_07_28",
    "daemon_auto_start",
    "statsig_gates", "daemon_updates", "mcp_connection_sharing",
)
_CODEX_BIN_ENV = "HUBZOID_CODEX_BIN"
# What a hub turn may contain (app-server ThreadItem types): the person's
# message, the model's answer, reasoning and plan, a compaction, and calls of
# the hub's own tools. Code mode's MCP-resource helpers (server "codex") are
# allowed too: Codex's configuration here has no MCP servers, so they read
# nothing, and the check proves they list nothing.
_HUB_ITEMS = frozenset({"userMessage", "agentMessage", "reasoning", "plan", "contextCompaction",
                        "dynamicToolCall"})
_MCP_HELPERS = ("list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource")
# Items that are Codex running something itself: the turn stops and that Codex
# is refused from then on. Any other item Hubzoid doesn't know stops the turn
# only, since it may be new information rather than a tool.
_NATIVE_ITEMS = frozenset({"commandExecution", "fileChange", "webSearch", "imageView", "imageGeneration",
                           "collabAgentToolCall", "mcpToolCall"})


def own_item(item) -> str | None:
    """The type of a turn item Codex runs itself or Hubzoid doesn't know (see
    ``_HUB_ITEMS``), else None."""
    if not isinstance(item, dict):
        return None
    kind = str(item.get("type") or "")
    if not kind or kind in _HUB_ITEMS:
        return None
    if kind == "mcpToolCall" and item.get("server") == "codex" and item.get("tool") in _MCP_HELPERS:
        return None
    return f"{kind}:{item.get('tool')}" if kind == "mcpToolCall" and item.get("tool") else kind


def _guard(item, running) -> None:
    """Stop the turn on an item Codex runs itself. For a real turn
    (``running``: its binary and version) a native tool refuses that Codex at
    once, before anything else is yielded, so closing the stream can't lose it."""
    kind = own_item(item)
    if kind is None:
        return
    from .codex_check import CodexOwnTool, refuse

    native = str(item.get("type")) in _NATIVE_ITEMS
    exc = CodexOwnTool(kind, native=native)
    if native and running is not None:
        exc.refusal = refuse(*running, [kind], fix=install_fix(), wait=False)
    raise exc


# A failed turn's structured error class (`turn.error.codexErrorInfo`) that the
# person sees as a plain sentence (see agent_errors). Only the class is read: raw
# protocol text stays out of chat.
_ERROR_KINDS = {"usageLimitExceeded": agent_errors.USAGE_LIMIT,
                "rateLimitExceeded": agent_errors.USAGE_LIMIT,
                "serverOverloaded": agent_errors.OVERLOADED,
                "unauthorized": agent_errors.AUTH}


class CodexTurnError(RuntimeError):
    """A turn Codex reported as failed. ``error_kind`` is its agent_errors class
    when the turn's structured error has one."""

    def __init__(self, message: str, error_kind: str | None = None):
        super().__init__(message)
        self.error_kind = error_kind


def _turn_error_kind(turn: dict) -> str | None:
    error = turn.get("error") if isinstance(turn, dict) else None
    info = error.get("codexErrorInfo") if isinstance(error, dict) else None
    if isinstance(info, str):
        return _ERROR_KINDS.get(info)
    if isinstance(info, dict):  # e.g. {"httpConnectionFailed": {"httpStatusCode": 429}}
        for value in info.values():
            status = value.get("httpStatusCode") if isinstance(value, dict) else None
            kind = agent_errors.classify("", status=status)
            if kind in agent_errors.PLAIN:
                return kind
    return None


def codex_binary() -> str:
    return _codex()[0]


def disabled_features(version: str | None = None) -> tuple[str, ...]:
    """The Codex features every turn turns off (the same for every version)."""
    return _DISABLED_FEATURES


def version_tuple(version: str) -> tuple[int, ...] | None:
    """(major, minor, patch) of a Codex version, a pre-release by its numbers
    ("0.181.0-alpha.3" is 0.181.0), or None when it is not a version."""
    head = (version or "").strip().split("-", 1)[0].split("+", 1)[0]
    parts = head.split(".")
    if len(parts) < 2 or not all(p.isdigit() for p in parts):
        return None
    return tuple(int(p) for p in parts)


def install_fix() -> str:
    """One command that installs a Codex Hubzoid has run its tests against."""
    return f"npm install -g @openai/codex@{_newest_tested()}"


def _private_copy() -> str:
    return (f"Or keep your own Codex and point Hubzoid at a private copy: npm install --prefix ~/.hubzoid/codex "
            f"@openai/codex@{_newest_tested()}, then set {_CODEX_BIN_ENV}=~/.hubzoid/codex/node_modules/.bin/codex.")


def _codex_found() -> tuple[str, str]:
    """(path, version) of the Codex CLI to run, HUBZOID_CODEX_BIN, else `codex`
    on PATH, without Hubzoid's check. Raises RuntimeError when there is none,
    and `codex_check.CodexTooOld` below MIN_CODEX_VERSION."""
    from .codex_check import CodexTooOld

    from .codex_check import CodexUnchecked

    configured = (os.environ.get(_CODEX_BIN_ENV) or "").strip()
    if configured:   # "~/..." or a relative path, as typed: Codex starts in another folder
        configured = os.path.abspath(os.path.expanduser(configured))
    binary = configured or shutil.which("codex")
    if not binary or (configured and not Path(configured).is_file()):
        where = f"{_CODEX_BIN_ENV}={configured} is not a file" if configured else "Codex CLI is not installed"
        raise RuntimeError(f"{where}. Install it ({install_fix()}), then run codex login.")
    try:
        result = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        raise CodexUnchecked(f"{binary} did not report its version within 10 seconds, so Hubzoid couldn't check "
                             "it. It tries again next time.", binary=binary, fix="hubzoid doctor") from None
    version = result.stdout.strip().removeprefix("codex-cli ").strip()
    parsed = version_tuple(version)
    if result.returncode or parsed is None:
        raise RuntimeError(f"{binary} did not report a Codex version ({version or 'no output'}). "
                           f"Install Codex ({install_fix()}).")
    if parsed < version_tuple(MIN_CODEX_VERSION):
        raise CodexTooOld(f"Codex {version} is too old for codex-local, which needs {MIN_CODEX_VERSION} or newer.",
                          binary=binary, version=version, fix="npm install -g @openai/codex@latest")
    return binary, version


def _codex(found: tuple[str, str] | None = None) -> tuple[str, str]:
    """(path, version) of the Codex CLI to run: HUBZOID_CODEX_BIN, else `codex`
    on PATH. Any version from MIN_CODEX_VERSION on, once it passed Hubzoid's
    check that the model is offered only the hub's tools (`codex_check`; the
    first call for a new Codex takes a few seconds, later ones none)."""
    from . import codex_check

    binary, version = found or _codex_found()   # `found`: already probed, not asked again
    _check_code_mode_host(binary)
    try:
        codex_check.require(binary, version, fix=install_fix())
    except codex_check.CodexRefused as exc:
        raise codex_check.CodexRefused(f"{exc} Install a version Hubzoid has tested ({install_fix()}). "
                                       f"{_private_copy()}", binary=binary, version=version,
                                       fix=install_fix()) from None
    return binary, version


_CODE_MODE_HOST = "codex-code-mode-host"


def _check_code_mode_host(binary: str) -> None:
    """Hubzoid turns on Codex's code mode host, a separate binary Codex runs
    from beside its own. Without it every tool call fails inside Codex, before
    any Hubzoid tool runs. For npm's launcher script, the host must sit beside
    the native binary its package holds; for a native binary, beside it."""
    from .codex_check import CodexIncomplete, _is_script, components

    path = Path(binary)
    real = path.resolve()
    try:
        with open(real, "rb"):
            pass
    except OSError:
        return
    if _is_script(real):
        # npm's launcher: the native files it starts, where its package keeps
        # them. An unknown layout (none found) is left to the launcher.
        found = components(binary)[1:]
        natives = [f for f in found if not f.name.startswith(_CODE_MODE_HOST)]
        hosts = {f.parent for f in found if f.name.startswith(_CODE_MODE_HOST)
                 and (os.name == "nt" or os.access(f, os.X_OK))}
        # A usable host in the same folder as a native Codex: one for another
        # platform, or one that can't run, doesn't count.
        if not natives or any(f.parent in hosts for f in natives):
            return
        raise CodexIncomplete(
            f"{_CODE_MODE_HOST} is missing beside {natives[0]}. Codex runs it for tool calls, so without it "
            "every tool call fails. Install Codex again with npm, which includes it.", binary=binary,
            fix=install_fix())
    name = _CODE_MODE_HOST + (".exe" if real.suffix.lower() == ".exe" else "")
    for folder in dict.fromkeys((real.parent, path.parent)):
        host = folder / name
        if host.is_file() and (os.name == "nt" or os.access(host, os.X_OK)):
            return
    raise CodexIncomplete(
        f"{name} is missing next to {real}. Codex runs it for tool calls, so without it every "
        f"tool call fails. Install it from the same Codex release ({_CODE_MODE_HOST}-<target>.tar.gz) "
        f"into {real.parent}, or install Codex with npm, which includes it.", binary=binary,
        fix=install_fix())


def _newest_tested() -> str:
    return max(TESTED_CODEX_VERSIONS, key=version_tuple)


_newest_reviewed = _newest_tested   # kept for callers


def _auth_file() -> Path:
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "auth.json"


def codex_available() -> bool:
    """Read-only detection: never starts a login flow or makes a model call."""
    try:
        binary = codex_binary()
        if not _auth_file().is_file():
            return False
        return subprocess.run([binary, "login", "status"], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return False


def _signed_in(binary: str) -> bool | None:
    """Whether `codex login status` says signed in. False only when it says
    "Not logged in"; None when it gave no clear answer (timed out, could not
    start, or failed for another reason), which is not a sign-out."""
    if not binary:
        return False
    try:
        result = subprocess.run([binary, "login", "status"], capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode == 0:
        return True
    said = (result.stdout or b"") + b"\n" + (result.stderr or b"")
    if isinstance(said, bytes):
        said = said.decode("utf-8", "replace")
    return False if "not logged in" in said.lower() else None


LOGIN_FIX = "codex -c 'cli_auth_credentials_store=\"file\"' login"


def _plan_from_login_file(data: dict) -> str | None:
    """The plan claim in the login's id_token payload. Decoded only, never verified or kept."""
    try:
        payload = ((data.get("tokens") or {}).get("id_token") or "").split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        plan = claims["https://api.openai.com/auth"]["chatgpt_plan_type"]
    except (IndexError, KeyError, TypeError, ValueError, AttributeError):
        return None
    return plan if isinstance(plan, str) and plan else None


def codex_login():
    """The Codex login (`logins.Login`), or None without a Codex CLI. A Codex
    that is signed in but can't be used (too old, or refused or not yet
    checked by `codex_check`) is a login with that ``problem``, its reason in
    ``detail`` and one ``fix``. Hubzoid's check runs only for a signed-in Codex."""
    from . import codex_check
    from .logins import Login, tier

    try:
        binary, version = _codex_found()
    except codex_check.CodexUnusable as exc:
        return Login("codex-local", bool(_signed_in(exc.binary)), version=exc.version or None,
                     problem=f"codex_{exc.kind}", fix=exc.fix, detail=str(exc))
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return None
    signed_in = _signed_in(binary)
    if signed_in is None:
        return Login("codex-local", False, version=version, problem="login_unknown", fix="hubzoid doctor",
                     detail=f"Codex {version} gave no clear answer to `codex login status`, so whether it "
                            "is signed in isn't known. Hubzoid asks again next time.")
    if not signed_in:
        return Login("codex-local", False, version=version)
    try:
        _codex((binary, version))
    except codex_check.CodexUnusable as exc:
        return Login("codex-local", True, version=version, problem=f"codex_{exc.kind}", fix=exc.fix,
                     detail=str(exc))
    except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
        return Login("codex-local", True, version=version, problem="codex_unchecked", fix="hubzoid doctor",
                     detail=str(exc))
    try:
        data = json.loads(_auth_file().read_text())
    except (OSError, ValueError):
        # Signed in, but not in the file the runtime copies into its CODEX_HOME.
        return Login("codex-local", True, version=version, problem="not_file_backed", fix=LOGIN_FIX)
    data = data if isinstance(data, dict) else {}
    mode = data.get("auth_mode")
    if mode is None:
        mode = ("chatgpt" if (data.get("tokens") or {}).get("id_token")
                else "apikey" if data.get("OPENAI_API_KEY") else None)
    method = {"chatgpt": "subscription", "apikey": "api_key"}.get(mode)
    plan = _plan_from_login_file(data) if method == "subscription" else None
    return Login("codex-local", True, method, plan, tier("codex-local", method, plan), version)


class CodexRuntime:
    def __init__(self, *, name, instructions, registry, model_setting="codex-local",
                 hub_dir=None, max_turns=20, tool_mode="compact", mcp_servers=None,
                 vision=(True, 1568, 4), effort=None, personal_mcp=False, output_schema=None,
                 turn_timeout=600, thinking_mode="off", turn_model=False):
        self.name = name
        # A station's result schema: Codex constrains the turn's final message
        # to it (the app-server's TurnStartParams.outputSchema).
        self.output_schema = output_schema
        self.turn_timeout = turn_timeout      # None: only the caller's deadline applies
        self.instructions = instructions
        self.registry = registry
        self.model = model_setting.partition("/")[2] or None
        self.hub_dir = hub_dir
        self.max_turns = max_turns or 20
        self.tool_mode = tool_mode
        self.vision = vision
        self.effort = effort
        # SHOW_THINKING for the chat: off | indicator | full (a one-shot caller keeps off).
        self.thinking_mode = thinking_mode
        # The hub's main agent runs on a model the person chose for the turn
        # (SessionSlot.model, from the chat's catalog), as on Claude; delegates keep theirs.
        self.turn_model = turn_model
        # Only the hub's main agent carries the caller's personal MCP servers,
        # as on the Claude and OpenAI backends (delegates never do).
        self.personal_mcp = personal_mcp
        self._servers = mcp_servers or []
        self._stack = None
        self._processes = set()
        # (binary, version, login file, extra -c arguments): set only by
        # codex_check for its test turn against a stand-in model.
        self._launch = None
        # A bridge runtime serves concurrent users; error state must be task-local.
        self._error = ContextVar(f"codex_error_{id(self)}", default=None)

    @property
    def last_error(self):
        return self._error.get()

    async def aopen(self):
        if self._stack is not None:
            return
        from agents import Agent, RunContextWrapper
        from agents.mcp.util import MCPUtil
        self._stack = AsyncExitStack()
        try:
            for server in self._servers:
                if self.hub_dir:
                    from .access.guard import checked_server

                    server = checked_server(server, self.hub_dir)
                await self._stack.enter_async_context(server)
                tools = await MCPUtil.get_function_tools(
                    server, False, RunContextWrapper(context=None), Agent(name=self.name))
                read_only = await _read_only_tools(server)
                for tool in tools:
                    if tool.name in self.registry:
                        raise RuntimeError(f"Duplicate MCP tool name: {tool.name}")
                    if self.hub_dir is not None:
                        from .access.guard import run_checked
                        from .hitl import gate as hitl_gate

                        # The access and Stop check first, then the approval gate (as
                        # hitl.equip and the other runtimes): a stopped or revoked run
                        # never raises an approval card.
                        tool = run_checked(hitl_gate.wrap(tool, self.hub_dir, connector=getattr(server, "name", None),
                                                          read_only=read_only.get(tool.name)), self.hub_dir,
                                           server=getattr(server, "name", None))
                    self.registry[tool.name] = tool
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self):
        for proc in tuple(self._processes):
            await _stop(proc)
        if self._stack:
            await self._stack.aclose()
            self._stack = None

    async def run(self, prompt):
        return "".join([part async for part in self.stream(prompt)])

    def stream(self, prompt):
        """The 1.0.x text of one turn (the typed stream, rendered)."""
        return run_events.as_text(self.stream_events(prompt), tool_mode=self.tool_mode)

    async def stream_events(self, prompt):
        """Run one turn as a typed stream (see `hubzoid.run_events`), after the
        hub's usage limits admit it (`hubzoid.budgets`)."""
        from . import budgets

        def refuse(exc):
            self._error.set(exc)

        # Closed at once when the turn is cut off, so the budget hold reaches
        # the usage row (a bare loop leaves it to garbage collection).
        from contextlib import aclosing

        async with aclosing(budgets.guarded(self.hub_dir, "codex-local", lambda: self._turn_events(prompt),
                                            refuse)) as parts:
            async for part in parts:
                yield part

    async def _turn_events(self, prompt):
        """When the caller connected personal MCP servers (see
        `personal_mcp`), their tools join a per-turn copy of the registry for this
        turn only. The shared registry never changes."""
        personal = self._personal_servers()
        if not personal:
            async for part in self._stream(prompt, self.registry):
                yield part
            return
        from .runtime import relay_in_task

        self._error.set(None)
        outcome = {}

        async def turn():
            async for part in self._stream_personal(prompt, personal):
                yield part
            outcome["error"] = self._error.get()

        async for part in relay_in_task(turn):
            yield part
        # The turn ran in its own task; carry its error state back to ours.
        self._error.set(outcome.get("error"))

    def _personal_servers(self):
        if not (self.personal_mcp and self.hub_dir):
            return []
        from . import personal_mcp
        from .access.identity import current_identity
        try:
            return personal_mcp.per_user_servers(self.hub_dir, current_identity())
        except Exception:  # noqa: BLE001 — a DB/token hiccup must never break chat
            log.warning("owui-mcp per-user injection skipped", exc_info=True)
            return []

    async def personal_registry(self, stack, personal):
        """A copy of the shared registry plus the caller's personal MCP tools,
        connected on `stack`. A server whose tool name is already taken is
        skipped for this turn (see `runtime.open_personal_mcp`)."""
        from .runtime import open_personal_mcp

        registry = dict(self.registry)
        for _server, tools in await open_personal_mcp(stack, personal, set(registry),
                                                      hub_dir=self.hub_dir):
            for tool in tools:
                registry[tool.name] = tool
        return registry

    async def _stream_personal(self, prompt, personal):
        async with AsyncExitStack() as stack:
            registry = await self.personal_registry(stack, personal)
            async for part in self._stream(prompt, registry):
                yield part

    async def _stream(self, prompt, registry):
        self._error.set(None)
        # Only a per-turn registry (personal MCP tools) is passed down; the
        # shared path calls the exchange exactly as before.
        turn_tools = {} if registry is self.registry else {"registry": registry}
        proc = None
        shown = []
        usage = {}
        failed = False
        parent_usage = _usage_rollup.get()
        records = parent_usage if parent_usage is not None else []
        rollup_token = _usage_rollup.set(records)
        typed_token = _typed_exchange.set(True)
        try:
            launch = self._launch
            if launch is not None:   # codex_check's test turn: its binary, login file and stand-in model
                binary, version, auth, extra_args = launch
            else:
                binary, version = await asyncio.to_thread(_codex)
                auth, extra_args = _auth_file(), ()
            if not auth.is_file():
                raise RuntimeError("Codex file-backed login is required. Run codex -c 'cli_auth_credentials_store=\"file\"' login as the Hubzoid service user.")
            with tempfile.TemporaryDirectory(prefix="hubzoid-codex-") as tmp:
                root = Path(tmp)
                config_home = root / "config"
                config_home.mkdir(mode=0o700)
                initial_auth = auth.read_bytes()
                (config_home / "auth.json").write_bytes(initial_auth)
                (config_home / "auth.json").chmod(0o600)
                # Do not inherit provider keys, personal config, MCPs, hooks or skills.
                env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "TMPDIR", "SYSTEMROOT") if k in os.environ}
                env["CODEX_HOME"] = str(config_home)
                config = {
                    # Some models require code mode. Its V8 host has no imports,
                    # filesystem, network or shell; nested calls still use our registry.
                    "features": {**{name: False for name in disabled_features(version)}, "code_mode_host": True},
                    "web_search": "disabled", "project_doc_max_bytes": 0,
                    "orchestrator": {"skills": {"enabled": False}, "mcp": {"enabled": False}},
                    "skills": {"bundled": {"enabled": False}, "include_instructions": False},
                    "tools": {"update_plan": {"enabled": False}, "experimental_request_user_input": {"enabled": False}},
                    "analytics": {"enabled": False}, "check_for_update_on_startup": False,
                    "cli_auth_credentials_store": "file",
                }
                # Pass only our isolated configuration (nested values use dotted keys).
                args = [binary, "app-server", "--listen", "stdio://"]
                for key, value in _flatten(config):
                    args += ["-c", f"{key}={json.dumps(value)}"]
                args += list(extra_args)
                proc = await asyncio.create_subprocess_exec(
                    *args, cwd=tmp, env=env, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True, limit=8 * 1024 * 1024)
                self._processes.add(proc)
                try:
                    from .workflows.deadlines import remaining
                    async with asyncio.timeout(remaining(self.turn_timeout)):
                        running = (binary, version) if launch is None else None   # not the check's own turn
                        async for part in self._exchange(proc, prompt, tmp, usage, running=running, **turn_tools):
                            shown.append(run_events.text_of(part))
                            yield part
                finally:
                    await _stop(proc)
                    self._processes.discard(proc)
                    _persist_refreshed_auth(auth, config_home / "auth.json", initial_auth)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A real turn's native tool: the refusal made when it was seen, in the words people see.
            exc = getattr(exc, "refusal", None) or exc
            self._error.set(exc)
            failed = True
            log.warning("Codex request failed (%s)", type(exc).__name__)
            kind = getattr(exc, "error_kind", None)
            if kind in agent_errors.PLAIN:
                yield agent_errors.notice(f"{type(exc).__name__}: {exc}", kind=kind)
            else:
                yield run_events.Notice(kind="error", text=f"Codex could not complete this request: {exc}",
                                        legacy=f"\n\n[Codex could not complete this request: {exc}]")
        finally:
            _reset_quietly(_typed_exchange, typed_token)
            if usage:
                records.append(usage)
            _usage_rollup.reset(rollup_token)
            if parent_usage is None and (records or failed):
                # The row's status is this turn's own outcome: a delegate that
                # failed and was recovered from does not fail the turn.
                combined = _combine_usage(records) if records else {}
                if failed:
                    combined["status"] = "error"
                _request_ctx.record_usage(combined)
        if parent_usage is not None:
            return  # The outer request owns artifact delivery and usage accounting.
        footer = tool_events.format_artifact_footer(_request_ctx.drain_artifacts(), "".join(shown))
        if footer:
            yield run_events.Notice(kind="artifacts", text=footer, legacy=footer)

    async def _exchange(self, proc, prompt, cwd, usage, registry=None, running=None):
        registry = self.registry if registry is None else registry
        typed = _typed_exchange.get()

        async def send(message):
            proc.stdin.write((json.dumps(message) + "\n").encode())
            await proc.stdin.drain()

        async def read():
            line = await proc.stdout.readline()
            if not line:
                raise RuntimeError("Codex stopped unexpectedly. Check codex login status and available usage.")
            return json.loads(line)

        async def request(id_, method, params):
            await send({"id": id_, "method": method, "params": params})
            while True:
                msg = await read()
                if msg.get("id") == id_ and "method" not in msg:
                    if "error" in msg:
                        # Raw protocol errors can echo config or prompt contents.
                        raise RuntimeError(f"Codex rejected {method}. Check CLI version, login and model availability.")
                    return msg["result"]
                if "id" in msg and "method" in msg:
                    await send({"id": msg["id"], "error": {"code": -32601, "message": "Unsupported by Hubzoid"}})

        await request(1, "initialize", {"clientInfo": {"name": "hubzoid", "version": __version__}, "capabilities": {"experimentalApi": True}})
        await send({"method": "initialized", "params": {}})
        # Gated tools this caller may not use are left out, the same decision
        # the access guard makes at call time (Codex does not consult is_enabled).
        from .access.guard import visible_map
        vis = visible_map(registry)
        shown = {n: t for n, t in registry.items() if vis[n]}
        params = {"cwd": cwd, "ephemeral": True, "environments": [],
                  "selectedCapabilityRoots": [], "runtimeWorkspaceRoots": [],
                  "approvalPolicy": "never", "sandbox": "read-only",
                  "baseInstructions": self.instructions, "developerInstructions": "",
                  "dynamicTools": [{"type": "function", "name": t.name,
                    "description": t.description, "inputSchema": t.params_json_schema}
                    for t in shown.values()], "allowProviderModelFallback": False}
        slot = _request_ctx.native_session() if self.turn_model else None
        chosen = getattr(slot, "model", None) if slot is not None else None
        model = (chosen.partition("codex-local/")[2] or chosen) if chosen else self.model
        if model:
            params["model"] = model
        started = await request(2, "thread/start", params)
        thread = started["thread"]["id"]
        usage["model"] = started.get("model")
        from .access.identity import current_identity
        ident = current_identity()
        identity = f"[Session context] Caller: {ident.user or 'automated run'}; surface: {ident.surface}. The Codex login is infrastructure, not the end user.\n\n"
        inputs = [{"type": "text", "text": identity + prompt, "text_elements": []}]
        if self.hub_dir:
            from .vision_inject import openai_input
            data = openai_input(prompt, self.hub_dir, _request_ctx.get_chat_id(), enabled=self.vision[0], max_edge=self.vision[1], max_images=self.vision[2])
            if isinstance(data, list):
                inputs.extend({"type": "image", "url": b["image_url"]} for b in data[0]["content"] if b["type"] == "input_image")
        turn_params = {"threadId": thread, "input": inputs}
        if self.output_schema is not None:
            turn_params["outputSchema"] = self.output_schema
        if self.effort:
            turn_params["effort"] = self.effort
        # Reasoning summaries, shown like Claude's thinking (SHOW_THINKING).
        think = None
        if typed and self.thinking_mode in ("indicator", "full"):
            from .factory_claude import _ThinkStream

            think = _ThinkStream(self.thinking_mode)
            turn_params["summary"] = "auto"
        reasoning_signalled = False
        # Events can precede the turn/start response, so consume both in one loop.
        await send({"id": 3, "method": "turn/start", "params": turn_params})
        calls = 0
        saw_delta = set()
        try:
            while True:
                msg = await read()
                method = msg.get("method")
                p = msg.get("params", {})
                if "error" in msg and msg.get("id") == 3:
                    raise RuntimeError("Codex could not start the turn. Check login, model availability and usage limits.")
                if p.get("threadId", thread) != thread:
                    raise RuntimeError("Codex returned an unexpected thread identity.")
                if method in ("item/started", "item/completed"):
                    _guard(p.get("item"), running)
                if method == "item/tool/call":
                    calls += 1
                    from . import budgets
                    if calls > budgets.cap_turns(self.max_turns):
                        raise RuntimeError("Codex reached the configured tool-call limit.")
                    name, arguments = p.get("tool"), p.get("arguments", {})
                    tool = shown.get(name) if not p.get("namespace") else None
                    finished = None
                    if tool is None:
                        # Not offered to this caller: answered like an unknown tool
                        # and not shown, so its existence is not disclosed.
                        result, success = "Tool is not available in this hub.", False
                        # Logged as a refusal, as the Claude runtime logs it.
                        from . import audit_log
                        if audit_log.enabled():
                            tool_name = f"{p['namespace']}.{name}" if p.get("namespace") else str(name or "")
                            audit_log.tool_call(tool=tool_name, hub_dir=self.hub_dir, decision="deny",
                                                reason="not offered", arguments=arguments)
                    else:
                        from agents import RunConfig
                        from agents.tool_context import ToolContext
                        args_json = json.dumps(arguments)
                        ctx = ToolContext(context=None, tool_name=name, tool_call_id=p["callId"], tool_arguments=args_json, run_config=RunConfig())
                        _request_ctx.record_tool_call(name, arguments)
                        display = tool_events.format_call(name, arguments, mode=self.tool_mode)
                        call_id = str(p.get("callId") or "")
                        if typed:
                            if think is not None and display:
                                closing = think.visible("")
                                if closing:
                                    yield run_events.ReasoningEnd(legacy=closing)
                            reasoning_signalled = False
                            yield run_events.ToolCall(id=call_id, name=name, args=arguments, legacy=display)
                        elif display:
                            yield display
                        try:
                            result = await tool.on_invoke_tool(ctx, args_json)
                            success = not tool_events.failed_output(result)
                        except Exception:
                            result, success = _TOOL_FAILED, False
                            log.exception("Codex tool %s failed", name)
                        # 1.0.x printed nothing for a Codex tool result, failed or not.
                        finished = run_events.ToolResult(id=call_id, name=name, ok=success,
                                                         message=None if success else run_events.TOOL_FAILED,
                                                         card=_request_ctx.take_card(result, call_id=call_id, tool=name)
                                                         if success else None)
                    if not isinstance(result, str):
                        result = json.dumps(result, default=str)
                    if tool is not None:
                        # For an eval's result preview; a no-op in chat.
                        _request_ctx.record_tool_result(call_id, result)
                    await send({"id": msg["id"], "result": {"contentItems": [{"type": "inputText", "text": result}], "success": success}})
                    if typed and finished is not None:
                        yield finished
                elif "id" in msg and method:
                    # No native approvals, elicitation or unconfigured callbacks.
                    await send({"id": msg["id"], "error": {"code": -32601, "message": "Unsupported by Hubzoid"}})
                elif method == "item/reasoning/summaryTextDelta":
                    if think is not None:
                        thought = p.get("delta") or ""
                        chunk = think.thinking(thought)
                        text = thought if self.thinking_mode == "full" else ""
                        if chunk or text or not reasoning_signalled:
                            reasoning_signalled = True
                            yield run_events.ReasoningDelta(text=text, legacy=chunk)
                elif method == "item/agentMessage/delta":
                    saw_delta.add(p.get("itemId"))
                    if think is not None and p.get("delta"):
                        closing = think.visible("")
                        if closing:
                            yield run_events.ReasoningEnd(legacy=closing)
                        reasoning_signalled = False
                    yield p.get("delta", "")
                elif method == "item/completed":
                    item = p.get("item", {})
                    if item.get("type") == "agentMessage" and item.get("id") not in saw_delta:
                        if think is not None and item.get("text"):
                            closing = think.visible("")
                            if closing:
                                yield run_events.ReasoningEnd(legacy=closing)
                            reasoning_signalled = False
                        yield item.get("text", "")
                elif method == "thread/tokenUsage/updated":
                    total = p.get("tokenUsage", {}).get("total", {})
                    # cached, cache-write and reasoning tokens are parts of the
                    # input and output totals, as the app-server reports them.
                    usage.update(input_tokens=total.get("inputTokens", 0), output_tokens=total.get("outputTokens", 0))
                    for ours, theirs in (("cache_read_tokens", "cachedInputTokens"),
                                         ("cache_write_tokens", "cacheWriteInputTokens"),
                                         ("reasoning_tokens", "reasoningOutputTokens")):
                        if total.get(theirs) is not None:
                            usage[ours] = total[theirs]
                elif method == "turn/completed":
                    turn = p.get("turn") or {}
                    # An item sent only here counts too. Native tools first, so an
                    # unknown item before one can't hide it.
                    items = [i for i in turn.get("items") or [] if isinstance(i, dict)]
                    for item in sorted(items, key=lambda i: str(i.get("type")) not in _NATIVE_ITEMS):
                        _guard(item, running)
                    if think is not None:
                        closing = think.close()
                        if closing:
                            yield run_events.ReasoningEnd(legacy=closing)
                    if turn.get("status") != "completed":
                        raise CodexTurnError("Codex turn failed or was interrupted. Check login, model availability and usage limits.",
                                             _turn_error_kind(turn))
                    break
        except Exception:
            # A failed turn closes an open thinking block first, so the error
            # never reads as part of the reasoning.
            if think is not None:
                closing = think.close()
                if closing:
                    yield run_events.ReasoningEnd(legacy=closing)
            raise


def _reset_quietly(var, token) -> None:
    """Reset a ContextVar set inside a generator. A generator the event loop
    finalises (never exhausted or closed by its consumer) runs in another
    context, where the token no longer applies and the value is moot."""
    try:
        var.reset(token)
    except ValueError:
        pass


def _combine_usage(records):
    from .usage import estimate_cost
    # A call that failed before reporting tokens names no model and costs nothing.
    records = [row for row in records if "input_tokens" in row or "output_tokens" in row] or records
    models = {row.get("model") for row in records}
    costs = [estimate_cost(row.get("model"), row.get("input_tokens"), row.get("output_tokens")) for row in records]
    out = {
        "model": next(iter(models)) if len(models) == 1 else None,
        "input_tokens": sum(row.get("input_tokens", 0) for row in records),
        "output_tokens": sum(row.get("output_tokens", 0) for row in records),
        "cost_usd": sum(costs) if all(cost is not None for cost in costs) else None,
    }
    for key in ("cache_read_tokens", "cache_write_tokens", "reasoning_tokens"):
        if any(key in row for row in records):
            out[key] = sum(int(row.get(key) or 0) for row in records)
    return out


def _persist_refreshed_auth(original: Path, temporary: Path, initial: bytes) -> None:
    """Retain a CLI token refresh without overwriting a concurrent operator login.

    This is the operator's chosen Codex credential store, never a hub credential.
    File contents are never logged or sent to the model.
    """
    from . import _file_lock
    try:
        updated = temporary.read_bytes()
        if updated == initial:
            return
        with (original.parent / ".hubzoid-auth-refresh.lock").open("a") as lock:
            _file_lock.lock(lock)
            if original.read_bytes() != initial:
                return
            fd, name = tempfile.mkstemp(prefix=".hubzoid-auth-", dir=original.parent)
            try:
                with os.fdopen(fd, "wb") as dest:
                    dest.write(updated)
                os.replace(name, original)
            finally:
                Path(name).unlink(missing_ok=True)
    except OSError:
        log.warning("Codex refreshed its login but could not save it; run codex login again before credentials expire.")


def _flatten(values, prefix=""):
    for key, value in values.items():
        key = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            yield from _flatten(value, key)
        else:
            yield key, value


async def _stop(proc):
    if proc.returncode is not None:
        return
    if os.name == "nt":
        from ._process_tree import stop_windows_tree
        await asyncio.to_thread(stop_windows_tree, proc)
        await proc.wait()
        return
    # killpg(1) means kill(-1): every process this user owns.
    if type(proc.pid) is not int or proc.pid <= 1:
        proc.kill()
        await proc.wait()
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        await asyncio.wait_for(proc.wait(), timeout=5)
    except ProcessLookupError:
        pass
    except asyncio.TimeoutError:
        os.killpg(proc.pid, signal.SIGKILL)
        await proc.wait()


def build_codex_runtime(hub_dir, *, extra_tools=None, max_turns=None, model_override=None):
    from . import access, connections, memory, settings
    from .factory import HubContext, _compose_instructions, _load_skills_and_delegates, _with_core_skills, _add_curator_tool, _add_jev_tool, load_mcp_servers
    from .loaders import agents, knowledge, tools_local, mcp
    from .tools import make_all
    hub_dir = Path(hub_dir).resolve()
    config = settings.load(hub_dir)
    main = agents.load_main(hub_dir)
    model = model_override or config.model or main.spec.model or "codex-local"
    skills, delegates = _load_skills_and_delegates(hub_dir, model)
    session = memory.make_session_id()
    ctx = HubContext(hub_dir=hub_dir, output_dir=memory.session_output_dir(hub_dir, session), session_id=session,
                     settings=config, skills=_with_core_skills(skills), knowledge=knowledge.load_all(hub_dir), delegates=delegates)
    connections.attach(ctx)
    from .apps import cards
    registry = cards.wrap(hub_dir, access.apply(hub_dir, {**make_all(ctx), **tools_local.load_all(hub_dir),
                                                          **(extra_tools or {})}))
    _add_curator_tool(ctx, registry, access)
    _add_jev_tool(ctx, registry, access)
    from . import hitl, tool_fakes
    # evals: fake tool results (and stand-ins for faked tools not connected yet), inert otherwise
    registry = tool_fakes.wrap_registry(registry, stand_ins=True)
    # Approval rules apply before a fake; the tools they add (ask_question) are faked too.
    registry = tool_fakes.wrap_added(registry, hitl.equip(hub_dir, registry))
    from . import handover
    base_registry = dict(registry)
    for delegate in delegates:
        scoped = {n: base_registry[n] for n in handover.scoped_tool_names(delegate.spec.tools, list(base_registry))}
        from agents import FunctionTool
        async def invoke(_ctx, args, loaded=delegate, tools=scoped):
            child = CodexRuntime(name=loaded.spec.name, instructions=loaded.instructions,
                                 registry=tools, model_setting=loaded.spec.model,
                                 hub_dir=hub_dir, max_turns=max_turns, tool_mode="off")
            result = await child.run(json.loads(args)["task"])
            if child.last_error:
                raise child.last_error
            return result
        from .access.guard import run_checked

        # A delegate is a tool like any other: the per-call check (and an
        # embedding app's tool limit) applies to calling it.
        registry[handover.tool_name(delegate.spec.name)] = run_checked(FunctionTool(
            name=handover.tool_name(delegate.spec.name), description=delegate.spec.description,
            params_json_schema={"type": "object", "properties": {"task": {"type": "string"}}, "required": ["task"], "additionalProperties": False}, on_invoke_tool=invoke), hub_dir)
    return CodexRuntime(name=main.spec.name, instructions=_compose_instructions(main.instructions, ctx, backend="codex-local"),
                        registry=registry, model_setting=model, hub_dir=hub_dir,
                        max_turns=max_turns, tool_mode=config.show_tools,
                        mcp_servers=load_mcp_servers(mcp.load_all_raw(hub_dir)),
                        vision=(config.vision_enabled, config.vision_max_edge, config.vision_max_images), effort=config.reasoning_effort,
                        personal_mcp=True, thinking_mode=config.thinking_mode, turn_model=True)


async def _read_only_tools(server) -> dict:
    """{tool name: readOnlyHint} as the MCP server declares it (a hint the
    builder can choose to trust with ``ask: writes``)."""
    try:
        listed = await server.list_tools()
    except Exception:  # noqa: BLE001 - no hints: every tool counts as a write
        return {}
    out: dict = {}
    for tool in listed or []:
        hints = getattr(tool, "annotations", None)
        if hints is not None and getattr(hints, "readOnlyHint", None) is not None:
            out[tool.name] = bool(hints.readOnlyHint)
    return out
