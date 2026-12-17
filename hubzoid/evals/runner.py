"""Execute eval cases against the hub's own runtime.

The whole point of this module is that it does **not** have a special
execution path. A case runs through `runtime.build(hub)` — the same call the
FastAPI bridge and `hubzoid test` make — so it sees the same model, the same
tools, the same MCP servers, the same skills, the same access guard. Anything
else would be testing a simulation of the hub instead of the hub.

Each turn runs on the typed event stream the web app consumes
(`run_events.stream_items`), so every runtime reports its tool calls the same
way: name, arguments, outcome, and, where the runtime records it, the start
of the result (`_request_ctx.tool_result_recorder`). The reply text is the
same 1.0.x text `rt.run` returns (`run_events.text_of` of every item), so
`strip_chrome` and the agent-error detection see exactly what they did
before. A runtime with neither `stream_events` nor `stream` (a plug-in or a
test double) is run with `rt.run`, and its calls come from
`_request_ctx.tool_call_recorder` without outcomes.

A multi-turn case (`## Turn 1`, `## Turn 2`, ...) runs every turn in one chat
scope. Each turn's prompt is built by the web app's own history builder
(`chat.history.build_prompt`) from the earlier user turns and the agent's real
earlier replies (the text the web app would store), so an eval sees what a web
conversation sees. A case with `run_as` (or a suite default) runs as that
account, resolved with the workflow identity rules and bound the way a
workflow run binds its account (surface `workflow`); it grants nothing.

Ordering within a case:

    run the agent  ->  free checks  ->  judge (only if the free checks passed)

The judge is skipped on a case that already failed, because paying a model to
grade an answer we know is wrong buys nothing.

Cases run sequentially, sharing one built runtime. Sequential because a hub's
tools touch real systems (Odoo, GitHub, the filesystem) and a parallel suite
would make failures depend on ordering; one runtime because MCP init is the
expensive part and it must be opened and closed in the same asyncio task (see
`OpenAIAgentsRuntime.aopen`).
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from .. import _request_ctx, run_events
from . import assertions
from .assertions import Check
from . import calls as calls_lib
from .cases import EvalCase
from .results import CaseResult, SuiteResult, ToolCallRecord, TurnRecord, now_iso

log = logging.getLogger("hubzoid.evals")

# Both backends swallow their own exceptions and yield this marker into the
# stream instead of raising, so a broken run arrives as text. Detect it, or a
# hub with a dead model would report every case as "failed on contains".
_AGENT_ERROR_MARKER = "[agent error:"

ProgressFn = Callable[[CaseResult], None]


def judge_tools(rt) -> list[str]:
    """This hub's tool inventory, for the judge. Never fails the run."""
    try:
        from .judge import available_tools
        return available_tools(rt)
    except Exception as exc:  # noqa: BLE001 — an unknown inventory is survivable
        log.debug("could not read the tool inventory: %s", exc)
        return []


def tool_inventory(rt, hub_dir=None):
    """The hub's tools, for checking the names a case names; None on error."""
    try:
        from .judge import tool_inventory as inventory_of
        return inventory_of(rt, hub_dir)
    except Exception as exc:  # noqa: BLE001 — an unknown inventory is survivable
        log.debug("could not read the tool inventory: %s", exc)
        return None


def offered_tools(rt, available: list[str] | None) -> list[str] | None:
    """`available` without the tools this case's caller is not shown, so the
    judge never expects a call to a tool the agent could not see. Asked inside
    the case's scope. Never fails the run: on error the full list stays."""
    if not available:
        return available
    try:
        from .judge import hidden_tools
        hidden = hidden_tools(rt)
    except Exception as exc:  # noqa: BLE001 — a fuller inventory is survivable
        log.debug("could not tell which tools are hidden: %s", exc)
        return available
    return [name for name in available if name not in hidden]


def _chat_id(case: EvalCase) -> str:
    """Per-case chat scope, so uploads and artifacts never bleed across cases."""
    import uuid
    return f"eval-{case.name}-{uuid.uuid4().hex}"


