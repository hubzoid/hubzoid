"""Every event and field Hubzoid's usage telemetry may send.

This table is the contract. ``clean`` drops any field it does not list, turns
a value outside a field's list into ``other`` and cuts strings to 64
characters. docs/telemetry.md lists the same events and fields, and a test
checks they match.
"""
from __future__ import annotations

import re

SCHEMA_VERSION = 1
MAX_STRING = 64

DURATIONS = ("under_1s", "1_5s", "5_30s", "30s_2m", "2_10m", "over_10m")
PEOPLE = ("0", "1", "2_5", "6_20", "21_plus")
OUTCOMES = ("ok", "error", "cancelled", "stopped")
RUN_KINDS = ("chat", "workflow", "task", "eval")
TRIGGERS = ("chat", "schedule", "manual", "event", "mcp", "eval", "api", "tool", "cli", "console", "ci")
SURFACES = ("web", "api", "slack", "whatsapp", "telegram", "email", "mcp", "workflow", "github")
RUNTIMES = ("claude-local", "codex-local", "litellm", "bedrock")
PROVIDERS = ("anthropic", "openai", "openrouter", "bedrock", "azure", "gemini", "vertex_ai", "groq",
             "mistral", "deepseek", "xai", "ollama", "together_ai", "fireworks_ai",
             # LiteLLM prefixes builders use for local and other hosted models
             "ollama_chat", "lm_studio", "hosted_vllm", "litellm_proxy", "cerebras", "sambanova",
             "nvidia_nim", "perplexity", "huggingface", "dashscope", "moonshot", "zai", "cohere",
             "deepinfra", "github_copilot")
MODEL_KINDS = ("claude-local", "codex-local", "openrouter", "anthropic", "openai", "bedrock")
MILESTONES = ("installed", "first_run", "first_page_opened", "first_message_sent", "first_answer",
              "first_answer_own_material", "first_correction_saved", "first_schedule_ran",
              "first_teammate_added")
# The web app's pages, by kind (webapp.SHELL_PATHS and the Console at /portal/).
PAGES = ("chat", "shared", "sign_in", "account", "workspace", "console")
OSES = ("darwin", "linux", "windows")
ARCHES = ("x86_64", "arm64", "aarch64", "amd64")
DISTROS = ("ubuntu", "debian", "alpine", "fedora", "rhel", "centos", "amzn", "arch", "rocky", "almalinux",
           "opensuse", "opensuse-leap", "nixos", "wolfi", "chainguard")
INSTALL_METHODS = ("pip", "uv", "pipx", "uv_tool", "poetry", "conda", "editable")
HOSTINGS = ("railway", "render", "fly", "heroku", "cloud_run", "ecs", "lambda", "azure_app_service",
            "kubernetes", "github_codespaces", "gitpod", "github_actions",
            # No provider marker: another CI service, a container, a laptop or desktop
            "ci", "docker", "local")
CALLERS = ("claude_code", "codex", "cursor", "vscode", "terminal")
STOP_REASONS = ("stopped",)
CASE_STAGES = ("case", "judge")

# Field kinds: ("enum", values) · "bool" · "count" · "seconds" · "uuid" · "version"
# · "day" · "code_location" · "check_ids" (doctor check ids such as ``hub.agents_md``:
# names fixed in Hubzoid's code, never a hub's content) · ("list", {field: kind}) for a
# list of small records.
COMMON: dict[str, object] = {
    "schema": "count",
    "hubzoid_version": "version",
    "python": "version",
    "os": ("enum", OSES),
    "arch": ("enum", ARCHES),
    "os_version": "version",
    "distro": ("enum", DISTROS),
    "install_method": ("enum", INSTALL_METHODS),
    "container": "bool",
    "hosting": ("enum", HOSTINGS),
    "project_id": "uuid",
    "mode": ("enum", ("local", "hosted")),
    "internal": "bool",
    "ci": "bool",
}

# On an event that stands for repeats (fold.py): how many, and the slowest.
# Its other numbers are then totals. Absent means one event.
FOLD = {"count": "count", "seconds_max": "seconds"}

