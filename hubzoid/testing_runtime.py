"""A deterministic runtime for tests: no model, no network, no cost.

Selected by ``runtime.build`` when the hub's model is ``hubzoid-test/<anything>``
AND ``HUBZOID_TEST_RUNTIME=1``. Without the flag, the model id is refused with a
clear error, so a test setting can never answer real people by accident.

A reply is chosen by keywords (whole words, any case) in the latest user
message. Keywords combine; the parts run in this order:

  think     reasoning first (full text, an indicator or nothing, per SHOW_THINKING)
  tool      one tool call (``read_knowledge``) that succeeds. It names the hub
            knowledge file whose name appears in the request (``scripted``
            when none does) and records the start of that file as its result
  fail      one tool call (``grep_data``) that fails
  artifact  one ``write_artifact`` call that saves a small file in the chat's
            artifact folder and registers its link, so the download footer shows
  chart     the same with an HTML page that draws a chart with Chart.js from
            jsDelivr (as the dashboard skill does) and records in
            ``#probe`` whether the library loaded and whether a request out
            was blocked
  markdown  a reply with a table and a code block
  slow      about 40 text chunks over about 20 seconds (for cancellation);
            ``HUBZOID_TEST_SLOW_SECONDS`` changes the duration
  error     some text, then the run fails
  recall    the reply quotes the previous user message of the conversation
            (the flattened history), so a follow-up turn depends on an earlier one
  reserve   one call to a ``reserve_stock`` fixture action through the approval
            gate (``hubzoid.hitl``): it runs when allowed, otherwise it waits for
            a person and the reply says so
  askme     the agent asks one question with two options (``ask_question``)
  apptool   one real call of the hub tool ``HUBZOID_TEST_APP_TOOL`` (default
            ``app_lookup``) through the gated registry, so access checks and an
            embedding app's token (``hubzoid.embed``) run for real
  connectortool  one real call of a connector tool whose name ends with
            ``HUBZOID_TEST_CONNECTOR_TOOL`` (default ``list_orders``), through
            the same connectors, headers and checks a reply uses
  whatpage  says what page context came with the message (``hubzoid.embed``)
  calltool  one real call of any tool in the gated registry, written in the
            request as ``calltool <tool_name> {json arguments}``, so a test can
            drive save_memory, save_learning, note_correction or offer_to_keep
            exactly as the agent would
  feedback  one ``record_feedback`` call, when the deployment offers that tool:
            ``negative`` in the request makes the rating negative, the first
            sentence is the person's quote and the rest their comment

With none of them, the reply is short markdown that quotes the request and lists
any attached files. Usage (token counts from word counts, zero cost) is recorded
through ``_request_ctx.note_usage`` like a real backend's.

``complete`` answers ``runtime.complete_once`` for these models: a short title
made from the message, or a small JSON object. ``HUBZOID_TEST_COMPLETE_RULES``
names a JSON file of ``[{"contains": "...", "json": {...}}]``: the first rule
whose text appears in the prompt gives the JSON answer (for Dreaming's chat
review and planner in end-to-end tests).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import AsyncIterator

from . import _request_ctx, run_events, tool_events
from .run_events import Notice, ReasoningDelta, ReasoningEnd, StreamItem, ToolCall, ToolResult

log = logging.getLogger("hubzoid.testing_runtime")

MODEL_PREFIX = "hubzoid-test/"
ENV_FLAG = "HUBZOID_TEST_RUNTIME"
KEYWORDS = ("calltool", "think", "tool", "fail", "artifact", "chart", "markdown", "slow", "error", "recall", "reserve", "askme",
            "feedback", "apptool", "connectortool", "whatpage", "diagram")

_WORD = re.compile(r"[A-Za-z]+")
_NOTE = re.compile(r"^\[(?:Image|User attached file): ([^\](]+?)\s*(?:\(|\])", re.MULTILINE)


def is_test_model(model_id: str | None) -> bool:
    return (model_id or "").strip().lower().startswith(MODEL_PREFIX)


def require_enabled(model_id: str) -> None:
    if (os.environ.get(ENV_FLAG) or "").strip() != "1":
        raise RuntimeError(
            f"MODEL={model_id} selects Hubzoid's scripted test runtime, which never calls "
            f"a model. It runs only with {ENV_FLAG}=1 (tests and demos). Set a real "
            "model for people to use."
        )


def build(hub_dir: Path, *, model_id: str, settings) -> "ScriptedRuntime":
    require_enabled(model_id)
    from .loaders import agents as agents_loader

    try:
        name = agents_loader.load_main(hub_dir).spec.name
    except Exception:  # noqa: BLE001 — a broken AGENTS.md still gets a runtime
        name = Path(hub_dir).name
    return ScriptedRuntime(hub_dir, name=name, model_id=model_id,
                           tool_mode=settings.show_tools, thinking_mode=settings.thinking_mode)


def latest_request(prompt: str) -> str:
    """The latest user message of a flattened prompt (``[user]`` blocks), or the
    whole prompt when it has none."""
    marker = "[user]\n"
    return prompt.rsplit(marker, 1)[-1] if marker in prompt else prompt


def previous_request(prompt: str) -> str | None:
    """The user message before the latest one in a flattened prompt, or None."""
    blocks = (prompt or "").split("[user]\n")
    if len(blocks) < 3:
        return None
    return blocks[-2].split("\n\n[assistant]\n", 1)[0].strip() or None


def _knowledge_named(hub_dir: Path, request: str) -> tuple[str, str] | None:
    """(name, text) of the hub knowledge file whose name appears first in the
    request, or None."""
    from ._fs import resolve_bucket

    root = resolve_bucket(Path(hub_dir), "knowledge")
    if root is None:
        return None
    low = (request or "").lower()
    found: list[tuple[int, str, Path]] = []
    for path in root.glob("*.md"):
        match = re.search(r"(?<![\w-])" + re.escape(path.stem.lower()) + r"(?![\w-])", low)
        if match:
            found.append((match.start(), path.stem, path))
    if not found:
        return None
    _, name, path = min(found)
    from . import frontmatter

    try:
        return name, frontmatter.read(path)[1].strip()
    except (OSError, ValueError):
        return name, ""


def _without_notes(text: str) -> str:
    """The message text without the attachment notes the bridge adds."""
    return "\n".join(line for line in (text or "").splitlines()
                     if not line.startswith(("[Image:", "[User attached file:",
                                             "[Attachment unreadable:")))


def keywords(text: str) -> set[str]:
    words = {w.lower() for w in _WORD.findall(_without_notes(text))}
    return {k for k in KEYWORDS if k in words}


def _quote(text: str, limit: int = 60) -> str:
    plain = " ".join(_without_notes(text).split())
    if len(plain) <= limit:
        return plain
    cut = plain[:limit].rsplit(" ", 1)[0] or plain[:limit]
    return cut + "…"


def _chunks(text: str) -> list[str]:
    """Split text into word-sized pieces that join back to it exactly."""
    return re.findall(r"\S+\s*|\s+", text)


_MARKDOWN_REPLY = (
    "Here is a summary table:\n\n"
    "| Item | Count |\n"
    "|---|---:|\n"
    "| Apples | 3 |\n"
    "| Pears | 5 |\n\n"
    "And a code sample:\n\n"
    "```python\n"
    "def total(counts):\n"
    "    return sum(counts)\n"
    "```\n"
)

# A diagram and maths, with the hostile bits a model could be talked into
# writing: HTML in a node label, a javascript: link and a click callback. The
# web app draws it with Mermaid's strict security and KaTeX, and none of them
# may run.
_DIAGRAM_REPLY = (
    "The flow:\n\n"
    "```mermaid\n"
    "flowchart LR\n"
    "  A[\"Request <img src=x onerror=window.__hzPwned=1>\"] --> B[Review]\n"
    "  B --> C[Done]\n"
    "  click B \"javascript:window.__hzPwned=2\"\n"
    "  click C callback\n"
    "```\n\n"
    "Inline maths $E = mc^2$ and a block:\n\n"
    "$$\n\\frac{a}{b} + \\sqrt{x}\n$$\n"
)

ARTIFACT_NAME = "scripted-report.md"
CHART_NAME = "scripted-chart.html"
CHART_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>Scripted chart</title></head>
<body><h1>Scripted chart</h1><canvas id="chart" width="400" height="200"></canvas>
<pre id="probe">waiting</pre>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<script>
(function () {
  var out = {chart: typeof Chart === "function"};
  if (out.chart) new Chart(document.getElementById("chart"),
    {type: "bar", data: {labels: ["A", "B"], datasets: [{label: "Units", data: [3, 5]}]}});
  function done() { document.getElementById("probe").textContent = JSON.stringify(out); }
  fetch("https://cdn.jsdelivr.net/npm/chart.js@4.4.1/package.json").then(
    function () { out.fetch = "sent"; }, function () { out.fetch = "blocked"; }).then(done);
})();
</script></body></html>
"""