# --------------------------------------------------------------------------
# One turn
# --------------------------------------------------------------------------
@dataclass
class _Turn:
    raw: str = ""        # the 1.0.x text: exactly what `rt.run` returns
    answer: str = ""     # what the web app stores as the reply's text
    calls: list[ToolCallRecord] = field(default_factory=list)
    call_ids: list[str] = field(default_factory=list)   # runtime id per call
    typed: bool = False  # the stream reported tool calls itself


def _streams(rt) -> bool:
    return (getattr(rt, "stream_events", None) is not None
            or getattr(rt, "stream", None) is not None)


async def _record_usage(hub_dir, case, started: float) -> None:
    """An eval turn spends like any other: its usage row counts toward the
    hub's usage limits (budgets.yaml) and settles the turn's hold."""
    from .. import usage as usage_lib

    raw = _request_ctx.drain_usage()
    if hub_dir is None or not raw:
        return
    await asyncio.to_thread(
        usage_lib.record, hub_dir, hub=Path(hub_dir).name, surface="workflow", kind="eval",
        subject=None, chat_id=_chat_id(case), model=raw.get("model"), input_tokens=raw.get("input_tokens"),
        output_tokens=raw.get("output_tokens"), cost_usd=raw.get("cost_usd"), status=raw.get("status") or "ok",
        duration_ms=int((time.monotonic() - started) * 1000), reservation=raw.get("budget_reservation"),
        trigger="eval", **usage_lib.usage_details(raw))


async def _consume(rt, prompt: str, turn_no: int, out: _Turn) -> None:
    """Run one turn, filling `out` as items arrive, so a timeout or a crash
    keeps what was seen."""
    if not _streams(rt):
        out.raw = await rt.run(prompt)
        out.answer = out.raw
        return
    raw: list[str] = []
    answer: list[str] = []
    pending: list[tuple[str, ToolCallRecord, float]] = []   # calls awaiting a result
    stream = run_events.stream_items(rt, prompt)
    try:
        async for item in stream:
            raw.append(run_events.text_of(item))
            if isinstance(item, str):
                answer.append(item)
            elif isinstance(item, run_events.Notice):
                # The download footer is answer text in the web app; an error
                # never is.
                if item.kind != "error":
                    answer.append(item.legacy or item.text)
            elif isinstance(item, run_events.ToolCall):
                out.typed = True
                rec = ToolCallRecord(name=item.name, args=calls_lib.safe_args(item.args),
                                     turn=turn_no, raw_args=calls_lib.normalize_args(item.args))
                call_id = str(item.id or "")
                out.calls.append(rec)
                out.call_ids.append(call_id)
                pending.append((call_id, rec, time.monotonic()))
            elif isinstance(item, run_events.ToolResult):
                _close_call(pending, item)
    finally:
        await run_events.aclose(stream)
        out.raw = "".join(raw)
        out.answer = "".join(answer)


def _close_call(pending: list, item: run_events.ToolResult) -> None:
    """Match a result to its call: by id, else the latest open call of that
    tool, else the latest open call (as the web app's MessageBuilder does)."""
    rid = str(item.id or "")
    index = next((i for i, (cid, _, _) in enumerate(pending) if rid and cid == rid), None)
    if index is None:
        named = [i for i, (_, rec, _) in enumerate(pending) if rec.name == item.name]
        index = (named or list(range(len(pending))) or [None])[-1]
    if index is None:
        return
    _, rec, started = pending.pop(index)
    rec.ok = bool(item.ok)
    rec.duration_ms = int((time.monotonic() - started) * 1000)
    if not item.ok:
        rec.error = calls_lib.error_text(item.message or run_events.TOOL_FAILED)


def _finish_turn(turn: _Turn, turn_no: int, recorded: list, results: dict) -> None:
    """Attach result previews (and real error text) recorded by the runtime;
    for a runtime that reported no typed calls, take the recorder's calls."""
    if not turn.typed:
        turn.calls = [ToolCallRecord(name=str(c.get("name") or "?"),
                                     args=calls_lib.safe_args(c.get("args")), turn=turn_no,
                                     raw_args=calls_lib.normalize_args(c.get("args")))
                      for c in recorded]
        turn.call_ids = [""] * len(turn.calls)
    for rec, call_id in zip(turn.calls, turn.call_ids):
        text = results.get(call_id) if call_id else None
        if text is None:
            continue
        if rec.ok is False:
            rec.error = calls_lib.error_text(text) or rec.error
        else:
            rec.preview = calls_lib.preview(text)


