"""Where Hubzoid counts runs (docs/telemetry.md): chat turns, workflow runs,
evals, the hub's start facts and its daily summary. The counting calls are
recorded here, nothing is sent."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hubzoid import telemetry
from hubzoid.telemetry import hub as hub_lib
from hubzoid.telemetry import switch


@pytest.fixture
def runs(monkeypatch):
    seen: list[dict] = []
    monkeypatch.setattr(telemetry, "run_finished", lambda hub_dir, **kw: seen.append(kw))
    return seen


@pytest.fixture
def hub(tmp_path):
    folder = tmp_path / "Acme-Finance-Hub"
    for sub in ("agents", "knowledge", "workflows", "schedule", "evals", "skills/refunds"):
        (folder / sub).mkdir(parents=True)
    (folder / "AGENTS.md").write_text("# hub\n")
    (folder / "agents" / "cfo-helper.md").write_text("x")
    (folder / "knowledge" / "house-rules.md").write_text("x")
    (folder / "skills" / "refunds" / "SKILL.md").write_text("x")
    (folder / "workflows" / "month_end.py").write_text("x")
    (folder / "workflows" / "__init__.py").write_text("")
    (folder / "schedule" / "daily-close.md").write_text("x")
    (folder / "evals" / "refund-window.md").write_text("x")
    (folder / ".mcp.json").write_text('{"mcpServers": {"acme-erp": {}, "gmail": {}}}')
    return folder


def test_hub_facts_are_counts_only(hub, monkeypatch):
    monkeypatch.setenv("MODEL", "openrouter/anthropic/claude-haiku-4.5")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-secret")
    facts = hub_lib.facts(hub)
    assert facts["agents"] == 2 and facts["skills"] == 1 and facts["workflows"] == 1
    assert facts["schedules"] == 1 and facts["evals"] == 1 and facts["knowledge_files"] == 1
    assert facts["runtime"] == "litellm" and facts["provider"] == "openrouter"
    assert facts["slack"] is True and facts["own_material"] is False
    assert facts["connectors"] == 2 and facts["tools"] == 0
    (hub / "tools").mkdir()
    (hub / "tools" / "acme_lookup.py").write_text("x")
    assert hub_lib.facts(hub)["tools"] == 1
    (hub / "workflows" / "weekly_report").mkdir()
    (hub / "workflows" / "weekly_report" / "flow.py").write_text("x")
    assert hub_lib.facts(hub)["workflows"] == 2
    text = repr(facts)
    for name in ("Acme", "cfo-helper", "month_end", "daily-close", "acme-erp", "xoxb"):
        assert name not in text
    (hub / "knowledge" / "refund-policy.md").write_text("ours")
    assert hub_lib.own_material(hub) is True


def test_hub_facts_say_whether_the_model_has_its_sign_in(hub, monkeypatch):
    from hubzoid import doctor

    monkeypatch.setenv("MODEL", "openrouter/anthropic/claude-haiku-4.5")
    for status, ready in (("ok", True), ("fail", False), ("warn", None)):
        monkeypatch.setattr(doctor, "_model", lambda hub, model, s=status: doctor.Check("model.credentials", s, "x"))
        assert hub_lib.facts(hub)["model_ready"] is ready
    monkeypatch.setattr(doctor, "_model", lambda hub, model: (_ for _ in ()).throw(RuntimeError("boom")))
    assert hub_lib.facts(hub)["model_ready"] is None
    monkeypatch.setenv("MODEL", "codex-local")
    telemetry._cache.clear()  # the hub's model is kept a minute
    monkeypatch.setattr(doctor, "_codex_model", lambda model: doctor.Check("model.credentials", "ok", "x"))
    assert hub_lib.facts(hub)["model_ready"] is True
    # Bedrock's check asks AWS: `telemetry show` and hub_started never do.
    monkeypatch.setattr(doctor, "_model", lambda hub, model: (_ for _ in ()).throw(AssertionError("asked AWS")))
    assert hub_lib.model_ready(hub, "bedrock/anthropic.claude-sonnet-4-5") is None


def test_daily_summary_counts_in_sql(hub):
    from hubzoid import usage as usage_lib

    for surface, kind, status, who in (("web", "chat", "ok", "a@x.com"), ("slack", "chat", "error", "b@x.com"),
                                       ("workflow", "workflow", "ok", None), ("mcp", "delegate", "ok", "a@x.com")):
        usage_lib.record(hub, hub=hub.name, surface=surface, kind=kind, subject=who,
                         model="claude-local", input_tokens=10, output_tokens=5, status=status,
                         duration_ms=4000, first_token_ms=800, cache_read_tokens=3)
    day = datetime.now(timezone.utc)
    got = hub_lib.summary(hub, day)
    assert got["chat_turns"] == 2 and got["chat_errors"] == 1
    assert got["workflow_calls"] == 1 and got["mcp_calls"] == 1
    assert got["people"] == "2_5"
    assert got["tokens"] == [{"provider": "anthropic", "model": "claude-local", "input": 40, "output": 20,
                              "cache_read": 12}]
    assert got["active_hours"] == 1 and got["median_first_token_ms"] == 800
    assert got["median_chat_seconds"] == 4.0
    assert hub_lib.summary(hub, day - timedelta(days=3)) is None


def test_closed_days_sent_once(hub, monkeypatch):
    from hubzoid import usage as usage_lib

    sent: list[dict] = []
    monkeypatch.setattr(switch, "_under_pytest", lambda: False)
    monkeypatch.delenv("HUBZOID_TELEMETRY", raising=False)
    monkeypatch.delenv("CI", raising=False)  # telemetry is off in CI
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)  # and on GitHub Actions
    monkeypatch.setattr(telemetry, "capture", lambda event, props, hub_dir=None, store=False: sent.append(props))
    usage_lib.record(hub, hub=hub.name, surface="web", kind="chat", subject="a@x.com", status="ok")
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
    assert hub_lib.send_closed_days(hub, now=tomorrow) == 1
    assert hub_lib.send_closed_days(hub, now=tomorrow) == 0
    assert sent[0]["chat_turns"] == 1


def test_chat_turn_outcomes(runs, hub):
    from hubzoid import access, server

    who = access.Identity.make(user="a@x.com", surface="slack")
    asyncio.run(server._record_turn(hub, who, "c1", {"model": "claude-local"}, time.monotonic()))
    asyncio.run(server._record_turn(hub, who, "c1", {"status": "error", "error_kind": "rate_limit"},
                                    time.monotonic()))
    asyncio.run(server._record_turn(hub, who, "c1", {"status": "cancelled", "kind": "background"},
                                    time.monotonic()))
    assert [(r["kind"], r["surface"], r["outcome"]) for r in runs] == [
        ("chat", "slack", "ok"), ("chat", "slack", "error"), ("task", "slack", "cancelled")]
    assert runs[1]["error_type"] == "rate_limit" and runs[0]["model"] == "claude-local"
    asyncio.run(server._record_turn(hub, who, "c1", {"status": "error", "error_class": "TimeoutError",
                                                     "error_where": "hubzoid.runtime:run", "error_line": 9,
                                                     "tool_calls": 4}, time.monotonic()))
    assert runs[3]["outcome"] == "error" and runs[3]["error_type"] == "TimeoutError"
    assert runs[3]["error_where"] == "hubzoid.runtime:run" and runs[3]["tool_calls"] == 4


def test_workflow_counted_once_and_not_when_parked(runs, hub):
    from hubzoid.workflows import outcomes

    env = {"trigger": "webhook", "started_at": time.time() - 3}
    outcomes._counted.clear()
    outcomes.finished(hub, hub.name, "month_end", "run-1", env, ok=True)
    outcomes.finished(hub, hub.name, "month_end", "run-1", env, ok=True)  # a replay
    outcomes.finished(hub, hub.name, "month_end", "run-2", env, ok=True, parked=True)
    outcomes.finished(hub, hub.name, "month_end", "run-3", {"trigger": "personal_schedule"}, ok=True,
                      stopped="denied")
    outcomes.finished(hub, hub.name, "month_end", "run-4", {"trigger": "operator"}, ok=False,
                      error=TimeoutError())
    assert [(r["trigger"], r["outcome"]) for r in runs] == [
        ("event", "ok"), ("schedule", "stopped"), ("console", "error")]
    assert runs[0]["seconds"] >= 3 and runs[2]["error"].__class__ is TimeoutError


def test_eval_runs_counted_on_success_and_failure(runs, hub, monkeypatch):
    from hubzoid.evals import suite

    class Suite:
        ok = True

    async def fine(*a, **kw):
        return Path("r.json"), Suite()

    async def broken(*a, **kw):
        raise RuntimeError("judge down")

    monkeypatch.setattr(suite, "_arun_cases", fine)
    monkeypatch.delenv("MODEL", raising=False)
    assert asyncio.run(suite.arun_cases(hub, [], trigger="schedule"))[0] == Path("r.json")
    Suite.ok = False
    asyncio.run(suite.arun_cases(hub, [], trigger="ci"))
    monkeypatch.setattr(suite, "_arun_cases", broken)
    with pytest.raises(RuntimeError):
        asyncio.run(suite.arun_cases(hub, [], trigger="cli"))
    assert [(r["kind"], r["trigger"], r["outcome"]) for r in runs] == [
        ("eval", "schedule", "ok"), ("eval", "ci", "error"), ("eval", "cli", "error")]
    assert runs[0].get("model") == "claude-local"  # the hub's model, never the suite's agent name


def test_failed_eval_run_says_why(runs, hub, monkeypatch):
    """A failed eval run sends counts and a fixed kind: a case that broke, a
    judge that could not grade, or answers that fell short. No names."""
    from hubzoid.evals import suite
    from hubzoid.evals.results import CaseResult, JudgeResult, SuiteResult

    def judged(score, error=None):
        return JudgeResult(score=score, threshold=7, error=error)

    def run_with(*cases):
        async def fake(*a, **kw):
            return Path("r.json"), SuiteResult(hub="h", cases=list(cases))
        monkeypatch.setattr(suite, "_arun_cases", fake)
        asyncio.run(suite.arun_cases(hub, [], trigger="cli"))
        return runs[-1]

    monkeypatch.setenv("MODEL", "openai/gpt-5-mini")
    ok = run_with(CaseResult("a", judge=judged(9)))
    assert (ok["outcome"], ok["error_type"], ok["cases"], ok["cases_failed"]) == ("ok", None, 1, 0)
    assert ok["model"] == "openai/gpt-5-mini"
    short = run_with(CaseResult("a", judge=judged(3)), CaseResult("b", judge=judged(9)))
    assert (short["error_type"], short["cases"], short["cases_failed"], short["judge_errors"]) == \
        ("cases_failed", 2, 1, 0)
    judge = run_with(CaseResult("a", judge=judged(0, "UnsupportedParamsError: temperature")))
    assert (judge["error_type"], judge["judge_errors"]) == ("judge_error", 1)
    broke = run_with(CaseResult("a", error="TimeoutError"), CaseResult("b", judge=judged(0, "x")))
    assert (broke["error_type"], broke["cases_errored"], broke["cases_failed"]) == ("case_error", 1, 2)
    timed = run_with(CaseResult("a", error="timed out after 60s while judging", error_type="judge_timeout"),
                     CaseResult("b", error="TimeoutError"))
    assert (timed["cases_errored"], timed["cases_answered"]) == (2, 1)  # the judged case had an answer
    built = SuiteResult(hub="h", cases=[CaseResult("a", judge=judged(9))], model_id="gemini/gemini-2.5-flash")
    assert run_with(*built.cases)["model"] == "openai/gpt-5-mini"
    monkeypatch.setattr(suite, "_arun_cases", lambda *a, **kw: _done(built))
    asyncio.run(suite.arun_cases(hub, [], trigger="cli"))
    assert runs[-1]["model"] == "gemini/gemini-2.5-flash"   # the model the runtime was built with


async def _done(value):
    return Path("r.json"), value


def test_claude_child_gets_off_switch(monkeypatch, tmp_path):
    from hubzoid import factory_claude

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("MODEL", "anthropic/claude-sonnet-4-5")
    monkeypatch.setenv("HUBZOID_TELEMETRY", "0")
    telemetry._cache.clear()
    out = factory_claude._child_env("anthropic/claude-sonnet-4-5")
    assert out["DISABLE_TELEMETRY"] == "1" and out["DISABLE_ERROR_REPORTING"] == "1"
    monkeypatch.setattr(switch, "_under_pytest", lambda: False)
    monkeypatch.delenv("HUBZOID_TELEMETRY")
    monkeypatch.delenv("CI", raising=False)  # telemetry is off in CI
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)  # and on GitHub Actions
    telemetry._cache.clear()
    assert "DISABLE_TELEMETRY" not in factory_claude._child_env("anthropic/claude-sonnet-4-5")


def test_doctor_reports_the_switch(hub, monkeypatch):
    from hubzoid.admin import diagnostics

    monkeypatch.setenv("HUBZOID_TELEMETRY", "0")
    got = diagnostics.check_usage_telemetry(hub)
    assert got.status == "info" and got.details["mode"] == "off"
    assert "telemetry.usage" in diagnostics.BY_ID


def test_hub_stopped_on_clean_stop(hub, monkeypatch):
    sent: list[tuple] = []
    monkeypatch.setattr(telemetry, "capture", lambda event, props, hub_dir=None, store=False:
                        sent.append((event, props, store)))
    monkeypatch.setattr(telemetry, "_process_runs", [7])
    loop = hub_lib.HubLoop(hub)
    loop.started -= 90
    loop.stop()
    # Stopped before its delayed start report: the start goes first, so no stop is unmatched.
    assert [e for e, _p, _s in sent] == ["hub_started", "hub_stopped"]
    event, props, store = sent[1]
    assert event == "hub_stopped" and store is True
    assert props["runs"] == 7 and props["reason"] == "stopped" and 89 < props["uptime"] < 120
    waited: list = []
    monkeypatch.setattr(telemetry, "flush", lambda wait=None: waited.append(wait))
    loop.drain()  # the bridge's last shutdown step: the event goes out before the process ends
    assert waited == [2.0]
    loop.stop()  # the shutdown after a stop signal already queued it: no second stop
    assert [e for e, _p, _s in sent] == ["hub_started", "hub_stopped"]


def test_a_stop_signal_queues_hub_stopped_before_the_server_handles_it(hub, monkeypatch):
    import signal

    from hubzoid import server

    calls: list[str] = []
    monkeypatch.setattr(telemetry, "capture", lambda event, props, hub_dir=None, store=False: calls.append(event))
    previous = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, lambda sig, frame: calls.append("server"))
        loop = hub_lib.HubLoop(hub)
        server._count_stop_on_signal(loop)
        signal.raise_signal(signal.SIGTERM)
        deadline = time.monotonic() + 5
        while "hub_stopped" not in calls and time.monotonic() < deadline:
            time.sleep(0.01)
        assert calls[0] in ("server", "hub_started") and calls.count("hub_stopped") == 1
        assert "server" in calls  # the server's own handler ran too
        loop.stop()
        assert calls.count("hub_stopped") == 1
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_hub_started_sent_once_and_before_its_stop(hub, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(telemetry, "capture", lambda event, props, hub_dir=None, store=False: sent.append(event))
    loop = hub_lib.HubLoop(hub)
    loop._send_start()  # the loop's own delayed report went out
    loop.stop()
    assert sent == ["hub_started", "hub_stopped"]


def test_concurrent_stop_never_sends_its_stop_before_the_start(hub, monkeypatch):
    """The loop's delayed start is being queued when the bridge stops."""
    import threading

    sent: list[str] = []
    queuing = threading.Event()

    def capture(event, props, hub_dir=None, store=False):
        if event == "hub_started":
            queuing.set()
            time.sleep(0.2)  # the window a concurrent stop() used to slip into
        sent.append(event)

    monkeypatch.setattr(telemetry, "capture", capture)
    loop = hub_lib.HubLoop(hub)
    starter = threading.Thread(target=loop._send_start)
    starter.start()
    assert queuing.wait(5)
    loop.stop()
    starter.join(5)
    assert sent == ["hub_started", "hub_stopped"]