EVENTS: dict[str, dict[str, object]] = {
    "cli_command": {
        "command": "command",
        "subcommand": "command",
        "duration": ("enum", DURATIONS),
        "seconds": "seconds",
        "outcome": ("enum", OUTCOMES),
        "error_type": "error_type",
        "error_where": "code_location",
        "error_line": "count",
        "failed_checks": "check_ids",
        "caller": ("enum", CALLERS),
        **FOLD,
        "model_kind": ("enum", MODEL_KINDS),
        "key_saved": "bool",
        "interactive": "bool",
    },
    "hub_started": {
        "agents": "count",
        "skills": "count",
        "workflows": "count",
        "schedules": "count",
        "evals": "count",
        "knowledge_files": "count",
        "connectors": "count",
        "tools": "count",
        "runtime": ("enum", RUNTIMES),
        "provider": ("enum", PROVIDERS),
        "sign_in": "bool",
        "mcp_server": "bool",
        "postgres": "bool",
        "sandbox": "bool",
        "slack": "bool",
        "whatsapp": "bool",
        "telegram": "bool",
        "email": "bool",
        "gateway": "bool",
        "own_material": "bool",
        "model_ready": "bool",
        "count": "count",
    },
    "page_opened": {
        "page": ("enum", PAGES),
        "count": "count",
    },
    "message_sent": {
        "surface": ("enum", SURFACES),
        "runtime": ("enum", RUNTIMES),
        "provider": ("enum", PROVIDERS),
        "model": "model",
        "attachments": "bool",
        "count": "count",
    },
    "run_finished": {
        "kind": ("enum", RUN_KINDS),
        "trigger": ("enum", TRIGGERS),
        "surface": ("enum", SURFACES),
        "runtime": ("enum", RUNTIMES),
        "provider": ("enum", PROVIDERS),
        "model": "model",
        "outcome": ("enum", OUTCOMES),
        "duration": ("enum", DURATIONS),
        "seconds": "seconds",
        "error_type": "error_type",
        "error_where": "code_location",
        "error_line": "count",
        "tool_calls": "count",
        "cases": "count",
        "cases_failed": "count",
        "cases_errored": "count",
        "cases_answered": "count",
        "judge_errors": "count",
        "case_errors": ("list", {"stage": ("enum", CASE_STAGES), "error_type": "error_type",
                                 "error_where": "code_location", "count": "count"}),
        **FOLD,
    },
    "hub_stopped": {
        "uptime": "seconds",
        "runs": "count",
        "reason": ("enum", STOP_REASONS),
        "count": "count",
    },
    "milestone": {
        "name": ("enum", MILESTONES),
    },
    "daily_summary": {
        "day": "day",
        "people": ("enum", PEOPLE),
        "chat_turns": "count",
        "chat_errors": "count",
        "workflow_calls": "count",
        "workflow_errors": "count",
        "scheduled_calls": "count",
        "mcp_calls": "count",
        "eval_calls": "count",
        "changes_applied": "count",
        "changes_rejected": "count",
        "active_hours": "count",
        "median_first_token_ms": "count",
        "median_chat_seconds": "seconds",
        "tokens": ("list", {"provider": ("enum", PROVIDERS), "model": "model",
                            "input": "count", "output": "count", "cache_read": "count"}),
    },
}

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_VERSION = re.compile(r"^[0-9][0-9A-Za-z.+-]{0,31}$")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NAME = re.compile(r"^[a-z][a-z0-9-]{0,40}$")
_ERROR = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_WHERE = re.compile(r"^hubzoid(\.[a-z_][a-z0-9_]*){0,8}:[A-Za-z_][A-Za-z0-9_]{0,63}$")
_MAX_SECONDS = 366 * 24 * 3600  # a day's folded total can pass a week
_MAX_COUNT = 10_000_000
_MAX_LIST = 50
# Every doctor check id Hubzoid's code defines (hubzoid/doctor.py; a test keeps
# them in step). A check a hub names itself (an eval case, a hub.manifest.yaml
# probe) goes as its kind only. Any other id goes as "other".
DOCTOR_CHECKS = frozenset({
    "access.restricted", "access.who", "agents.mode", "auth.bridge_keys", "auth.chat_signin",
    "auth.google_merge", "backup.age", "config.layers", "connectors.files", "data.dir", "db.hub",
    "db.network_fs", "db.operational", "db.read", "deployment.key", "deps.sqlite", "deps.versions", "email.delivery",
    "evals.quality", "exposure.bind", "exposure.local_mode", "files.s3", "get_started", "guardrails.model",
    "hub.agents_md", "hub.dir", "hub.env", "identity.resolver", "learning.store", "mcp.access_group", "model.answers", "model.credentials",
    "model.reasoning_effort",
    "runner.config", "runner.timeouts", "runtime.build", "runtime.codex_login", "schedule.tasks",
    "scheduler.health", "secrets.blank", "secrets.deployment", "secrets.hub", "secrets.missing",
    "secrets.names", "secrets.overrides", "secrets.restricted", "secrets.store", "settings.files",
    "settings.values", "telemetry.usage", "tools.legacy_management_flag", "tools.schemas", "ui.mode",
    "ui.openwebui_data", "ui.openwebui_extra", "ui.retired_setting", "workflows.definitions",
    "eval.case", "probe.check"})