def _turn_prompt(hub_dir: Path, case: EvalCase, done: list[_Turn], text: str) -> str:
    """A turn's prompt as the web app builds it: the branch of earlier user
    turns and the agent's real replies, then this turn, flattened by
    `chat.history.build_prompt`."""
    from ..chat import history

    branch: list[dict] = []
    for said, turn in zip(case.turns, done):
        branch.append({"role": "user", "content": [{"type": "text", "text": said}]})
        branch.append({"role": "assistant", "content": [{"type": "text", "text": turn.answer}]})
    branch.append({"role": "user", "content": [{"type": "text", "text": text}]})
    return history.build_prompt(hub_dir, _request_ctx.get_chat_id(), branch)


# --------------------------------------------------------------------------
# Identity (run_as)
# --------------------------------------------------------------------------
def _what(case: EvalCase) -> str:
    return f"Eval case {case.name!r}"


def _resolve_identity(hub_dir: Path, email: str, case: EvalCase):
    """The account `email` as a RunIdentity, by the workflow identity rules: a
    usable account (bound, not pending, not blocked, holding use_hub on a
    managed hub). Raises IdentityError naming the fix. With sign-in off it first
    provisions the local owner (see `_provision_local_owner`); it grants nothing else."""
    from ..workflows import identity as idlib

    _provision_local_owner(Path(hub_dir), email)
    return idlib.resolve(Path(hub_dir), run_as=email, what=_what(case))


def _provision_local_owner(hub_dir: Path, email: str) -> None:
    """With sign-in off, the local owner owns the agent from its first start.
    A clone that was never started has not had that yet, so a case running as
    the owner gets it as the server's start does (the same call, best effort).
    With sign-in on, nothing is granted: an account without access is refused."""
    from .. import appmode
    from ..access import normalize
    from ..access.session import LOCAL_OWNER

    if normalize(email) != LOCAL_OWNER or appmode.auth_enabled(hub_dir):
        return
    from ..auth.users import provision_owner

    try:
        provision_owner(hub_dir, LOCAL_OWNER)
    except Exception:  # noqa: BLE001 — access checks still fail closed
        log.warning("evals: the local owner could not be provisioned yet", exc_info=True)


def _recheck_identity(hub_dir: Path, ident, case: EvalCase) -> None:
    from ..workflows import identity as idlib

    idlib.recheck(Path(hub_dir), Path(hub_dir).name.lower(), ident, what=_what(case))


def _identity_scope(ident):
    """Bind the account the way a workflow run does (`workflows.context.run_scope`,
    `schedule_runner.run_task`): the person, no groups, surface `workflow`."""
    if ident is None:
        return contextlib.nullcontext()
    from ..access import Identity, identity_scope

    return identity_scope(Identity.make(ident.subject, surface="workflow"))


def _judge_extras(judge_fn) -> set[str]:
    """Which of the newer keyword arguments (`tools`, `turns`) an injected
    judge accepts. An older judge_fn(case, response, tool_calls,
    tools_available) keeps working with names only."""
    try:
        params = inspect.signature(judge_fn).parameters
    except (TypeError, ValueError):
        return set()
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return {"tools", "turns"}
    return {n for n in ("tools", "turns") if n in params}


