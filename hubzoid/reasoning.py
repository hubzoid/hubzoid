"""Translate one hub-level REASONING_EFFORT knob onto each backend.

The levels are low, medium, high, xhigh and max. OpenAI/Azure reasoning models
and other LiteLLM models get it as `reasoning_effort`, Codex as the turn's
`effort`; those providers can refuse a level a model lacks. Claude through
Claude Code (claude-local, Bedrock) takes it twice: as its own effort setting,
which Claude Code clamps to the nearest level the model offers below it, and as
a thinking token budget for older models that only think with a budget. Unset (None) means hubzoid passes nothing and the model's own
default applies: Azure keeps its built-in default effort, Claude runs at its
own default.
"""
from __future__ import annotations

EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Level -> Claude thinking budget, for models that think only with a budget
# (Claude Code treats a budget as plain "thinking on" on adaptive-thinking
# models, where the effort setting decides the depth). xhigh and max reuse
# high's budget: those older models stop at high, as Claude does for a level
# a model lacks.
_CLAUDE_BUDGET = {"low": 4_000, "medium": 12_000, "high": 24_000, "xhigh": 24_000, "max": 24_000}


class InvalidEffort(ValueError):
    """A reasoning effort that isn't one of EFFORTS."""


def invalid_message(raw: str, name: str = "REASONING_EFFORT") -> str:
    """The one wording for a level hubzoid doesn't know."""
    return (f"{name}={raw.strip()!r} is not a reasoning effort. "
            f"Use {', '.join(EFFORTS[:-1])} or {EFFORTS[-1]}.")


def normalize(raw: str | None) -> str | None:
    """Canonicalise an effort to one of EFFORTS, or None for unset/invalid.
    `parse` raises on an invalid value instead."""
    if not raw or not raw.strip():
        return None
    value = raw.strip().lower()
    return value if value in EFFORTS else None


def parse(raw: str | None, name: str = "REASONING_EFFORT") -> str | None:
    """Like `normalize`, but a set value that isn't a level raises InvalidEffort."""
    value = normalize(raw)
    if value is None and raw and raw.strip():
        raise InvalidEffort(invalid_message(raw, name))
    return value


def claude_thinking_budget(effort: str | None) -> int | None:
    """Map a canonical effort to a Claude thinking token budget."""
    if not effort:
        return None
    return _CLAUDE_BUDGET.get(effort)


# How much of Claude's thinking to surface in the chat stream. Opus 4.7+ already
# thinks by default but returns the text "omitted" (signature-only), so the UI
# shows a dead spinner during the reasoning gap. These modes control what we do
# about that:
#   off       -> surface nothing (legacy behaviour; a REASONING_EFFORT level
#                still sets the effort and its budget, with no display).
#   indicator -> show a content-free "Thinking…" panel for the duration of the
#                reasoning, without exposing the reasoning text. Default.
#   full      -> stream the model's summarized reasoning text into the panel.
THINKING_MODES = ("off", "indicator", "full")


def normalize_thinking(raw: str | None) -> str:
    """Canonicalise SHOW_THINKING to off|indicator|full (default: indicator).

    Friendly aliases: true/text/on/reasoning -> full; false/none/no/0/disabled
    -> off. Unset or unrecognised -> indicator (fix the dead gap, expose nothing).
    """
    if raw is None:
        return "indicator"
    value = raw.strip().lower()
    if value in THINKING_MODES:
        return value
    if value in ("true", "text", "on", "yes", "reasoning"):
        return "full"
    if value in ("false", "none", "no", "0", "disabled"):
        return "off"
    return "indicator"


# How tool-call activity is surfaced in the chat stream. Independent of
# SHOW_THINKING; mirrors its off|x|y shape:
#   compact -> the chat app's own tool-call rows (`tool_events.ToolActivity`):
#              a status line while a call runs, a ✓/✗ row when it finishes,
#              folded into one "Explored …" line (Slack and the messaging
#              surfaces strip them). Default — keeps provenance without
#              burying the answer.
#   full    -> the legacy inline `> ↳ **tool** \`args\`` blockquote on every
#              surface (verbose; useful for debugging).
#   off     -> emit nothing.
TOOL_MODES = ("off", "compact", "full")


def normalize_tools(raw: str | None) -> str:
    """Canonicalise SHOW_TOOLS to off|compact|full (default: compact).

    Aliases: false/none/no/0/hide/hidden/disabled -> off;
    true/on/yes/dropdown/details -> compact;
    inline/legacy/blockquote/verbose -> full. Unset/unrecognised -> compact.
    """
    if raw is None:
        return "compact"
    value = raw.strip().lower()
    if value in TOOL_MODES:
        return value
    if value in ("false", "none", "no", "0", "hide", "hidden", "disabled"):
        return "off"
    if value in ("true", "on", "yes", "dropdown", "details"):
        return "compact"
    if value in ("inline", "legacy", "blockquote", "verbose"):
        return "full"
    return "compact"


def claude_thinking_config(effort: str | None, mode: str) -> dict | None:
    """Build the `ClaudeAgentOptions.thinking` dict for a mode + effort.

    Returns None for 'off' (the caller may fall back to the legacy
    `max_thinking_tokens` knob). For indicator/full we request
    `display="summarized"` so the SDK streams `thinking_delta` events we can
    surface — without it, Opus 4.7+ returns signature-only (empty) thinking and
    the panel never fills. A REASONING_EFFORT level adds its thinking budget,
    for older models that think only with one (newer models treat it as
    "thinking on" and take their depth from the effort setting, which the
    caller passes separately); otherwise the model thinks adaptively.
    """
    if mode == "off":
        return None
    budget = claude_thinking_budget(effort)
    if budget is not None:
        return {"type": "enabled", "budget_tokens": budget, "display": "summarized"}
    return {"type": "adaptive", "display": "summarized"}