_HUB_NAMED = {"eval": "eval.case", "probe": "probe.check"}
_MAX_CHECKS = 20


def fields(event: str) -> dict[str, object]:
    return {**COMMON, **EVENTS[event]}


def clean(event: str, props: dict) -> dict:
    """Only listed fields, each made safe. Never raises for odd values."""
    spec = fields(event)
    out: dict = {}
    for key, kind in spec.items():
        if key not in props or props[key] is None:
            continue
        value = _value(kind, props[key])
        if value is not None:
            out[key] = value
    return out


def _value(kind, value):
    if isinstance(kind, tuple) and kind[0] == "enum":
        text = str(value).strip().lower()
        return text if text in kind[1] else "other"
    if isinstance(kind, tuple) and kind[0] == "list":
        if not isinstance(value, (list, tuple)):
            return None
        rows = []
        for item in list(value)[:_MAX_LIST]:
            if isinstance(item, dict):
                row = {k: _value(sub, item[k]) for k, sub in kind[1].items() if item.get(k) is not None}
                row = {k: v for k, v in row.items() if v is not None}
                if row:
                    rows.append(row)
        return rows
    if kind == "bool":
        return bool(value) if isinstance(value, (bool, int)) else None
    if kind == "count":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return max(0, min(int(value), _MAX_COUNT))
    if kind == "seconds":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
            return None
        return round(max(0.0, min(float(value), _MAX_SECONDS)), 1)
    if kind == "check_ids":
        if not isinstance(value, (list, tuple)):
            return None
        named = [_HUB_NAMED.get(v.split(".", 1)[0], v) for v in value if isinstance(v, str)]
        ids = [v if v in DOCTOR_CHECKS else "other" for v in named]
        return list(dict.fromkeys(ids))[:_MAX_CHECKS] or None
    if kind == "code_location":
        text = str(value)
        return text if len(text) <= 160 and _WHERE.match(text) else None
    if kind == "uuid":
        text = str(value).lower()
        return text if _UUID.match(text) else None
    if kind == "version":
        text = str(value)
        return text if _VERSION.match(text) else "other"
    if kind == "day":
        text = str(value)
        return text if _DAY.match(text) else None
    if kind == "command":
        text = str(value).strip().lower()
        return text if _NAME.match(text) else "other"
    if kind == "error_type":
        text = str(value)
        return text if _ERROR.match(text) else "other"
    if kind == "model":
        return model_family(value)
    return None


# ---- value helpers used by the hooks ----------------------------------------------