# --------------------------------------------------------------------------
# One case
# --------------------------------------------------------------------------
async def _run_one(rt, case: EvalCase, *, judge_fn=None,
                   tools_available: list[str] | None = None,
                   hub_dir: Path | None = None,
                   run_as: str | None = None,
                   inventory=None) -> CaseResult:
    """Run a single case to a verdict. Never raises — failures become results."""
    result = CaseResult(name=case.name, tags=list(case.tags), prompt=case.prompts[0],
                        case_digest=case.digest or None)
    started = time.monotonic()
    hub_dir = Path(hub_dir) if hub_dir is not None else Path(".")

    fakes = None
    if case.is_faked:
        servers = _mcp_servers(hub_dir)
        if servers and not case.allow_real_mcp:
            result.error = (f"this hub has MCP servers ({', '.join(servers)}), which fake_tools does not cover, so "
                            "their tools would run for real. Add allow_real_mcp: true if they only read.")
            result.error_type = "unfaked_mcp"
            return result
        from .. import tool_fakes

        fakes = tool_fakes.Session(fakes=list(case.fake_tools), real=frozenset(case.real_tools),
                                   allow_mcp=case.allow_real_mcp)

    ident = None
    who = case.run_as or run_as
    if who:
        result.run_as = who
        try:
            ident = await asyncio.wait_for(asyncio.to_thread(_resolve_identity, hub_dir, who, case), timeout=case.timeout)
        except Exception as exc:  # noqa: BLE001 — no usable account: the case fails
            result.duration = time.monotonic() - started
            result.error = str(exc) or type(exc).__name__
            _cause(result, exc)
            return result
        result.run_as = ident.subject

    failure = None
    deadline = started + case.timeout
    done: list[_Turn] = []
    names: list[str] = []
    turn_no = 0
    guards: list = []
    try:
        from .. import guardrails, tool_fakes

        with _identity_scope(ident), _request_ctx.chat_scope(_chat_id(case)), tool_fakes.scope(fakes), \
                _request_ctx.guard_recorder() as guards:
            if judge_fn is not None and case.is_judged:
                tools_available = offered_tools(rt, tools_available)
            for turn_no, text in enumerate(case.prompts, start=1):
                if turn_no > 1 and ident is not None:
                    # The account may have been blocked since the last turn.
                    await asyncio.to_thread(_recheck_identity, hub_dir, ident, case)
                prompt = _turn_prompt(hub_dir, case, done, text) if case.is_multi_turn else text
                turn = _Turn()
                done.append(turn)
                with (_request_ctx.tool_call_recorder() as recorded,
                      _request_ctx.tool_result_recorder() as results):
                    turn_started = time.monotonic()
                    # Guardrails check this turn's message, as in chat, not the history before it.
                    guard_token = guardrails.NEW_INPUT.set(text)
                    try:
                        await asyncio.wait_for(_consume(rt, prompt, turn_no, turn),
                                               timeout=max(0, deadline-time.monotonic()))
                    finally:
                        guardrails.NEW_INPUT.reset(guard_token)
                        names += [c.get("name", "?") for c in recorded]
                        _finish_turn(turn, turn_no, recorded, results)
                        await _record_usage(hub_dir, case, turn_started)
                failure = _request_ctx.run_failure()
                if failure is not None or _AGENT_ERROR_MARKER in turn.raw:
                    break
    except asyncio.TimeoutError:
        _record(result, case, done, names, started)
        result.guards = list(guards)
        result.error = f"timed out after {case.timeout}s" + _on_turn(case, turn_no)
        result.error_type = "timeout"
        return result
    except Exception as exc:  # noqa: BLE001 — a crashed case is a failed case
        _record(result, case, done, names, started)
        result.guards = list(guards)
        result.error = f"{type(exc).__name__}: {exc}" + _on_turn(case, turn_no)
        _cause(result, exc)
        log.exception("eval case %s crashed", case.name)
        return result

    _record(result, case, done, names, started)
    result.guards = list(guards)
    final = done[-1].raw if done else ""
    result.response = assertions.strip_chrome(final)

    if _AGENT_ERROR_MARKER in final:
        # Surface the backend's own message rather than a misleading
        # assertion failure downstream.
        start = final.index(_AGENT_ERROR_MARKER)
        result.error = final[start:start + 200].strip()
        if case.is_multi_turn:
            result.error = f"turn {len(done)}: {result.error}"
        # The runtime caught the error and kept it (a LiteLLM provider error,
        # say): its class is the cause.
        _cause(result, getattr(rt, "last_error", None), kind="agent_error")
        return result
    if failure is not None:
        # A usage limit (or refused login, or overload) reads as a plain sentence
        # with no marker; the runtime recorded the failure and its class instead.
        result.error = f"agent error ({failure['kind']}): {result.response.strip()}"[:200]
        result.error_type = str(failure.get("kind") or "agent_error")
        return result

    if fakes is not None:
        _mark_blocked(result.tools, fakes.blocked)
    result.checks = assertions.run_free_checks(
        case, response=result.response, tool_calls=result.tool_calls, tools=result.tools,
        inventory=inventory)
    if fakes is not None:
        result.checks.append(_fakes_check(fakes))

    if judge_fn is not None and case.is_judged and result.free_passed:
        # Both tool lists go to the judge as observed ground truth. Criteria
        # routinely say "reports what the tool returned" or "does not invent
        # tools"; without the lists the judge guesses, and guesses wrong (see
        # judge.py for the two real misgradings this fixed). The calls go
        # with their arguments and outcomes when the judge takes them.
        extras = _judge_extras(judge_fn)
        kwargs = {}
        if "tools" in extras:
            kwargs["tools"] = result.tools
        if "turns" in extras:
            kwargs["turns"] = result.turns
        try:
            result.judge = await asyncio.wait_for(
                judge_fn(case, result.response, result.tool_calls, tools_available, **kwargs),
                timeout=max(0, deadline-time.monotonic()))
        except asyncio.TimeoutError:
            result.error = f"timed out after {case.timeout}s while judging"
            result.error_type = "judge_timeout"


    return result


