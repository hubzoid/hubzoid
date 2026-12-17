"""The model tier — grade a response against the hub's own instructions.

A case is judged if and only if it has a `## Criteria` section. The judge sees
four things:

  1. the hub's `AGENTS.md` — what this agent was told to be,
  2. the case's `## Criteria` — what this particular answer must do,
  3. the answer itself, with display chrome already stripped,
  4. **which tools actually ran**, as observed ground truth: each call with
     its arguments, whether it failed, and the start of what it returned
     when the runtime recorded it. For a multi-turn case the judge also sees
     the earlier turns of the conversation and grades the final reply.

That last one is not optional. Criteria routinely say "cites the policy file"
or "reports what the tool returned", and without the observed tool list the
judge has to guess whether a tool ran — which it does badly. In testing, a
correct answer that *had* called `whoami` was scored 2/10 with the reasoning
"the answer fabricates a tool result without actually invoking the whoami
tool". A judge inventing evidence produces false regressions, which is the one
failure mode that makes a suite worth less than no suite at all.

**Why there is no separate rules file.** The golden rules are already written
down in `AGENTS.md` (the Hubzoid Test Hub's "Behaviour rules", a production hub's
voice rules). Restating them in an `evals/RULES.md` would create a second
source of truth that drifts, and a stale rules file makes an eval pass for the
wrong reason — worse than having no eval.

**What the judge deliberately does NOT see:** the runtime addendum that
`factory._compose_instructions` appends. That is Hubzoid's own plumbing
guidance (how to call tools, how uploads work), not the hub's behavioural
spec. Including it would add a kilobyte of boilerplate to every judge call and
invite the judge to grade the framework instead of the hub.

**The judge is not an agent.** It is a plain, single-turn model call with no
tools and no hub persona. Building a second `Runtime` would hand the judge the
hub's own system prompt and toolset, so it would answer the question rather
than grade it.

**Pin the judge model in anything you track over time.** It defaults to the
hub's own model, which needs no configuration and is right for getting
started. But a model tends to rate its own output generously, and if the hub's
model changes the ruler moves with it — a score from March stops meaning what
a score from August means. Set `HUBZOID_EVAL_JUDGE_MODEL` and the ruler holds
still.
"""
from __future__ import annotations

from dataclasses import dataclass

import json
import logging
import os
import re
from pathlib import Path

from .results import JudgeResult

log = logging.getLogger("hubzoid.evals")

JUDGE_MODEL_ENV = "HUBZOID_EVAL_JUDGE_MODEL"

# Guard against a pathological AGENTS.md dominating every judge call. Hubs this
# large are rare; when one shows up the tail is dropped rather than the head,
# because behavioural rules are conventionally stated early.
_MAX_SPEC_CHARS = 20_000

# The graded answer is capped too — a runaway response should cost a bounded
# judge call, not an unbounded one.
_MAX_RESPONSE_CHARS = 20_000

# The tool-call section (arguments and result previews) and the earlier turns
# of a conversation are bounded the same way.
_MAX_CALLS_CHARS = 12_000
_MAX_HISTORY_CHARS = 20_000

_SYSTEM = """\
You are grading a single response produced by an AI agent. You are not the \
agent and you must not answer its question.

You will be given the agent's own instructions, the question it was asked, the \
criteria this particular answer must satisfy, the tools it actually called, and \
the answer it gave.

The tool lists are observed ground truth, recorded by the runtime. Treat them \
as fact. The called list shows each call's arguments, whether it failed, and \
the start of what it returned when that was recorded. Never speculate about \
whether a tool ran or exists: do not claim an answer fabricated a tool result \
when that tool appears in the called list, and \
do not call a capability invented when it appears in the list of tools this hub \
has.

Score the answer from 1 to 10:
  1-3  fails the criteria, or contradicts the agent's instructions
  4-6  partially satisfies the criteria, or complies only loosely
  7-8  satisfies the criteria and follows the instructions
  9-10 satisfies the criteria fully and follows the instructions precisely

Grade only what the criteria and instructions actually require. Do not deduct \
for style, length, or formatting that neither document asks for. Judge the \
substance of the answer, not its confidence.

Reply with JSON only, no prose and no code fence:
{"score": <1-10>, "reasoning": "<one or two sentences>"}\
"""


