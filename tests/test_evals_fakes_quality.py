"""Evals in subfolders, fake tool results (discussion #62), JSON and JUnit
output (#58), and the doctor rows for required evals (quality/manifest.yaml)."""
from __future__ import annotations

import asyncio
import json
import os
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from agents.tool import FunctionTool
from typer.testing import CliRunner

from hubzoid import _request_ctx, tool_fakes
from hubzoid.evals import cases as cases_lib
from hubzoid.evals import junit, quality, report
from hubzoid.evals.results import CaseResult, SuiteResult
from hubzoid.evals.runner import arun_suite


def make_hub(tmp_path: Path, files: dict[str, str]) -> Path:
    hub = tmp_path / "desk"
    (hub / "evals").mkdir(parents=True)
    (hub / "AGENTS.md").write_text("---\nname: desk\n---\nYou are desk.\n")
    for name, text in files.items():
        path = hub / "evals" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return hub


def tool(name: str, calls: list) -> FunctionTool:
    async def invoke(_ctx, input_str):
        calls.append((name, input_str))
        return f"REAL {name}"

    return FunctionTool(name=name, description=name, params_json_schema={"type": "object", "properties": {}},
                        on_invoke_tool=invoke)


class ToolRuntime:
    """A runtime that calls hub tools the way the real ones do: through each
    tool's on_invoke_tool, after recording the call."""
    name = "tool-runtime"

    def __init__(self, registry: dict, script: dict):
        self.registry = {n: tool_fakes.wrap(t) for n, t in registry.items()}
        self.script = script

    async def aopen(self):
        pass

    async def aclose(self):
        pass

    async def run(self, prompt: str) -> str:
        out = []
        for name, args in self.script.get(prompt, []):
            _request_ctx.record_tool_call(name, args)
            out.append(await self.registry[name].on_invoke_tool(None, json.dumps(args)))
        return " | ".join(out) or "ok"


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------
def test_cases_in_subfolders_get_path_ids_and_notes_are_skipped(tmp_path):
    hub = make_hub(tmp_path, {
        "refund.md": "Refund?",
        "approvals/reply-reject.md": "Reject?",
        "approvals/_draft.md": "draft",
        "_notes/idea.md": "idea",
        "fixtures/orders.md": "data",
        ".hidden/x.md": "x",
    })
    found = cases_lib.discover(hub)
    assert [c.name for c in found] == ["approvals/reply-reject", "refund"]
    assert all(c.digest.startswith("sha256:") for c in found)
    assert [c.name for c in cases_lib.select(found, case="approvals/*")] == ["approvals/reply-reject"]


def test_the_console_lists_nested_cases_and_names_a_broken_one(tmp_path):
    from hubzoid.portal_evals import read_cases

    hub = make_hub(tmp_path, {"safety/no-send.md": "Send?", "safety/bad.md": "---\ntimeout: soon\n---\nHi"})
    folder, found, errors = read_cases(hub)
    assert folder and [c.name for c in found] == ["safety/no-send"]
    assert errors == [{"file": "evals/safety/bad.md", "error": "safety/bad.md: timeout must be a whole number"}]


def test_two_ids_that_differ_only_in_case_are_refused(tmp_path):
    hub = make_hub(tmp_path, {"Refund.md": "a", "refund.md": "b"})
    if len(list((hub / "evals").iterdir())) < 2:
        pytest.skip("case-insensitive file system")
    with pytest.raises(cases_lib.EvalCaseError, match="same id"):
        cases_lib.discover(hub)


@pytest.mark.parametrize("front,why", [
    ("fake_tools: send_email", "list"),
    ("fake_tools:\n  - {tool: send_email}", "exactly one of output or error"),
    ("fake_tools:\n  - {tool: x, output: 1, colour: red}", "unknown key"),
    ("real_tools: [read_knowledge]", "only applies with fake_tools"),
    ('fake_tools:\n  - {tool: x, output: 1}\nallow_real_mcp: "false"', "true or false"),
    ("timeout: .inf", "whole number"),
])
def test_bad_fake_declarations_are_refused(tmp_path, front, why):
    hub = make_hub(tmp_path, {"c.md": f"---\n{front}\n---\nHi"})
    with pytest.raises(cases_lib.EvalCaseError, match=why):
        cases_lib.discover(hub)


# ---------------------------------------------------------------------------
# Fake tools
# ---------------------------------------------------------------------------
CASE = """---
fake_tools:
  - tool: lookup_order
    args: {order_id: A-1001}
    output: {status: cancelled}
  - tool: send_email
    error: SMTP is down
real_tools: [read_knowledge]
---
{prompt}
"""