class ScriptedRuntime:
    """Runtime protocol (see ``hubzoid.runtime``) with scripted replies."""

    def __init__(self, hub_dir: Path, *, name: str, model_id: str,
                 tool_mode: str = "compact", thinking_mode: str = "indicator"):
        self.hub_dir = Path(hub_dir)
        self.name = name
        self.model_id = model_id
        self._tool_mode = tool_mode
        self._thinking_mode = thinking_mode
        # Set when the last run failed, as on the other runtimes (run_once raises).
        self.last_error: BaseException | None = None

    async def aopen(self) -> None:
        """Nothing to connect."""

    async def aclose(self) -> None:
        """Nothing to close."""

    def stream(self, prompt: str) -> AsyncIterator[str]:
        return run_events.as_text(self.stream_events(prompt))

    async def run(self, prompt: str) -> str:
        return "".join([part async for part in self.stream(prompt)])

    async def stream_events(self, prompt: str) -> AsyncIterator[StreamItem]:
        from .factory_claude import _ThinkStream

        self.last_error = None
        request = latest_request(prompt)
        words = keywords(request)
        shown: list[str] = []
        think = _ThinkStream(self._thinking_mode)
        output_words = 0

        def text(piece: str) -> str:
            nonlocal output_words
            shown.append(piece)
            output_words += len(piece.split())
            return piece

        if "think" in words and self._thinking_mode != "off":
            for piece in ("Considering ", "the request ", "step by step."):
                shown_text = piece if self._thinking_mode == "full" else ""
                legacy = think.thinking(piece)
                if legacy or shown_text:
                    yield ReasoningDelta(text=shown_text, legacy=legacy)
                await asyncio.sleep(0.01)
            closing = think.close()
            if closing:
                yield ReasoningEnd(legacy=closing)

        if "tool" in words:
            named = _knowledge_named(self.hub_dir, request)
            args = {"name": named[0] if named else "scripted"}
            _request_ctx.record_tool_call("read_knowledge", args)
            yield ToolCall(id="call_tool", name="read_knowledge", args=args,
                           legacy=tool_events.format_call("read_knowledge", args, mode=self._tool_mode))
            await asyncio.sleep(0.01)
            _request_ctx.record_tool_result("call_tool", named[1] if named else "Scripted knowledge.")
            yield ToolResult(id="call_tool", name="read_knowledge", ok=True)

        if "fail" in words:
            args = {"pattern": "missing"}
            _request_ctx.record_tool_call("grep_data", args)
            yield ToolCall(id="call_fail", name="grep_data", args=args,
                           legacy=tool_events.format_call("grep_data", args, mode=self._tool_mode))
            await asyncio.sleep(0.01)
            _request_ctx.record_tool_result("call_fail", "Scripted failure: no data file matches.")
            yield ToolResult(id="call_fail", name="grep_data", ok=False,
                             message=run_events.TOOL_FAILED,
                             legacy=tool_events.format_error("grep_data"))

        if "artifact" in words:
            args = {"filename": ARTIFACT_NAME}
            _request_ctx.record_tool_call("write_artifact", args)
            yield ToolCall(id="call_artifact", name="write_artifact", args=args,
                           legacy=tool_events.format_call("write_artifact", args, mode=self._tool_mode))
            self._write_artifact(request)
            yield ToolResult(id="call_artifact", name="write_artifact", ok=True)

        if "chart" in words:
            args = {"filename": CHART_NAME}
            _request_ctx.record_tool_call("write_artifact", args)
            yield ToolCall(id="call_chart", name="write_artifact", args=args,
                           legacy=tool_events.format_call("write_artifact", args, mode=self._tool_mode))
            self._write_artifact(request, CHART_NAME, CHART_PAGE)
            yield ToolResult(id="call_chart", name="write_artifact", ok=True)

        if "reserve" in words and "rejected" not in words:
            from .hitl import gate

            args = {"sku": "SKU-12", "quantity": 4}
            verdict = await asyncio.to_thread(gate.evaluate, self.hub_dir, "reserve_stock", args)
            yield ToolCall(id="call_reserve", name="reserve_stock", args=args,
                           legacy=tool_events.format_call("reserve_stock", args, mode=self._tool_mode))
            if verdict.action == "ask":
                gate.note_waiting("reserve_stock", verdict.request)
            yield ToolResult(id="call_reserve", name="reserve_stock", ok=verdict.action != "refuse")
            body = {"allow": "Reserved 4 units of SKU-12.",
                    "ask": "I'd like to reserve 4 units of SKU-12. Waiting for your approval.",
                    "refuse": verdict.message}[verdict.action]
            for piece in _chunks(body):
                yield text(piece)
            _request_ctx.note_usage(input_tokens=len(prompt.split()), output_tokens=output_words,
                                    model=self.model_id, cost_usd=0.0, status="ok")
            return

        if "calltool" in words:
            m = re.search(r"calltool\s+([A-Za-z0-9_]+)\s*(\{.*\})?\s*$", request, re.S)
            name = m.group(1) if m else ""
            try:
                args = json.loads(m.group(2)) if m and m.group(2) else {}
            except ValueError:
                args = {}
            yield ToolCall(id="call_tool", name=name, args=args,
                           legacy=tool_events.format_call(name, args, mode=self._tool_mode))
            out = await self._call_registry_tool(name, args, "call_tool")
            refused = out.startswith("[")
            yield ToolResult(id="call_tool", name=name, ok=not refused, message=out if refused else None)
            for piece in _chunks(f"Done: {out[:400]}"):
                yield text(piece)
            _request_ctx.note_usage(input_tokens=len(prompt.split()), output_tokens=output_words,
                                    model=self.model_id, cost_usd=0.0, status="ok")
            return

        if "apptool" in words:
            # A real call of a hub tool (HUBZOID_TEST_APP_TOOL, default app_lookup)
            # through the same gated registry the agent uses: its access
            # checks and the embedding app's token run for real.
            from .factory import hub_tool_registry

            name = os.environ.get("HUBZOID_TEST_APP_TOOL", "app_lookup")
            args = {"query": "orders"}
            yield ToolCall(id="call_app", name=name, args=args,
                           legacy=tool_events.format_call(name, args, mode=self._tool_mode))
            tool = (await asyncio.to_thread(hub_tool_registry, self.hub_dir)).get(name)
            if tool is None:
                out = f"[no tool named {name}]"
            else:
                from agents import RunConfig
                from agents.tool_context import ToolContext

                ctx = ToolContext(context=None, tool_name=name, tool_call_id="call_app",
                                  tool_arguments=json.dumps(args), run_config=RunConfig())
                out = await tool.on_invoke_tool(ctx, json.dumps(args))
            out = out if isinstance(out, str) else json.dumps(out, default=str)
            _request_ctx.record_tool_result("call_app", out)
            refused = out.startswith("[access") or out.startswith("[no tool")
            yield ToolResult(id="call_app", name=name, ok=not refused,
                             message=out if refused else None)
            for piece in _chunks(f"The {name} tool answered: {out}"):
                yield text(piece)
            _request_ctx.note_usage(input_tokens=len(prompt.split()), output_tokens=output_words,
                                    model=self.model_id, cost_usd=0.0, status="ok")
            return

        if "connectortool" in words:
            # A real call of a connector's tool: the connectors this person may
            # use this turn, connected with their headers, checked per call.
            from contextlib import AsyncExitStack

            from . import personal_mcp
            from .access.identity import current_identity
            from .runtime import open_personal_mcp

            want = os.environ.get("HUBZOID_TEST_CONNECTOR_TOOL", "list_orders")
            args = {"query": "open"}
            async with AsyncExitStack() as stack:
                servers = await asyncio.to_thread(personal_mcp.per_user_servers, self.hub_dir, current_identity())
                kept = await open_personal_mcp(stack, servers, set(), hub_dir=self.hub_dir)
                tool = next((t for _, tools in kept for t in tools if t.name.endswith(want)), None)
                name = tool.name if tool is not None else want
                yield ToolCall(id="call_connector", name=name, args=args,
                               legacy=tool_events.format_call(name, args, mode=self._tool_mode))
                if tool is None:
                    out = f"[no connector tool named {want} for this person]"
                else:
                    from agents import RunConfig
                    from agents.tool_context import ToolContext

                    ctx = ToolContext(context=None, tool_name=name, tool_call_id="call_connector",
                                      tool_arguments=json.dumps(args), run_config=RunConfig())
                    out = await tool.on_invoke_tool(ctx, json.dumps(args))
            out = out if isinstance(out, str) else json.dumps(out, default=str)
            _request_ctx.record_tool_result("call_connector", out)
            refused = out.startswith("[")
            yield ToolResult(id="call_connector", name=name, ok=not refused, message=out if refused else None)
            for piece in _chunks(f"The connector answered: {out}"):
                yield text(piece)
            _request_ctx.note_usage(input_tokens=len(prompt.split()), output_tokens=output_words,
                                    model=self.model_id, cost_usd=0.0, status="ok")
            return

        if "whatpage" in words:
            found = re.findall(r"<page-context[^>]*>(.*?)</page-context>", prompt, flags=re.S)
            body = (f"You are looking at: {found[-1].strip()}" if found
                    else "No page context came with your message.")
            for piece in _chunks(body):
                yield text(piece)
            _request_ctx.note_usage(input_tokens=len(prompt.split()), output_tokens=output_words,
                                    model=self.model_id, cost_usd=0.0, status="ok")
            return

        if "askme" in words:
            from .hitl import tools as hitl_tools

            tool = hitl_tools.ask_question_tool(self.hub_dir)
            args = {"question": "Which warehouse should ship it?",
                    "options": [{"label": "North (Recommended)", "description": "Ships today."},
                                {"label": "South", "description": "Ships tomorrow."}]}
            yield ToolCall(id="call_ask", name="ask_question", args=args,
                           legacy=tool_events.format_call("ask_question", args, mode=self._tool_mode))
            out = await tool.on_invoke_tool(None, json.dumps(args)) if tool else '{"status": "unavailable"}'
            yield ToolResult(id="call_ask", name="ask_question", ok=True)
            body = ("Which warehouse should ship it?" if '"waiting"' in out
                    else "Nobody can answer now, so I will use the North warehouse.")
            for piece in _chunks(body):
                yield text(piece)
            _request_ctx.note_usage(input_tokens=len(prompt.split()), output_tokens=output_words,
                                    model=self.model_id, cost_usd=0.0, status="ok")
            return

        if "feedback" in words:
            from types import SimpleNamespace

            from .tools import feedback_tool

            said = " ".join(_without_notes(request).split())
            quote, _, rest = said.partition(". ")
            negative = re.search(r"\bnegative\b", said, re.IGNORECASE)
            args = {"rating": "negative" if negative else "positive", "quote": quote}
            if rest.strip():
                args["comment"] = rest.strip()
            offered = feedback_tool.make(SimpleNamespace(hub_dir=self.hub_dir))
            if not offered:
                body = "I can't save feedback from chat here. Use the thumbs buttons under the answer."
            else:
                _request_ctx.record_tool_call("record_feedback", args)
                yield ToolCall(id="call_feedback", name="record_feedback", args=args,
                               legacy=tool_events.format_call("record_feedback", args, mode=self._tool_mode))
                out = await offered[0].on_invoke_tool(None, json.dumps(args))
                _request_ctx.record_tool_result("call_feedback", out)
                status = json.loads(out).get("status")
                yield ToolResult(id="call_feedback", name="record_feedback",
                                 ok=status in ("saved", "updated", "unchanged"))
                body = json.loads(out).get("message") or status
            for piece in _chunks(body):
                yield text(piece)
            _request_ctx.note_usage(input_tokens=len(prompt.split()), output_tokens=output_words,
                                    model=self.model_id, cost_usd=0.0, status="ok")
            return

        if "error" in words:
            for piece in _chunks("Starting on that. "):
                yield text(piece)
            self.last_error = RuntimeError("scripted failure")
            _request_ctx.note_usage(input_tokens=len(prompt.split()), output_tokens=output_words,
                                    model=self.model_id, cost_usd=0.0, status="error")
            detail = f"{type(self.last_error).__name__}: {self.last_error}"
            yield Notice(kind="error", text=detail, legacy=f"\n\n[agent error: {detail}]")
            return

        if "slow" in words:
            total = _slow_seconds()
            for n in range(1, 41):
                yield text(f"Chunk {n}. ")
                await asyncio.sleep(total / 40)
        else:
            if "markdown" in words:
                body = _MARKDOWN_REPLY
            elif "diagram" in words:
                body = _DIAGRAM_REPLY
            elif "recall" in words:
                body = self._recall_reply(prompt)
            else:
                body = self._default_reply(request)
            for piece in _chunks(body):
                yield text(piece)
                await asyncio.sleep(0)

        footer = tool_events.format_artifact_footer(_request_ctx.drain_artifacts(), "".join(shown))
        if footer:
            yield Notice(kind="artifacts", text=footer, legacy=footer)
        _request_ctx.note_usage(input_tokens=len(prompt.split()), output_tokens=output_words,
                                model=self.model_id, cost_usd=0.0, status="ok")

    async def _call_registry_tool(self, name: str, args: dict, call_id: str) -> str:
        """One real call through the gated registry the agent uses: the hub's
        tools plus the core ones (memory, learnings, signals, hub changes)."""
        from agents import RunConfig
        from agents.tool_context import ToolContext

        from .mcp_server import build_registry

        registry, _permissions = await asyncio.to_thread(build_registry, self.hub_dir)
        tool = registry.get(name)
        if tool is None:
            out = f"[no tool named {name}]"
        else:
            ctx = ToolContext(context=None, tool_name=name, tool_call_id=call_id,
                              tool_arguments=json.dumps(args), run_config=RunConfig())
            out = await tool.on_invoke_tool(ctx, json.dumps(args))
        out = out if isinstance(out, str) else json.dumps(out, default=str)
        _request_ctx.record_tool_result(call_id, out)
        return out

    def _default_reply(self, request: str) -> str:
        quote = _quote(request) or "(an empty message)"
        reply = f"You said: “{quote}”\n\nThis is a **scripted** reply from the Hubzoid test runtime."
        files = _NOTE.findall(request)
        if files:
            reply += "\n\nAttached: " + ", ".join(f"`{name.strip()}`" for name in files) + "."
        return reply

    def _recall_reply(self, prompt: str) -> str:
        earlier = previous_request(prompt)
        if earlier is None:
            return "There is nothing earlier in this conversation to recall."
        return (f"Earlier you said: “{_quote(earlier)}”\n\n"
                "This is a **scripted** reply from the Hubzoid test runtime.")

    def _write_artifact(self, request: str, name: str = ARTIFACT_NAME, text: str | None = None) -> None:
        """Save a small file the way ``write_artifact`` does: in this chat's
        artifact folder, with its signed link registered for the footer."""
        from . import memory as memlib
        from .tools.files import _artifact_url

        chat_id = _request_ctx.get_chat_id()
        if not chat_id:
            return
        target = memlib.chat_artifact_dir(self.hub_dir, chat_id) / name
        if text is None:
            text = f"# Scripted report\n\nRequest: {_quote(request)}\n"
        target.write_text(text, encoding="utf-8")
        url = _artifact_url(name, self.hub_dir)
        if url:
            _request_ctx.record_artifact(name, url)