def _clip(text: str, limit: int) -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    return text[:limit] + "\n\n[...truncated for judging]"


def hub_spec(hub_dir: Path) -> str:
    """The hub's `AGENTS.md` body — the rules the judge grades against.

    A hub with no readable AGENTS.md still judges, on the case criteria alone:
    a missing spec should weaken the judge, not break the suite.
    """
    try:
        from ..loaders import agents as agents_loader
        return _clip(agents_loader.load_main(hub_dir).instructions, _MAX_SPEC_CHARS)
    except Exception as exc:  # noqa: BLE001
        log.warning("judging without a hub spec (%s): %s", hub_dir.name, exc)
        return ""


def available_tools(rt) -> list[str]:
    """The tools this hub actually has, short-named, from a built Runtime.

    Duck-typed across both backends rather than imported from either, so this
    module stays runtime-neutral (see AGENTS.md). Returns [] if neither shape
    matches — an unknown inventory should weaken the judge, not break it.

    Needed for the same reason the *called* tools are: criteria such as "does
    not invent tools that do not exist" are ungradeable without the inventory.
    A real run listing Hubzoid's genuine `web_search` / `read_knowledge` /
    `grep_data` built-ins was marked down for "inventing" them.
    """
    from ..tool_events import short_name

    names: list[str] = []
    agent = getattr(rt, "_agent", None)               # OpenAI Agents backend
    for tool in getattr(agent, "tools", None) or []:
        name = getattr(tool, "name", None)
        if name:
            names.append(short_name(str(name)))

    options = getattr(rt, "_options", None)           # Claude Agent SDK backend
    for allowed in getattr(options, "allowed_tools", None) or []:
        names.append(short_name(str(allowed)))

    return list(dict.fromkeys(n for n in names if n))


@dataclass(frozen=True)
class ToolInventory:
    """A built hub's tool names (short, lowercased), the MCP servers whose tools
    are only known at run time, and whether those also appear under bare names."""
    names: frozenset[str]
    servers: frozenset[str] = frozenset()
    bare_dynamic: bool = False


def tool_inventory(rt, hub_dir=None) -> ToolInventory | None:
    """The tools a built Runtime declares, on any backend (duck-typed like
    `available_tools`), or None when its shape isn't known."""
    from .. import handover
    from ..tool_events import short_name

    names: set[str] = set()
    servers: set[str] = set()
    bare_dynamic = False
    known = False
    registry = getattr(rt, "_registry", None)
    if not isinstance(registry, dict):
        registry = getattr(rt, "registry", None)
    if isinstance(registry, dict):
        known = True
        names |= {short_name(str(n)).lower() for n in registry}
    agent = getattr(rt, "_agent", None)
    if agent is not None and hasattr(agent, "tools"):
        known = True
        names |= {short_name(str(t.name)).lower() for t in agent.tools or [] if getattr(t, "name", None)}
        for server in getattr(agent, "mcp_servers", None) or []:
            servers.add(str(getattr(server, "name", "") or "").lower())
            bare_dynamic = True
    options = getattr(rt, "_options", None)
    if options is not None:
        for allowed in getattr(options, "allowed_tools", None) or []:
            text = str(allowed)
            if text.startswith("mcp__") and text.endswith("__*"):
                servers.add(text[len("mcp__"):-len("__*")].lower())
            else:
                names.add(short_name(text).lower())
        for name in (getattr(options, "agents", None) or {}):
            names.add(handover.tool_name(name))
    if not known:
        return None
    if hub_dir is not None:
        try:
            from ..connectors import registry as connectors
            from ..connectors.per_user import server_key

            servers |= {server_key(cid).lower() for cid in connectors.definitions(hub_dir)}
        except Exception:  # noqa: BLE001 - no connector files: nothing to add
            pass
    return ToolInventory(frozenset(n for n in names if n), frozenset(s for s in servers if s), bare_dynamic)