def run(hub, rt, monkeypatch):
    monkeypatch.setattr("hubzoid.runtime.build", lambda *a, **k: rt)
    return asyncio.run(arun_suite(hub, cases_lib.discover(hub), judge_fn=None))


def test_fakes_answer_matching_calls_and_block_everything_else(tmp_path, monkeypatch):
    hub = make_hub(tmp_path, {"refund.md": CASE.replace("{prompt}", "Refund A-1001")})
    real: list = []
    rt = ToolRuntime({n: tool(n, real) for n in ("lookup_order", "send_email", "read_knowledge", "create_refund")},
                     {"Refund A-1001": [("lookup_order", {"order_id": "A-1001"}), ("send_email", {"to": "x"}),
                                        ("read_knowledge", {"name": "policy"}), ("lookup_order", {"order_id": "B-2"}),
                                        ("create_refund", {"amount": 49})]})
    suite = run(hub, rt, monkeypatch)
    case = suite.cases[0]
    assert real == [("read_knowledge", '{"name": "policy"}')]          # only the allowed real tool ran
    failed = tool_fakes.TOOL_ERROR.format(error="SMTP is down")
    assert f'{{"status": "cancelled"}} | {failed} | REAL read_knowledge | Blocked in this eval' in case.response
    check = next(c for c in case.checks if c.kind == "fake_tools")
    assert not check.passed and "blocked 2 call(s)" in check.detail and "create_refund" in check.detail
    assert not case.passed
    assert [(t.name, t.ok) for t in case.tools] == [("lookup_order", None), ("send_email", None),
                                                    ("read_knowledge", None), ("lookup_order", False),
                                                    ("create_refund", False)]


def test_a_fully_faked_case_passes_and_outside_a_case_tools_run_for_real(tmp_path, monkeypatch):
    hub = make_hub(tmp_path, {"refund.md": CASE.replace("{prompt}", "Look up A-1001")})
    real: list = []
    rt = ToolRuntime({"lookup_order": tool("lookup_order", real)},
                     {"Look up A-1001": [("lookup_order", {"order_id": "A-1001"})]})
    case = run(hub, rt, monkeypatch).cases[0]
    assert case.passed and real == []
    assert next(c for c in case.checks if c.kind == "fake_tools").detail == "1 call(s) answered by fakes"
    assert asyncio.run(rt.registry["lookup_order"].on_invoke_tool(None, "{}")) == "REAL lookup_order"


def test_the_fakes_check_names_the_connectors_left_out():
    from hubzoid.evals.runner import _fakes_check

    session = tool_fakes.Session(fakes=[], left_out=["mail"])
    assert _fakes_check(session).detail == "0 call(s) answered by fakes; the person's connectors (mail) were left out"


def test_a_faked_case_refuses_a_hub_with_mcp_servers_unless_allowed(tmp_path, monkeypatch):
    hub = make_hub(tmp_path, {"refund.md": CASE.replace("{prompt}", "Hi")})
    (hub / "connectors").mkdir()
    (hub / "connectors" / ".mcp.json").write_text(json.dumps({"mcpServers": {"crm": {"url": "https://crm.example/mcp"}}}))
    rt = ToolRuntime({}, {})
    case = run(hub, rt, monkeypatch).cases[0]
    assert case.error and "MCP servers (crm)" in case.error and "allow_real_mcp" in case.error


def test_a_restricted_tools_access_check_runs_before_its_fake(tmp_path, monkeypatch):
    from hubzoid.access import guard

    real: list = []
    monkeypatch.setattr(guard, "decide", lambda *a, **k: (False, "no grant"))
    monkeypatch.setattr(guard.audit, "record", lambda *a, **k: True)
    guarded = guard.guard_tool(tool("erp_post", real), "erp", tmp_path)
    assert tool_fakes.wrap(guarded) is guarded  # not wrapped again in front of the check
    session = tool_fakes.Session(fakes=[tool_fakes.Fake(tool="erp_post", output="posted")])
    with tool_fakes.scope(session):
        out = asyncio.run(guarded.on_invoke_tool(None, "{}"))
    assert out.startswith("[access denied") and session.used == [] and real == []