@pytest.mark.parametrize("notice, counted", [(None, True), ("auth", False), ("usage_limit", False)])
def test_plain_hubzoid_test_counts_no_answer_on_an_error_notice(hub, monkeypatch, notice, counted):
    """A refused login or usage limit is a plain sentence with no
    '[agent error:' marker; plain `hubzoid test` must not count it."""
    from typer.testing import CliRunner

    from hubzoid import cli, run_events
    from hubzoid import runtime as runtime_lib

    class Runtime:
        async def aopen(self):
            return None

        async def aclose(self):
            return None

        async def stream_events(self, prompt):
            if notice is None:
                yield "The refund window is 30 days."
            else:
                text = "Claude is not signed in. Run `claude login`." if notice == "auth" else \
                    "The usage limit was reached. Try again later."
                yield run_events.Notice(kind="error", text=text, legacy=f"\n\n{text}", error_kind=notice)

        async def run(self, prompt):
            return "".join([run_events.text_of(i) async for i in self.stream_events(prompt)])

    answered: list = []
    monkeypatch.setattr(runtime_lib, "build", lambda *a, **kw: Runtime())
    monkeypatch.setattr(telemetry, "answered", lambda hub_dir, **kw: answered.append(hub_dir))
    result = CliRunner().invoke(cli.app, ["test", str(hub), "--prompt", "refunds?"])
    assert result.exit_code == 0, result.output
    assert bool(answered) is counted