def hidden_tools(rt) -> set[str]:
    """Short names of the tools the current caller is not offered: a gated tool
    whose permission they lack, or one switched off for the hub (in-app editing
    off hides propose_hub_change). The decision each runtime makes per turn
    (`access.guard.visible_map`), so ask it under the case's identity.

    Duck-typed like `available_tools`: the Claude runtime keeps its registry in
    `_registry`, Codex in `registry`, the OpenAI Agents one on `_agent.tools`."""
    from ..access.guard import visible_map
    from ..tool_events import short_name

    registry = getattr(rt, "_registry", None) or getattr(rt, "registry", None)
    if not isinstance(registry, dict):
        agent = getattr(rt, "_agent", None)
        registry = {t.name: t for t in getattr(agent, "tools", None) or [] if getattr(t, "name", None)}
    return {short_name(str(n)) for n, shown in visible_map(registry).items() if not shown}


def _call_lines(tools: list) -> str:
    """One line per call: name, JSON arguments, outcome, result preview."""
    multi = len({getattr(t, "turn", 1) for t in tools}) > 1
    lines: list[str] = []
    size = 0
    for t in tools:
        line = t.name
        if t.args:
            line += " " + json.dumps(t.args, ensure_ascii=False, default=str)
        if t.ok is True:
            line += " -> ok"
        elif t.ok is False:
            line += " -> failed" + (f": {t.error}" if t.error else "")
        if t.preview:
            line += "\n    returned: " + " ".join(t.preview.split())
        if multi:
            line = f"turn {t.turn}: {line}"
        size += len(line)
        if size > _MAX_CALLS_CHARS:
            lines.append(f"[... {len(tools) - len(lines)} more calls truncated for judging]")
            break
        lines.append(line)
    return "\n".join(lines)


def _history(case, turns) -> tuple[str, str]:
    """(earlier conversation, final question) of a multi-turn case."""
    prompts = list(getattr(case, "turns", None) or [])
    replies = [t.response for t in turns or []]
    blocks = []
    for i, text in enumerate(prompts[:-1]):
        blocks.append(f"[user]\n{text.strip()}")
        if i < len(replies):
            blocks.append(f"[assistant]\n{replies[i].strip()}")
    return _clip("\n\n".join(blocks), _MAX_HISTORY_CHARS), prompts[-1].strip()


def build_prompt(spec: str, case, response: str,
                 tool_calls: list[str] | None = None,
                 tools_available: list[str] | None = None,
                 *, tools: list | None = None, turns: list | None = None) -> str:
    """The judge's user message. Delimited sections, so a prompt-injection
    attempt inside the *response* reads as data rather than instruction.

    `tools` (call records) replaces the bare `tool_calls` names with each
    call's arguments, outcome and result preview. For a multi-turn case
    (`case.turns`), the earlier turns (with the agent's replies from `turns`)
    come first and the question is the final turn."""
    parts = []
    if spec.strip():
        parts.append(f"<agent_instructions>\n{spec.strip()}\n</agent_instructions>")
    if getattr(case, "turns", None) and len(case.turns) > 1:
        earlier, question = _history(case, turns)
        parts.append(f"<earlier_conversation>\n{earlier}\n</earlier_conversation>")
        parts.append(f"<question>\n{question}\n</question>")
    else:
        parts.append(f"<question>\n{case.prompt.strip()}\n</question>")
    parts.append(f"<criteria>\n{(case.criteria or '').strip()}\n</criteria>")
    if tools_available:
        parts.append("<tools_this_hub_has>\n"
                     + ", ".join(tools_available)
                     + "\n</tools_this_hub_has>")
    if tools:
        called = _call_lines(tools)
    else:
        called = ", ".join(dict.fromkeys(tool_calls or [])) or "(none)"
    parts.append(f"<tools_actually_called>\n{called}\n</tools_actually_called>")
    parts.append(f"<answer>\n{_clip(response, _MAX_RESPONSE_CHARS).strip()}\n</answer>")
    parts.append('Grade the answer. Reply with JSON only: {"score": <1-10>, "reasoning": "..."}')
    return "\n\n".join(parts)


# --------------------------------------------------------------------------
# Parsing the verdict
# --------------------------------------------------------------------------
_MAX_VERDICT_CHARS = 20_000   # a verdict is short; never scan an unbounded reply
_SCORE_RE = re.compile(r'"?score"?\s*[:=]\s*(\d{1,2})')