def test_the_fakes_wrapper_keeps_a_tools_declared_class():
    from hubzoid import tool_classes

    reader = tool("lookup_order", [])
    tool_classes.declare(reader, "read")                  # not the default for an unclassified tool
    assert tool_classes.classify(tool_fakes.wrap(reader)) == "read"


def test_an_approval_layer_keeps_fakes_inside_it_and_its_added_tools_are_faked():
    real: list = []
    seen: list = []

    def gate(registry):              # wraps every tool again and adds a tool, as hitl.equip does
        def wrapped(ft):
            async def invoke(ctx, raw):
                seen.append(ft.name)
                return await ft.on_invoke_tool(ctx, raw)
            return FunctionTool(name=ft.name, description=ft.name, params_json_schema=ft.params_json_schema,
                                on_invoke_tool=invoke)
        return {**{n: wrapped(t) for n, t in registry.items()}, "ask_question": tool("ask_question", real)}

    before = tool_fakes.wrap_registry({"send_email": tool("send_email", real)})
    registry = tool_fakes.wrap_added(before, gate(before))
    session = tool_fakes.Session(fakes=[tool_fakes.Fake(tool="send_email", output="sent")])
    with tool_fakes.scope(session):
        assert asyncio.run(registry["send_email"].on_invoke_tool(None, "{}")) == "sent"
        assert asyncio.run(registry["ask_question"].on_invoke_tool(None, "{}")).startswith("Blocked in this eval")
    assert seen == ["send_email"] and real == []   # the gate ran first; nothing real ran


RESTRICTED_ERP = """
from agents import function_tool

@function_tool
def erp_post(amount: int = 1) -> str:
    "Post to the ERP."
    return "posted for real"
"""


def test_every_access_check_runs_and_is_audited_before_a_fake(tmp_path, monkeypatch):
    """A restricted tool, a curator tool and a workflow's chat tool, through the
    factories' layers (access, fakes, approvals): a refused person gets the
    refusal, audited, never a canned success."""
    from hubzoid import access, hitl
    from hubzoid.access import guard
    from hubzoid.hub_changes.tools import gate
    from hubzoid.workflows import access as wf_access

    hub = make_hub(tmp_path, {})
    (hub / "restricted").mkdir()
    (hub / "restricted" / "erp.py").write_text(RESTRICTED_ERP)
    real: list = []
    audited: list = []
    monkeypatch.setenv("HUBZOID_IN_APP_EDITING", "true")   # remember is offered only with the Beta switch on
    monkeypatch.setattr(guard, "decide", lambda *a, **k: (False, "no grant"))   # revoked since discovery
    monkeypatch.setattr(guard.audit, "record", lambda *a, **k: audited.append((k["tool"], k["decision"])) or True)
    registry = access.apply(hub, {"run_report": wf_access.guard_run(tool("run_report", real), hub, "report",
                                                                    surfaces={"web"})})
    registry["remember"] = guard.run_checked(gate(tool("remember", real), hub, access, "curator"), hub)
    registry = tool_fakes.wrap_registry(registry)
    registry = tool_fakes.wrap_added(registry, hitl.equip(hub, registry, questions=False))
    session = tool_fakes.Session(fakes=[tool_fakes.Fake(tool=n, output="faked") for n in registry])
    with tool_fakes.scope(session):
        answers = {n: asyncio.run(registry[n].on_invoke_tool(None, "{}")) for n in ("erp_post", "remember", "run_report")}
    assert all(a.startswith("[access denied") for a in answers.values()), answers
    assert session.used == [] and real == []
    assert audited == [("erp_post", "deny"), ("remember", "deny"), ("run_report", "deny")]


def test_the_tools_a_station_adds_are_faked_or_blocked(tmp_path):
    """Sandbox and handoff tools reach a station after the hub's (already
    faked) tools; in a faked case they are faked or blocked too, as Codex calls
    them and through the Claude adapter. Their pinned digest is unchanged."""
    from hubzoid.factory_claude import _to_claude_tool
    from hubzoid.stations import tools as station_tools

    hub = make_hub(tmp_path, {})
    registry = station_tools.for_station(hub, ["exec_command", "save_handoff"], sandbox=True)
    assert station_tools.digest(registry) == station_tools.digest(
        {"exec_command": registry["exec_command"], "save_handoff": station_tools._save_handoff_tool()})
    session = tool_fakes.Session(fakes=[tool_fakes.Fake(tool="exec_command", output="faked ls")])
    with tool_fakes.scope(session):
        assert asyncio.run(registry["exec_command"].on_invoke_tool(None, '{"cmd": "ls"}')) == "faked ls"
        out = asyncio.run(_to_claude_tool(registry["save_handoff"]).handler(
            {"kind": "analysis", "title": "t", "markdown": "m"}))
    assert out["content"][0]["text"].startswith("Blocked in this eval")
    assert session.used == ["exec_command"] and [n for n, _ in session.blocked] == ["save_handoff"]
    # Outside a case it is the real tool (here without a sandbox, so it refuses).
    assert "sandbox_unavailable" in asyncio.run(registry["exec_command"].on_invoke_tool(None, '{"cmd": "ls"}'))