def test_hub_started_survives_facts_that_fail(hub, monkeypatch):
    sent: list = []
    monkeypatch.setattr(telemetry, "capture", lambda event, props, hub_dir=None, store=False:
                        sent.append(props() if callable(props) else props))
    monkeypatch.setattr(hub_lib, "facts", lambda hub_dir: (_ for _ in ()).throw(PermissionError("x")))
    monkeypatch.setenv("MODEL", "openai/gpt-5-mini")
    telemetry.hub_started(hub)
    assert sent == [{"runtime": "litellm"}]


def test_eval_case_errors_counted_by_cause(runs, hub, monkeypatch):
    """A failed eval run says which errors its cases broke with: class names
    or fixed kinds and Hubzoid code locations, never messages."""
    from hubzoid.evals import runner, suite
    from hubzoid.evals.results import CaseResult, JudgeResult, SuiteResult

    class APIConnectionError(Exception):
        pass

    APIConnectionError.__module__ = "litellm.exceptions"
    a, b, c = CaseResult("a", error="APIConnectionError: secret host"), CaseResult("b", error="x"), \
        CaseResult("c", error="timed out after 60s")
    runner._cause(a, APIConnectionError("secret host"))
    runner._cause(b, APIConnectionError("secret host"))
    c.error_type = "timeout"
    d = CaseResult("d", judge=JudgeResult(score=0, threshold=7, error="Boom: no", error_type="unparsed_verdict"))

    async def fake(*a_, **kw):
        return Path("r.json"), SuiteResult(hub="h", cases=[a, b, c, d])

    monkeypatch.setattr(suite, "_arun_cases", fake)
    asyncio.run(suite.arun_cases(hub, [], trigger="cli"))
    got = runs[-1]
    assert got["error_type"] == "case_error" and got["cases_errored"] == 3
    assert got["case_errors"][0] == {"stage": "case", "error_type": "APIConnectionError", "error_where": None,
                                     "count": 2}
    assert {"stage": "judge", "error_type": "unparsed_verdict", "error_where": None, "count": 1} \
        in got["case_errors"]
    from hubzoid.telemetry import schema

    clean = schema.clean("run_finished", {"case_errors": got["case_errors"]})
    assert "secret" not in repr(clean) and clean["case_errors"][0]["count"] == 2
    assert "error_type" not in a.to_dict()  # never written to the results file


def test_eval_marker_takes_the_runtimes_error_class(hub, monkeypatch):
    """LiteLLM runtimes catch the provider error and print a marker; the
    error they kept is the case's cause."""
    from hubzoid.evals import runner
    from hubzoid.evals.cases import EvalCase

    class Rt:
        last_error = TimeoutError("secret")

    async def consume(rt, prompt, turn_no, turn):
        turn.raw = "[agent error: TimeoutError: secret]"

    monkeypatch.setattr(runner, "_consume", consume)
    case = EvalCase(name="c", prompt="hi")
    got = asyncio.run(runner._run_one(Rt(), case, hub_dir=hub))
    assert got.error and got.error_type == "TimeoutError"