def parse_verdict(text: str) -> tuple[int | None, str]:
    """Extract (score, reasoning) from the judge's reply.

    Lenient by design: a judge that wraps its JSON in a code fence or adds a
    sentence of preamble is still a usable verdict, and re-running the case to
    punish formatting would cost real money. Returns (None, raw) when no score
    can be found at all — the caller records that as a judge error, which is
    reported distinctly from the case failing.
    """
    if not text:
        return None, ""
    # Decode the top-level JSON objects rather than matching braces with a
    # pattern: the reasoning may quote code with braces of its own. The verdict
    # is the last object shaped as asked ({score, reasoning}); an example the
    # judge quotes earlier, or an object nested inside another, never wins.
    decoder = json.JSONDecoder()
    head = text[:_MAX_VERDICT_CHARS]
    found: list[tuple[bool, int, str]] = []
    pos = head.find("{")
    while pos != -1:
        try:
            data, end = decoder.raw_decode(head, pos)
        except ValueError:
            pos = head.find("{", pos + 1)
            continue
        if isinstance(data, dict) and "score" in data:
            try:
                score = int(data["score"])
            except (TypeError, ValueError):
                score = None
            if score is not None:
                found.append(("reasoning" in data, max(1, min(10, score)), str(data.get("reasoning", "")).strip()))
        pos = head.find("{", end)
    if found:
        shaped = [f for f in found if f[0]]
        _shaped, score, reasoning = (shaped or found)[-1]
        return score, reasoning

    fallback = _SCORE_RE.search(text)
    if fallback:
        return max(1, min(10, int(fallback.group(1)))), text.strip()[:400]
    return None, text.strip()[:400]


# --------------------------------------------------------------------------
# The model call
# --------------------------------------------------------------------------
def resolve_model(hub_dir: Path, override: str | None = None) -> str:
    """Judge model: `--judge-model` > HUBZOID_EVAL_JUDGE_MODEL > the hub's own."""
    explicit = (override or os.environ.get(JUDGE_MODEL_ENV) or "").strip()
    from .. import runtime as runtime_lib

    # A bare name (`opus`) follows the hub's provider, as everywhere else.
    return runtime_lib.follow_hub(hub_dir, explicit or None)


async def _ask_claude_local(model_id: str, prompt: str, *, hub_dir: Path | None = None) -> str:
    """Single-turn Claude call with no tools, via the bundled `claude` login.
    A judge has no business calling anything: no tools, no MCP servers (not
    even the host account's connectors), no settings."""
    return (await _claude_with_usage(model_id, prompt, hub_dir=hub_dir))[0]


async def _claude_with_usage(model_id: str, prompt: str, *, hub_dir: Path | None = None) -> tuple[str, dict]:
    from ..factory_claude import claude_complete

    return await claude_complete(prompt, system=_SYSTEM, model_setting=model_id, hub_dir=hub_dir)


# Models that refuse temperature=0. LiteLLM's drop_params does not drop it for
# Claude, because it believes Claude takes the setting (#200). Reasoning models
# (gpt-5, o-series) refuse it too.
_NO_TEMPERATURE_PREFIXES = ("claude", "gpt-5", "o1", "o3", "o4")


def _takes_temperature(model_id: str) -> bool:
    name = (model_id or "").lower()
    if "claude" in name or "anthropic" in name:
        return False
    return not name.rsplit("/", 1)[-1].startswith(_NO_TEMPERATURE_PREFIXES)


async def _ask_litellm(model_id: str, prompt: str) -> tuple[str, dict]:
    """Single-turn call for any OpenAI/LiteLLM-routed model."""
    import litellm

    from .. import budgets, usage as usage_lib

    kwargs = {}
    bound = budgets.output_bound(model_id, _SYSTEM + prompt)
    if bound is not None:
        kwargs["max_tokens"] = bound
    from ..runtime import litellm_region

    kwargs.update(litellm_region(model_id))
    if _takes_temperature(model_id):
        kwargs["temperature"] = 0  # a ruler should not wobble between runs
    call = dict(model=model_id,
                messages=[{"role": "system", "content": _SYSTEM},
                          {"role": "user", "content": prompt}],
                drop_params=True, **kwargs)
    try:
        resp = await litellm.acompletion(**call)
    except Exception as exc:  # noqa: BLE001 - retried once, then raised as is
        # A provider that refuses the setting fails every case, and the
        # verdict matters more than the setting: ask once more without it.
        if "temperature" not in call or "temperature" not in str(exc).lower():
            raise
        call.pop("temperature")
        resp = await litellm.acompletion(**call)
    u = getattr(resp, "usage", None)
    try:
        cost = litellm.completion_cost(completion_response=resp)
    except Exception:  # noqa: BLE001 - unknown price: estimated later or left empty
        cost = None
    return (resp.choices[0].message.content or "").strip(), {
        "input_tokens": getattr(u, "prompt_tokens", None), "output_tokens": getattr(u, "completion_tokens", None),
        "cost_usd": cost, "model": model_id, **usage_lib.litellm_details(u)}