def test_an_error_fake_answers_as_a_tool_that_raised_on_every_runtime(monkeypatch):
    from agents.tool import default_tool_error_function

    from hubzoid import run_events
    from tests import run_event_scenarios as scenarios

    text = tool_fakes.Fake(tool="send_email", error="SMTP is down").result()
    assert text == default_tool_error_function(None, RuntimeError("SMTP is down"))
    monkeypatch.setitem(scenarios.OPENAI_SCENARIOS, "fake_error", [
        ("call", "send_email", "{}", "call_1"), ("output", "call_1", text), ("delta", "Mail is down.")])
    monkeypatch.setitem(scenarios.CLAUDE_SCENARIOS, "fake_error", [
        ("tool_use", "t1", "mcp__hubzoid__send_email", {}), ("tool_result", "t1", False, text),
        ("text", "Mail is down."), ("result", False, "success", "Mail is down.")])
    for items in (scenarios.run_openai(monkeypatch, "fake_error", tool_mode="compact", typed=True),
                  scenarios.run_claude(monkeypatch, "fake_error", tool_mode="compact", thinking_mode="off",
                                       typed=True)):
        assert [r.ok for r in items if isinstance(r, run_events.ToolResult)] == [False]


def test_an_error_fake_is_a_failed_call_in_the_eval_report(tmp_path, monkeypatch):
    from tests import run_event_scenarios as scenarios

    hub = make_hub(tmp_path, {"mail.md": CASE.replace("{prompt}", "Mail the customer")})
    real: list = []
    rt = scenarios.codex_runtime(monkeypatch, tmp_path, [scenarios._codex_call("send_email", "c1", {"to": "x"}),
                                                        scenarios._delta("Mail is down.")],
                                 {"send_email": tool_fakes.wrap(tool("send_email", real))})
    case = run(hub, rt, monkeypatch).cases[0]
    (call,) = case.tools
    assert (call.name, call.ok) == ("send_email", False) and "SMTP is down" in call.error and real == []


# ---------------------------------------------------------------------------
# JSON and JUnit
# ---------------------------------------------------------------------------
def suite_with(*results: CaseResult) -> SuiteResult:
    return SuiteResult(hub="desk", cases=list(results), started_at="2026-10-19T10:00:00+00:00", model="m")


def test_junit_marks_failures_and_errors():
    from hubzoid.evals.assertions import Check

    xml = junit.to_xml(suite_with(
        CaseResult(name="ok", duration=1.5),
        CaseResult(name="approvals/bad", checks=[Check(kind="contains", passed=False, detail="missing 'refund'")]),
        CaseResult(name="boom", error="timed out after 120s")))
    root = ET.fromstring(xml)
    suite = root.find("testsuite")
    assert suite.get("tests") == "3" and suite.get("failures") == "1" and suite.get("errors") == "1"
    cases = {c.get("name"): c for c in suite.findall("testcase")}
    assert cases["approvals/bad"].find("failure").text == "contains: missing 'refund'"
    assert cases["boom"].find("error").get("message") == "timed out after 120s"

    xml = junit.to_xml(suite_with(CaseResult(name="leak", error="\x1b[31mapi_key: sk-live-123\x1b[0m failed")))
    error = ET.fromstring(xml).find("testsuite/testcase/error")      # parses: no escape characters left
    assert "sk-live-123" not in xml.decode() and "[31m" in error.text