def _cause(result: CaseResult, exc: BaseException | None, *, kind: str | None = None) -> None:
    """Why the case broke, for the run's usage count (docs/telemetry.md): the
    error's class name and the Hubzoid function it surfaced in, else ``kind``.
    Never its message."""
    if exc is None:
        result.error_type = kind
        return
    from ..telemetry import schema

    result.error_type = schema.error_type(exc)
    result.error_where = schema.error_location(exc)[0]


def _mcp_servers(hub_dir: Path) -> list[str]:
    """The MCP servers a runtime of this hub starts (fakes cannot cover them)."""
    from ..loaders import mcp as mcp_loader

    try:
        return sorted(mcp_loader.load_all_raw(hub_dir))
    except Exception:  # noqa: BLE001 - an unreadable .mcp.json fails the runtime build anyway
        return []


def _mark_blocked(tools: list[ToolCallRecord], blocked: list) -> None:
    """Show each blocked call as failed, not OK: its tool answered with text,
    but nothing ran."""
    from ..tool_fakes import BLOCKED

    left = list(blocked)
    for rec in tools:
        for i, (name, args) in enumerate(left):
            if rec.name == name and rec.raw_args == args:
                rec.ok, rec.preview, rec.error = False, None, BLOCKED.format(name=name)
                del left[i]
                break


def _fakes_check(session) -> Check:
    """A faked case passes this check only if no hub tool had to be blocked."""
    from .calls import key_args, safe_args

    note = (f"; the person's connectors ({', '.join(session.left_out)}) were left out"
            if session.left_out else "")
    if session.blocked:
        shown = "; ".join(f"{name}({key_args(safe_args(args) if isinstance(args, dict) else None)})"
                          for name, args in session.blocked[:3])
        return Check(kind="fake_tools", passed=False,
                     detail=f"blocked {len(session.blocked)} call(s) with no fake result: {shown}{note}")
    return Check(kind="fake_tools", passed=True, detail=f"{len(session.used)} call(s) answered by fakes{note}")


def _on_turn(case: EvalCase, turn_no: int) -> str:
    return f" on turn {turn_no}" if case.is_multi_turn and turn_no else ""


def _record(result: CaseResult, case: EvalCase, done: list[_Turn], names: list[str],
            started: float) -> None:
    """Copy what the turns produced onto the result (also for a partial run)."""
    result.duration = time.monotonic() - started
    result.tool_calls = list(names)
    result.tools = [call for turn in done for call in turn.calls]
    if case.is_multi_turn:
        result.turns = [TurnRecord(prompt=text, response=assertions.strip_chrome(turn.raw))
                        for text, turn in zip(case.turns, done)]