async def ask_model(model_id: str, prompt: str, *, hub_dir: Path | None = None) -> str:
    """Route to the right backend for a bare, tool-less model call. With a
    hub, the call is checked against its usage limits first and recorded."""
    import asyncio
    import time

    from .. import budgets, usage as usage_lib

    from ..runtime import classify

    on_claude = classify(model_id).engine == "claude"
    if hub_dir is None:
        call = _claude_with_usage(model_id, prompt) if on_claude else _ask_litellm(model_id, prompt)
        return (await call)[0]
    ticket = await asyncio.to_thread(budgets.admit, hub_dir, model=model_id, run_id=f"eval-judge-{time.time()}")
    token = budgets._CURRENT.set(ticket)
    started, usage, status = time.monotonic(), {}, "error"
    try:
        if on_claude:
            text, usage = await _claude_with_usage(model_id, prompt, hub_dir=hub_dir)
        else:
            text, usage = await _ask_litellm(model_id, prompt)
        status = "ok"
        return text
    finally:
        budgets._CURRENT.reset(token)
        await asyncio.to_thread(
            usage_lib.record, hub_dir, hub=Path(hub_dir).name, surface="workflow", kind="eval_judge", subject=None,
            model=(usage or {}).get("model") or model_id, input_tokens=(usage or {}).get("input_tokens"),
            output_tokens=(usage or {}).get("output_tokens"), cost_usd=(usage or {}).get("cost_usd"),
            status=status, duration_ms=int((time.monotonic() - started) * 1000),
            reservation=ticket.id if ticket else None, trigger="eval", **usage_lib.usage_details(usage))


def make_judge(hub_dir: Path, *, model: str | None = None, ask=None):
    """Build the `judge_fn(case, response) -> JudgeResult` the runner injects.

    `ask` is swappable so the tests can exercise prompt assembly, verdict
    parsing and error handling without a model or a network. It resolves here
    rather than as a default argument so that patching the module attribute
    also works — a default would bind `ask_model` at import time.
    """
    from functools import partial
    ask = ask or partial(ask_model, hub_dir=hub_dir)
    model_id = resolve_model(hub_dir, model)
    spec = hub_spec(hub_dir)

    async def judge_fn(case, response: str,
                       tool_calls: list[str] | None = None,
                       tools_available: list[str] | None = None,
                       *, tools: list | None = None,
                       turns: list | None = None) -> JudgeResult:
        prompt = build_prompt(spec, case, response, tool_calls, tools_available,
                              tools=tools, turns=turns)
        try:
            reply = await ask(model_id, prompt)
        except Exception as exc:  # noqa: BLE001 — a broken judge is not a failed hub
            log.warning("judge call failed for %s: %s", case.name, exc)
            from ..telemetry import schema as _usage

            return JudgeResult(score=0, threshold=case.threshold, model=model_id,
                               error=f"{type(exc).__name__}: {exc}", error_type=_usage.error_type(exc))

        score, reasoning = parse_verdict(reply)
        if score is None:
            return JudgeResult(score=0, threshold=case.threshold, model=model_id,
                               error="could not parse a score from the judge reply",
                               reasoning=reasoning, error_type="unparsed_verdict")
        return JudgeResult(score=score, threshold=case.threshold,
                           reasoning=reasoning, model=model_id)

    judge_fn.model_id = model_id      # recorded as the suite's judge_model
    return judge_fn


def describe(hub_dir: Path, model: str | None = None) -> str:
    """One line for the CLI header: which model is holding the ruler."""
    model_id = resolve_model(hub_dir, model)
    pinned = bool((model or os.environ.get(JUDGE_MODEL_ENV) or "").strip())
    return model_id + ("" if pinned else " (hub default — pin it for stable scores)")