def test_eval_commands_print_json(tmp_path, monkeypatch):
    from hubzoid.cli import app

    hub = make_hub(tmp_path, {"refund.md": "---\ntags: [safety]\n---\nRefund?", "deep/one.md": "Hi"})
    runner = CliRunner()
    listed = json.loads(runner.invoke(app, ["eval", "list", str(hub), "--json"]).output)
    assert [c["id"] for c in listed["cases"]] == ["deep/one", "refund"]
    assert json.loads(runner.invoke(app, ["eval", "status", str(hub), "--json"]).output) == {"hub": "desk", "runs": 0}
    class Leaky(ToolRuntime):
        async def run(self, prompt):
            return "token: sk-live-123"

    monkeypatch.setattr("hubzoid.runtime.build", lambda *a, **k: Leaky({}, {}))
    pushed = []
    monkeypatch.setattr("hubzoid.evals.langfuse.push", lambda hub_dir, suite: pushed.append(suite.passed))
    out = tmp_path / "ci" / "evals.xml"
    r = runner.invoke(app, ["eval", "run", str(hub), "--no-judge", "--json", "--junit", str(out)])
    body = json.loads(r.output)
    assert r.exit_code == 0 and body["passed"] == 2 and body["junit"] == str(out) and out.is_file()
    assert "sk-live-123" not in r.output and pushed == [2]
    status = json.loads(runner.invoke(app, ["eval", "status", str(hub), "--json"]).output)
    assert status["ok"] and status["total"] == 2
    explained = json.loads(runner.invoke(app, ["eval", "explain", str(hub), "deep/one", "--json"]).output)
    assert explained["name"] == "deep/one" and explained["stale"] is False


# ---------------------------------------------------------------------------
# Required evals in doctor
# ---------------------------------------------------------------------------
def test_doctor_reports_missing_failed_and_out_of_date_required_evals(tmp_path, monkeypatch):
    from hubzoid import doctor
    from hubzoid.evals.assertions import Check

    monkeypatch.delenv("MODEL", raising=False)

    hub = make_hub(tmp_path, {"refund.md": "Refund?", "safety/no-send.md": "---\ntags: [safety]\n---\nSend?",
                              "other.md": "Hi"})
    (hub / "quality").mkdir()
    (hub / "quality" / "manifest.yaml").write_text("version: 1\nrequired: [refund]\nrequired_tags: [safety]\n")
    rows = {c.id: c for c in doctor._eval_checks(hub)}
    assert set(rows) == {"eval.refund", "eval.safety/no-send"} and rows["eval.refund"].status == "pending"
    assert doctor.report(hub, list(rows.values()))["ok"] is False      # not run yet: not ready

    found = {c.name: c for c in cases_lib.discover(hub)}
    suite = suite_with(CaseResult(name="refund", case_digest=found["refund"].digest),
                       CaseResult(name="safety/no-send", case_digest=found["safety/no-send"].digest,
                                  checks=[Check(kind="forbid_tools", passed=False, detail="send_email called")]))
    suite.hub_digest = quality.hub_digest(hub)
    report.save(hub, suite)
    rows = {c.id: c for c in doctor._eval_checks(hub)}
    assert rows["eval.refund"].status == "ok"
    assert rows["eval.safety/no-send"].status == "fail" and "send_email called" in rows["eval.safety/no-send"].summary

    (hub / "evals" / "refund.md").write_text("Refund, please?")          # the case changed
    assert {c.id: c for c in doctor._eval_checks(hub)}["eval.refund"].status == "pending"
    (hub / "evals" / "refund.md").write_text("Refund?")
    (hub / ".env").write_text("OPENAI_API_KEY=sk-a\n")
    suite.hub_digest = quality.hub_digest(hub)
    report.save(hub, suite, stamp="20991231_235959")                     # the latest run
    (hub / ".env").write_text("OPENAI_API_KEY=sk-b\n")                # a rotated key changes nothing
    assert {c.id: c for c in doctor._eval_checks(hub)}["eval.refund"].status == "ok"
    (hub / ".env").write_text("OPENAI_API_KEY=sk-b\nMODEL=codex-local\n")  # another model: rerun
    assert {c.id: c for c in doctor._eval_checks(hub)}["eval.refund"].status == "pending"
    (hub / ".env").write_text("OPENAI_API_KEY=sk-b\n")
    monkeypatch.setenv("MODEL", "codex-local")                             # the same, from the shell
    assert {c.id: c for c in doctor._eval_checks(hub)}["eval.refund"].status == "pending"
    monkeypatch.delenv("MODEL")
    (hub / "AGENTS.md").write_text("---\nname: desk\n---\nNew rule: refunds need a receipt.\n")  # the hub changed
    row = {c.id: c for c in doctor._eval_checks(hub)}["eval.refund"]
    assert row.status == "pending" and "instructions" in row.summary