# --------------------------------------------------------------------------
# A suite
# --------------------------------------------------------------------------
async def arun_suite(
    hub_dir: Path,
    cases: Iterable[EvalCase],
    *,
    judge_fn=None,
    on_case: ProgressFn | None = None,
    model: str | None = None,
    run_as: str | None = None,
    trigger: str = "cli",
) -> SuiteResult:
    """Run `cases` against `hub_dir`. Returns a SuiteResult; never raises for
    a failing case (only for a hub that cannot be built at all).

    `judge_fn(case, response, tool_calls, tools_available, *, tools, turns)
    -> JudgeResult | None` is injected rather than imported so this module
    stays free of model concerns — and so the tests can run the whole suite
    path with no model at all. `run_as` is the account a case without its own
    `run_as` runs as (None: as today, no account bound). `trigger` is recorded
    in the results file.
    """
    from .. import runtime as runtime_lib

    cases = list(cases)
    suite = SuiteResult(hub=hub_dir.name, started_at=now_iso(),
                        judged=judge_fn is not None, trigger=trigger, run_as=run_as)

    from .quality import hub_digest, provenance

    suite.hub_digest = hub_digest(hub_dir, model=model)
    suite.hubzoid_version, suite.git_commit, suite.git_dirty = provenance(hub_dir)
    # A faked case's runtime is built with the suite's fakes in scope (stand-ins
    # for tools the hub hasn't connected); a case without fakes gets a runtime
    # built as always, so nothing a fake needed leaks into it.
    kinds = {bool(c.is_faked) for c in cases} or {False}
    # Resolved next to the build, from the same settings, so the run count
    # names the model this run used.
    try:
        suite.model_id = runtime_lib.follow_hub(hub_dir, model)
    except Exception:  # noqa: BLE001 - only the run count uses it
        suite.model_id = None
    runtimes = {kind: _build_runtime(runtime_lib, hub_dir, cases, model, faked=kind) for kind in sorted(kinds)}
    suite.model = getattr(next(iter(runtimes.values())), "name", "") or ""

    # Open/use/close MCP in one task — see runtime.aopen() for why.
    opened: list = []
    try:
        available: dict = {}
        inventories: dict = {}
        for kind, rt in runtimes.items():
            await rt.aopen()
            opened.append(rt)
            # After aopen(), so MCP-provided tools are in the inventory too.
            available[kind] = judge_tools(rt) if judge_fn is not None else None
            inventories[kind] = tool_inventory(rt, hub_dir)
        for case in cases:
            log.info("eval: running %s", case.name)
            kind = bool(case.is_faked)
            result = await _run_one(runtimes[kind], case, judge_fn=judge_fn,
                                    tools_available=available[kind],
                                    hub_dir=hub_dir, run_as=run_as, inventory=inventories[kind])
            suite.cases.append(result)
            if on_case is not None:
                on_case(result)
    finally:
        for rt in opened:
            await rt.aclose()

    suite.finished_at = now_iso()
    return suite


def _build_runtime(runtime_lib, hub_dir: Path, cases: list, model: str | None, *, faked: bool):
    """A runtime for the suite's faked cases (``faked``) or its other cases.
    The faked one is built inside a scope holding all their fakes, so a faked
    tool the hub has not connected yet (``github__...``) is in its tools as a
    stand-in; each case's own scope replaces that one when it runs. The other
    is built exactly as outside evals."""
    from .. import tool_fakes

    fakes = [f for case in cases if case.is_faked for f in case.fake_tools]
    # Evals always run here, also for a hub on an AgentCore runner: their fake
    # tools and recorders exist only in this process.
    kw = {"local": True} if runtime_lib.remote_enabled(hub_dir) else {}
    if not faked or not fakes:
        return runtime_lib.build(hub_dir, model=model, **kw)
    # allow_mcp: building must not drop the person's connectors, as before.
    with tool_fakes.scope(tool_fakes.Session(fakes=fakes, allow_mcp=True)):
        return runtime_lib.build(hub_dir, model=model, **kw)


def run_suite(hub_dir: Path, cases: Iterable[EvalCase], **kwargs) -> SuiteResult:
    """Blocking wrapper for the CLI. ContextVars set by the caller are visible
    inside, because the task `asyncio.run` creates copies the current context.
    """
    return asyncio.run(arun_suite(hub_dir, cases, **kwargs))