def _slow_seconds() -> float:
    try:
        return max(0.0, float(os.environ.get("HUBZOID_TEST_SLOW_SECONDS", "20")))
    except ValueError:
        return 20.0


def complete(spec: dict, *, model_id: str) -> tuple[str, dict]:
    """The scripted answer to one tool-free call (``runtime.complete_once``)."""
    require_enabled(model_id)
    prompt = str(spec.get("prompt") or "")
    if spec.get("response_format") == "json":
        text = json.dumps(_rule_json(prompt) or {"answer": "scripted"})
    else:
        body = prompt.split("Message:", 1)[-1]
        words = _WORD.findall(body)[:4]
        text = ("About " + " ".join(w.lower() for w in words)) if words else "Scripted conversation"
    usage = {"input_tokens": len(prompt.split()), "output_tokens": len(text.split()),
             "cost_usd": 0.0, "model": model_id}
    return text, usage


def _rule_json(prompt: str) -> dict | None:
    path = os.environ.get("HUBZOID_TEST_COMPLETE_RULES")
    if not path:
        return None
    try:
        rules = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.warning("testing runtime: could not read HUBZOID_TEST_COMPLETE_RULES %s", path)
        return None
    for rule in rules if isinstance(rules, list) else []:
        if isinstance(rule, dict) and str(rule.get("contains") or "") in prompt:
            return rule.get("json")
    return None