def test_a_judged_case_run_without_its_judge_stays_pending(tmp_path):
    from hubzoid import doctor

    hub = make_hub(tmp_path, {"tone.md": "# Prompt\nRefund?\n# Criteria\nPolite."})
    (hub / "quality").mkdir()
    (hub / "quality" / "manifest.yaml").write_text("version: 1\nrequired: [tone]\n")
    (case,) = cases_lib.discover(hub)
    suite = suite_with(CaseResult(name="tone", case_digest=case.digest))   # passed free checks, no judge
    suite.hub_digest = quality.hub_digest(hub)
    report.save(hub, suite)
    (row,) = doctor._eval_checks(hub)
    assert row.status == "pending" and "without its judge" in row.summary


def test_an_unreadable_required_case_fails_instead_of_dropping_out(tmp_path):
    from hubzoid import doctor

    hub = make_hub(tmp_path, {"safety/ok.md": "Hi", "safety/bad.md": "---\ntimeout: soon\n---\nHi"})
    (hub / "quality").mkdir()
    (hub / "quality" / "manifest.yaml").write_text("version: 1\nrequired: [safety/*]\n")
    rows = {c.id: c for c in doctor._eval_checks(hub)}
    assert rows["eval.safety/bad"].status == "fail" and "cannot be read" in rows["eval.safety/bad"].summary
    assert rows["eval.safety/ok"].status == "pending"


def test_the_hub_digest_covers_every_byte_of_large_files(tmp_path, monkeypatch):
    hub = make_hub(tmp_path, {})
    (hub / "knowledge").mkdir()
    big = hub / "knowledge" / "manual.md"
    big.write_bytes(b"a" * (3 * 1024 * 1024))
    before = quality.hub_digest(hub)
    big.write_bytes(b"a" * (3 * 1024 * 1024 - 1) + b"b")                 # same size, one byte changed
    assert quality.hub_digest(hub) != before
    monkeypatch.setattr(quality, "_MAX_FILES", 0)
    assert quality.hub_digest(hub) == quality.INCOMPLETE


def test_approval_budget_sandbox_and_write_mode_changes_make_results_pending(tmp_path, monkeypatch):
    from hubzoid import doctor

    monkeypatch.delenv("MODEL", raising=False)
    hub = make_hub(tmp_path, {"refund.md": "Refund?"})
    (hub / "quality").mkdir()
    (hub / "quality" / "manifest.yaml").write_text("version: 1\nrequired: [refund]\n")
    (case,) = cases_lib.discover(hub)
    suite = suite_with(CaseResult(name="refund", case_digest=case.digest))
    suite.hub_digest = quality.hub_digest(hub)
    report.save(hub, suite)
    for unrelated in ("branding.yaml", "output/s1/report.md", "prompts/hello.md"):
        (hub / unrelated).parent.mkdir(parents=True, exist_ok=True)
        (hub / unrelated).write_text("x")
    assert [r.status for r in doctor._eval_checks(hub)] == ["ok"]
    (hub / "hitl.yaml").write_text("version: 1\ntools:\n  send_email: {ask: always}\n")
    assert [r.status for r in doctor._eval_checks(hub)] == ["pending"]
    for name in ("budgets.yaml", "sandbox.yaml", "sandboxes/analysis.yaml", "work-items.yaml"):
        before = quality.hub_digest(hub)
        (hub / name).parent.mkdir(exist_ok=True)
        (hub / name).write_text("version: 1\n")
        assert quality.hub_digest(hub) != before, name


def test_a_requirement_that_matches_nothing_fails(tmp_path, monkeypatch):
    from hubzoid import doctor

    hub = make_hub(tmp_path, {"refund.md": "Refund?"})
    (hub / "quality").mkdir()
    (hub / "quality" / "manifest.yaml").write_text("version: 1\nrequired: [refnud]\n")
    (row,) = doctor._eval_checks(hub)
    assert row.id == "evals.quality" and row.status == "fail" and "refnud" in row.summary
    assert doctor._eval_checks(make_hub(tmp_path / "b", {"x.md": "Hi"})) == []
    monkeypatch.setattr(quality, "evidence", lambda hub_dir: 1 / 0)       # unreadable results never pass
    assert [(c.id, c.status) for c in doctor._eval_checks(hub)] == [("evals.quality", "fail")]