def duration(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    s = float(seconds)
    for limit, name in ((1, "under_1s"), (5, "1_5s"), (30, "5_30s"), (120, "30s_2m"), (600, "2_10m")):
        if s < limit:
            return name
    return "over_10m"


def people(count: int) -> str:
    if count <= 0:
        return "0"
    if count == 1:
        return "1"
    if count <= 5:
        return "2_5"
    if count <= 20:
        return "6_20"
    return "21_plus"


# Dependencies whose exception class names are safe to send. A builder's own
# connector or tool can name a class after a company or a project, so any
# other class becomes "other".
_KNOWN_MODULES = ("hubzoid", "httpx", "httpcore", "anthropic", "openai", "litellm", "sqlalchemy",
                  "dbos", "pydantic", "pydantic_core", "claude_agent_sdk", "agents", "mcp", "asyncio",
                  "concurrent", "json", "ssl", "socket", "subprocess", "typer", "click", "uvicorn",
                  "starlette", "fastapi", "psycopg", "sqlite3", "botocore", "boto3", "yaml")


def error_type(error: BaseException | type | None) -> str | None:
    if error is None:
        return None
    cls = error if isinstance(error, type) else type(error)
    module = (getattr(cls, "__module__", "") or "").split(".")[0]
    if module == "builtins" or module in _KNOWN_MODULES:
        return cls.__name__
    return "other"


def error_location(error: BaseException | None) -> tuple[str | None, int | None]:
    """Where in Hubzoid's own code an error surfaced: the deepest traceback
    frame in a ``hubzoid.*`` module, as ("module:function", line). Code
    location only, never a message or a variable. Hub files loaded as
    modules (``_hubzoid_wf_*``, ``hubzoid_restricted_*``) never match.
    (None, None) when the error has no traceback through Hubzoid."""
    if error is None:
        return None, None
    try:
        tb = getattr(error, "__traceback__", None)
        found: tuple[str | None, int | None] = (None, None)
        steps = 0
        while tb is not None and steps < 200:
            frame = tb.tb_frame
            module = str(frame.f_globals.get("__name__") or "")
            func = frame.f_code.co_name
            if (module == "hubzoid" or module.startswith("hubzoid.")) and not func.startswith("<"):
                where = f"{module}:{func}"
                if _WHERE.match(where):
                    found = (where, int(tb.tb_lineno))
            tb = tb.tb_next
            steps += 1
        return found
    except Exception:  # noqa: BLE001
        return None, None


def runtime_of(model_setting: str | None) -> str | None:
    """The runtime a hub's MODEL setting selects."""
    low = (model_setting or "").strip().lower()
    if not low:
        return None
    if low in ("claude-local", "codex-local"):
        return low
    if low.startswith("bedrock/"):
        return "bedrock"
    return "litellm"


def resolve_model(raw: str | None) -> tuple[str | None, str | None]:
    """(provider, model family) for a model id, such as ("openrouter",
    "claude-sonnet-4") for openrouter/anthropic/claude-sonnet-4.5. The
    provider is LiteLLM's prefix when it is one we list; a bare Claude or GPT
    id is anthropic or openai, as LiteLLM routes it. The family comes from
    fixed words and version digits only (``model_family``), so a custom
    deployment or fine-tune name never leaves."""
    if not raw:
        return None, None
    low = str(raw).strip().lower()
    if low in ("claude-local", "codex-local"):
        return ("anthropic" if low == "claude-local" else "openai"), low
    if low.startswith("litellm/"):  # the Agents SDK's own prefix
        low = low[len("litellm/"):]
    family = model_family(low)
    prefix = low.split("/", 1)[0] if "/" in low else None
    if prefix in PROVIDERS:
        return prefix, family
    if family.startswith("claude"):
        return "anthropic", family
    if family.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai", family
    return None, family


# Coarse model families: a fixed word, plus version digits where the name has
# them. Checked in order against the id's last part (and a Bedrock id's dotted
# name), never echoing anything else of it.
_CLAUDE = re.compile(r"claude-(?:(\d)(?:[.-]\d)?-)?(opus|sonnet|haiku)(?:-(\d)(?=[.-]|$))?")
_GPT = re.compile(r"(?<![a-z0-9])gpt-?(\d(?:\.\d)?)(o)?(?:-(mini|nano|pro|turbo))?(?![a-z0-9.])")
_O_SERIES = re.compile(r"(?<![a-z0-9])(o[1-9])(?:-(mini|pro))?(?![a-z0-9])")
_GEMINI = re.compile(r"gemini-(\d(?:\.\d)?)-(flash-lite|flash|pro)")
_WORDS = ("gpt-oss", "claude", "gemini", "gemma", "llama", "mixtral", "codestral", "devstral", "magistral",
          "ministral", "mistral", "qwen", "deepseek", "grok", "kimi", "glm", "minimax", "command", "nova",
          "titan", "jamba", "sonar", "phi")
_WORD = re.compile(r"(?<![a-z])(" + "|".join(re.escape(w) for w in _WORDS) + r")")


def model_family(raw) -> str:
    """The coarse family of a model id: ``claude-sonnet-4``, ``gpt-5-mini``,
    ``o3``, ``gemini-2.5-flash``, ``llama``, ``claude-local``... Anything
    else is ``other``. Built only from the words and digits above, so the
    result never holds a custom name."""
    text = str(raw or "").strip().lower()
    if text in ("claude-local", "codex-local"):
        return text
    name = text.rsplit("/", 1)[-1][:120]
    found = _CLAUDE.search(name)
    if found:
        major = found.group(3) or found.group(1)
        return f"claude-{found.group(2)}" + (f"-{major}" if major else "")
    if "gpt-oss" not in name:
        found = _GPT.search(name)
        if found:
            return f"gpt-{found.group(1)}{found.group(2) or ''}" + (f"-{found.group(3)}" if found.group(3) else "")
    found = _O_SERIES.search(name)
    if found:
        return found.group(1) + (f"-{found.group(2)}" if found.group(2) else "")
    found = _GEMINI.search(name)
    if found:
        return f"gemini-{found.group(1)}-{found.group(2)}"
    found = _WORD.search(name)
    return found.group(1) if found else "other"