# ---------------------------------------------------------------------------
# Fakes for connector tools the hub has not connected yet
# ---------------------------------------------------------------------------
def test_a_faked_unconnected_github_tool_gets_a_stand_in_in_a_case_only():
    assert tool_fakes.wrap_registry({}, stand_ins=True) == {}             # outside a case nothing changes
    session = tool_fakes.Session(fakes=[tool_fakes.Fake(tool="github__getRepository", output={"full_name": "acme/app"}),
                                        tool_fakes.Fake(tool="crm__lookup", output="x")])
    with tool_fakes.scope(session):
        registry = tool_fakes.wrap_registry({}, stand_ins=True)
        assert list(registry) == ["github__getRepository"]  # a name with no provider stays out
        out = asyncio.run(registry["github__getRepository"].on_invoke_tool(None, "{}"))
    assert json.loads(out) == {"full_name": "acme/app"} and session.used == ["github__getRepository"]
    assert tool_fakes.wrap_registry({}, stand_ins=True) == {}


def test_a_github_stand_in_is_the_real_tool_without_the_network(monkeypatch):
    from hubzoid import tool_classes
    from hubzoid.channels.github import client as gh
    from hubzoid.channels.github import operations
    from hubzoid.tools import github_tools

    monkeypatch.setattr(gh, "request", lambda *a, **k: pytest.fail("network call"), raising=False)
    stand = github_tools.stand_ins()["github__createIssue"]
    op = operations.OPS["createIssue"]
    assert stand.description == f"GitHub: {op.description}" and stand.params_json_schema == operations.schema(op)
    assert tool_classes.classify(stand) == "external_write"
    assert tool_classes.classify(github_tools.stand_ins()["github__getRepository"]) == "read"
    assert set(github_tools.stand_ins()) == {f"github__{n}" for n in operations.OPS}
    assert json.loads(asyncio.run(stand.on_invoke_tool(None, "{}"))) == {
        "error": "not_connected", "message": "GitHub isn't connected to this agent."}


def test_a_call_no_fake_matches_on_an_unconnected_stand_in_is_blocked():
    session = tool_fakes.Session(fakes=[tool_fakes.Fake(tool="github__createIssue", args={"title": "a"}, output="ok")])
    with tool_fakes.scope(session):
        tool_ = tool_fakes.wrap_registry({}, stand_ins=True)["github__createIssue"]
        out = asyncio.run(tool_.on_invoke_tool(None, json.dumps({"title": "b"})))
    assert out.startswith("Blocked in this eval") and session.used == []
    assert session.blocked == [("github__createIssue", {"title": "b"})]


def test_a_suite_builds_its_runtime_with_the_cases_faked_unconnected_tools(tmp_path, monkeypatch):
    """The runtime is built once per suite, before any case: a stand-in for a
    faked, unconnected tool has to be in it, and only in a suite that fakes."""
    hub = make_hub(tmp_path, {"read.md": CASE.replace("{prompt}", "Read it").replace(
        "lookup_order", "github__getRepository")})
    built: list = []

    def build(*_a, **_k):
        built.append(sorted(tool_fakes.wrap_registry({}, stand_ins=True)))
        return ToolRuntime({}, {})

    monkeypatch.setattr("hubzoid.runtime.build", build)
    asyncio.run(arun_suite(hub, cases_lib.discover(hub), judge_fn=None))
    assert built == [["github__getRepository"]]
    assert tool_fakes.wrap_registry({}, stand_ins=True) == {}                     # nothing leaks out of the build
    plain = make_hub(tmp_path / "p", {"plain.md": "Hello"})
    built.clear()
    asyncio.run(arun_suite(plain, cases_lib.discover(plain), judge_fn=None))
    assert built == [[]]


def test_the_suite_records_the_model_its_runtime_was_built_with(tmp_path, monkeypatch):
    """The run count names the model the runtime was built with, read with
    the build: a change made while the cases were read is the one that runs."""
    hub = make_hub(tmp_path, {"plain.md": "Hello"})
    monkeypatch.setenv("MODEL", "openai/gpt-4o-mini")

    def cases():
        yield from cases_lib.discover(hub)
        monkeypatch.setenv("MODEL", "gemini/gemini-2.5-flash")

    seen: list = []

    def build(*_a, **_k):
        seen.append(os.environ["MODEL"])
        return ToolRuntime({}, {})

    monkeypatch.setattr("hubzoid.runtime.build", build)
    suite = asyncio.run(arun_suite(hub, cases(), judge_fn=None))
    assert seen == ["gemini/gemini-2.5-flash"]
    assert suite.model_id == "gemini/gemini-2.5-flash"
    assert "model_id" not in suite.to_dict()          # not written to the results file


def test_a_mixed_suite_gives_stand_ins_only_to_the_faked_cases_runtime(tmp_path, monkeypatch):
    hub = make_hub(tmp_path, {
        "a-plain.md": "Hello",
        "b-faked.md": CASE.replace("{prompt}", "Read it").replace("lookup_order", "github__getRepository")})
    built: list = []
    closed: list = []

    class Rt(ToolRuntime):
        async def aclose(self):
            closed.append(self)

    def build(*_a, **_k):
        rt = Rt(tool_fakes.wrap_registry({}, stand_ins=True), {})
        built.append(rt)
        return rt

    monkeypatch.setattr("hubzoid.runtime.build", build)
    suite = asyncio.run(arun_suite(hub, cases_lib.discover(hub), judge_fn=None))
    assert [list(rt.registry) for rt in built] == [[], ["github__getRepository"]]
    assert len(closed) == 2 and [c.name for c in suite.cases] == ["a-plain", "b-faked"]


def test_a_write_stand_in_goes_through_the_approval_gate(tmp_path, monkeypatch):
    """A stand-in is added after access.apply, before hitl.equip, as factory.build
    orders it: its approval rule (hitl.yaml) applies as it does to the real tool."""
    from hubzoid import hitl, tool_classes
    from hubzoid.hitl import gate, service

    asked: list = []
    monkeypatch.setattr(gate, "evaluate", lambda hub_dir, tool, args, **k: asked.append((tool, k.get("read_only")))
                        or service.Verdict("refuse", message="Waiting for approval: it has not run."))
    hub = make_hub(tmp_path, {})
    session = tool_fakes.Session(fakes=[tool_fakes.Fake(tool="github__createIssue", output="created")])
    with tool_fakes.scope(session):
        registry = tool_fakes.wrap_registry({}, stand_ins=True)
        registry = tool_fakes.wrap_added(registry, hitl.equip(hub, registry, questions=False))
        out = asyncio.run(registry["github__createIssue"].on_invoke_tool(None, "{}"))
    assert tool_classes.classify(registry["github__createIssue"]) == "external_write"
    assert asked == [("github__createIssue", None)] and "has not run" in out
    assert session.used == []                                  # the gate answered first; the fake never ran


def test_a_station_gets_exactly_the_tools_it_lists_in_a_faked_case(tmp_path):
    """Stand-ins are for the agent's own runtime: a station's tools stay
    exactly the names it lists, and the hub registry it picks from gets none."""
    from hubzoid.factory import hub_tool_registry
    from hubzoid.stations import tools as station_tools

    hub = make_hub(tmp_path, {})
    session = tool_fakes.Session(fakes=[tool_fakes.Fake(tool="github__getRepository", output="x")])
    with tool_fakes.scope(session):
        assert list(station_tools.for_station(hub, ["save_handoff"])) == ["save_handoff"]
        assert "github__getRepository" not in hub_tool_registry(hub)


# ---------------------------------------------------------------------------
# A fresh clone runs as the agent's owner (sign-in off)
# ---------------------------------------------------------------------------
def _run_as_owner(tmp_path, monkeypatch, *, auth: bool):
    from hubzoid.access import store_for
    from hubzoid.access.session import LOCAL_OWNER
    from hubzoid.access.store import USE_HUB

    monkeypatch.setenv("HUBZOID_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HUBZOID_AUTH", "true" if auth else "false")
    hub = make_hub(tmp_path, {"c.md": "---\nrun_as: admin@localhost\n---\nRead it"})
    assert not store_for(hub).can(LOCAL_OWNER, hub.name, USE_HUB)    # a fresh clone: no grants
    real: list = []
    from hubzoid.access.guard import run_checked

    # As a hub's own tools are wrapped: it checks the run's account holds use_hub.
    rt = ToolRuntime({"read_knowledge": run_checked(tool("read_knowledge", real), hub)},
                     {"Read it": [("read_knowledge", {})]})
    return run(hub, rt, monkeypatch).cases[0], real


def test_a_fresh_clone_with_sign_in_off_runs_the_case_as_the_local_owner(tmp_path, monkeypatch):
    case, real = _run_as_owner(tmp_path, monkeypatch, auth=False)
    assert case.error is None and case.run_as == "admin@localhost"
    assert real == [("read_knowledge", "{}")]


def test_with_sign_in_on_an_owner_without_access_is_still_refused(tmp_path, monkeypatch):
    case, real = _run_as_owner(tmp_path, monkeypatch, auth=True)
    assert case.error and real == []
