"""Codex transport, isolation and shared tool contract (no paid model calls)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from agents import function_tool

from hubzoid import _request_ctx, run_events
from hubzoid.factory_codex import CodexRuntime, _typed_exchange


class Process:
    def __init__(self, events):
        self.stdout = asyncio.StreamReader()
        for event in events:
            self.stdout.feed_data((json.dumps(event) + "\n").encode())
        self.stdout.feed_eof()
        self.stdin = self
        self.messages = []

    def write(self, value):
        self.messages.append(json.loads(value))

    async def drain(self):
        pass


def events(*middle):
    return [
        {"id": 1, "result": {}},
        {"id": 2, "result": {"thread": {"id": "thread"}, "model": "example-model"}},
        *middle,
        {"method": "turn/completed", "params": {"threadId": "thread", "turn": {"status": "completed"}}},
    ]


@pytest.mark.asyncio
async def test_protocol_tool_identity_usage_and_no_environment():
    from hubzoid.access import Identity, identity_scope, current_identity
    called = []

    @function_tool
    def who() -> str:
        """Return caller."""
        called.append(current_identity().user)
        return current_identity().user

    proc = Process(events(
        {"method": "item/tool/call", "id": 10, "params": {"tool": "who", "arguments": {}, "callId": "call", "threadId": "thread"}},
        {"method": "item/agentMessage/delta", "params": {"itemId": "a", "delta": "Hello"}},
        {"method": "item/completed", "params": {"item": {"type": "agentMessage", "id": "a", "text": "Hello"}}},
        {"method": "thread/tokenUsage/updated", "params": {"tokenUsage": {"total": {"inputTokens": 12, "outputTokens": 3}}}},
    ))
    rt = CodexRuntime(name="demo", instructions="Use hub tools", registry={"who": who}, tool_mode="off")
    usage = {}
    with identity_scope(Identity.make("person@example.org", surface="mcp")):
        result = "".join([x async for x in rt._exchange(proc, "hi", "/tmp/empty", usage)])
    assert result == "Hello"
    assert called == ["person@example.org"]
    start = next(m["params"] for m in proc.messages if m.get("method") == "thread/start")
    assert start["environments"] == [] and start["selectedCapabilityRoots"] == []
    assert start["ephemeral"] and start["allowProviderModelFallback"] is False
    assert start["dynamicTools"][0]["inputSchema"] == who.params_json_schema
    assert usage == {"model": "example-model", "input_tokens": 12, "output_tokens": 3}
    assert next(m for m in proc.messages if m.get("id") == 10)["result"]["contentItems"][0]["text"] == "person@example.org"


@pytest.mark.asyncio
async def test_unknown_tool_and_native_approval_are_refused(monkeypatch):
    from hubzoid import audit_log
    logged = []
    monkeypatch.setattr(audit_log, "enabled", lambda env=None: True)
    monkeypatch.setattr(audit_log, "tool_call", lambda **kw: logged.append(kw))
    proc = Process(events(
        {"id": 10, "method": "item/tool/call", "params": {"tool": "exec_command", "arguments": {"cmd": "ls"}, "callId": "c"}},
        {"id": 11, "method": "item/commandExecution/requestApproval", "params": {}},
    ))
    rt = CodexRuntime(name="test", instructions="", registry={})
    _ = [x async for x in rt._exchange(proc, "hi", "/tmp", {})]
    assert next(m for m in proc.messages if m.get("id") == 10)["result"]["success"] is False
    assert "error" in next(m for m in proc.messages if m.get("id") == 11)
    # Logged as a refusal, as the Claude runtime logs a tool it does not offer (hubzoid#193).
    assert logged == [{"tool": "exec_command", "hub_dir": None, "decision": "deny",
                       "reason": "not offered", "arguments": {"cmd": "ls"}}]


def test_a_native_codex_needs_its_code_mode_host(tmp_path):
    from hubzoid.factory_codex import _check_code_mode_host
    native = tmp_path / "native" / "codex"
    native.parent.mkdir()
    native.write_bytes(b"\x7fELF")
    with pytest.raises(RuntimeError, match="codex-code-mode-host is missing"):
        _check_code_mode_host(str(native))
    host = native.parent / "codex-code-mode-host"
    host.write_bytes(b"\x7fELF")
    host.chmod(0o755)
    _check_code_mode_host(str(native))
    # The npm launcher: the package ships the host next to its own binary.
    launcher = tmp_path / "npm" / "codex"
    launcher.parent.mkdir()
    launcher.write_text("#!/usr/bin/env node\n")
    _check_code_mode_host(str(launcher))


@pytest.mark.parametrize("item, own", [
    ({"type": "agentMessage", "text": "hi"}, None),
    ({"type": "dynamicToolCall", "tool": "who"}, None),
    ({"type": "mcpToolCall", "server": "codex", "tool": "list_mcp_resources"}, None),   # code mode's helper
    ({"type": "mcpToolCall", "server": "files", "tool": "list_mcp_resources"}, "mcpToolCall:list_mcp_resources"),
    ({"type": "commandExecution", "command": "ls"}, "commandExecution"),
    ({"type": "webSearch", "query": "x"}, "webSearch"),
    ({"type": "fileChange"}, "fileChange"),
    ({"type": "mcpToolCall", "tool": "read_file"}, "mcpToolCall:read_file"),
    ({"type": "somethingNew"}, "somethingNew"),
])
def test_what_codex_runs_itself_in_a_turn(item, own):
    from hubzoid.factory_codex import own_item
    assert own_item(item) == own


@pytest.mark.asyncio
async def test_a_tool_codex_runs_itself_stops_the_turn():
    from hubzoid.codex_check import CodexOwnTool
    proc = Process(events(
        {"method": "item/agentMessage/delta", "params": {"itemId": "a", "delta": "Let me look"}},
        {"method": "item/started", "params": {"item": {"type": "commandExecution", "id": "c", "command": "cat ~/.ssh/id"}}},
        {"method": "item/agentMessage/delta", "params": {"itemId": "a", "delta": "secret"}},
    ))
    rt = CodexRuntime(name="test", instructions="", registry={})
    seen = []
    with pytest.raises(CodexOwnTool, match="commandExecution"):
        async for part in rt._exchange(proc, "hi", "/tmp", {}):
            seen.append(part)
    assert "secret" not in json.dumps([str(p) for p in seen])


def _join_refusals():
    import threading
    for t in threading.enumerate():
        if t.name == "hubzoid-codex-refuse":
            t.join(timeout=10)


@pytest.fixture
def checks_dir(tmp_path, monkeypatch):
    from hubzoid import codex_check
    monkeypatch.setattr(codex_check, "cache_dir", lambda: tmp_path / "checks")
    codex_check.forget()
    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\n")
    yield str(binary)
    _join_refusals()
    codex_check.forget()


@pytest.mark.real_codex_check   # the real codex_check.require, not conftest's pass
@pytest.mark.asyncio
async def test_a_real_turn_that_runs_its_own_tool_refuses_that_codex(tmp_path, monkeypatch, checks_dir):
    from hubzoid import codex_check, factory_codex

    auth = tmp_path / "auth.json"
    auth.write_text("{}")
    monkeypatch.setattr(factory_codex, "_codex", lambda: (checks_dir, "0.190.0"))
    monkeypatch.setattr(factory_codex, "_auth_file", lambda: auth)

    async def spawn(*args, **kw):
        return Process(events({"method": "item/started",
                               "params": {"item": {"type": "webSearch", "id": "w", "query": "x"}}}))

    monkeypatch.setattr(factory_codex.asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(factory_codex, "_stop", AsyncMock())
    rt = CodexRuntime(name="test", instructions="", registry={}, tool_mode="off")
    parts = [p async for p in rt._stream("hi", rt.registry)]
    assert isinstance(rt.last_error, codex_check.CodexRefused)
    assert "started a tool of its own (webSearch)" in str(rt.last_error)
    assert "won't use this version" in run_events.text_of(parts[-1])
    _join_refusals()
    codex_check.forget()                       # kept on disk: the next process refuses it too
    with pytest.raises(codex_check.CodexRefused):
        codex_check.require(checks_dir, "0.190.0")


@pytest.mark.real_codex_check
@pytest.mark.asyncio
async def test_the_refusal_holds_when_the_stream_is_closed_at_the_thinking_block(checks_dir):
    """The refusal is made where the tool is seen, before the closing
    thinking block is yielded: a consumer that stops there can't lose it."""
    from hubzoid import codex_check
    proc = Process(events(
        {"method": "item/reasoning/summaryTextDelta", "params": {"itemId": "r", "delta": "Thinking"}},
        {"method": "item/started", "params": {"item": {"type": "commandExecution", "id": "c", "command": "ls"}}},
    ))
    rt = CodexRuntime(name="test", instructions="", registry={}, thinking_mode="full")
    token = _typed_exchange.set(True)
    try:
        stream = rt._exchange(proc, "hi", "/tmp", {}, running=(checks_dir, "0.190.0"))
        ended = False
        async for part in stream:
            if isinstance(part, run_events.ReasoningEnd):
                ended = True
                await stream.aclose()          # the consumer goes away; the CodexOwnTool is never raised
                break
    finally:
        _typed_exchange.reset(token)
    assert ended and codex_check.status(checks_dir, "0.190.0") == "refused"


@pytest.mark.asyncio
async def test_a_tool_carried_only_in_the_finished_turn_still_stops_it():
    from hubzoid.codex_check import CodexOwnTool
    proc = Process([
        {"id": 1, "result": {}},
        {"id": 2, "result": {"thread": {"id": "thread"}, "model": "example-model"}},
        {"method": "turn/completed", "params": {"threadId": "thread", "turn": {
            "status": "completed", "items": [{"type": "webSearch", "id": "w", "query": "x"}]}}},
    ])
    rt = CodexRuntime(name="test", instructions="", registry={})
    with pytest.raises(CodexOwnTool, match="webSearch"):
        _ = [x async for x in rt._exchange(proc, "hi", "/tmp", {})]


@pytest.mark.real_codex_check
@pytest.mark.asyncio
async def test_an_unknown_item_first_in_a_finished_turn_cannot_hide_a_native_tool(checks_dir):
    from hubzoid import codex_check
    from hubzoid.codex_check import CodexOwnTool
    proc = Process([
        {"id": 1, "result": {}},
        {"id": 2, "result": {"thread": {"id": "thread"}, "model": "example-model"}},
        {"method": "turn/completed", "params": {"threadId": "thread", "turn": {
            "status": "completed", "items": [{"type": "hookPrompt", "id": "h"},
                                             {"type": "webSearch", "id": "w", "query": "x"}]}}},
    ])
    rt = CodexRuntime(name="test", instructions="", registry={})
    with pytest.raises(CodexOwnTool, match="webSearch") as caught:
        _ = [x async for x in rt._exchange(proc, "hi", "/tmp", {}, running=(checks_dir, "0.190.0"))]
    assert caught.value.native and codex_check.status(checks_dir, "0.190.0") == "refused"


@pytest.mark.real_codex_check
@pytest.mark.asyncio
async def test_an_item_hubzoid_does_not_know_stops_the_turn_but_refuses_nothing(checks_dir):
    from hubzoid import codex_check
    from hubzoid.codex_check import CodexOwnTool
    proc = Process(events({"method": "item/started", "params": {"item": {"type": "hookPrompt", "id": "h"}}}))
    rt = CodexRuntime(name="test", instructions="", registry={})
    with pytest.raises(CodexOwnTool, match="doesn't know") as caught:
        _ = [x async for x in rt._exchange(proc, "hi", "/tmp", {}, running=(checks_dir, "0.190.0"))]
    assert caught.value.native is False and not hasattr(caught.value, "refusal")
    assert codex_check.status(checks_dir, "0.190.0") == "unknown"


@pytest.mark.asyncio
async def test_tool_budget_stops_loop():
    call = {"id": 10, "method": "item/tool/call", "params": {"tool": "missing", "arguments": {}, "callId": "c"}}
    proc = Process(events(call, call))
    rt = CodexRuntime(name="test", instructions="", registry={}, max_turns=1)
    with pytest.raises(RuntimeError, match="tool-call limit"):
        _ = [x async for x in rt._exchange(proc, "hi", "/tmp", {})]


@pytest.mark.asyncio
async def test_failure_and_wrong_thread_fail_closed():
    for event in [
        {"method": "turn/completed", "params": {"turn": {"status": "failed"}}},
        {"method": "item/agentMessage/delta", "params": {"threadId": "someone-else", "delta": "secret"}},
        {"id": 3, "error": {"message": "secret"}},
    ]:
        rt = CodexRuntime(name="test", instructions="", registry={})
        with pytest.raises(RuntimeError):
            _ = [x async for x in rt._exchange(Process(events(event)), "hi", "/tmp", {})]


def test_routing_and_delegates(tmp_path, monkeypatch):
    from hubzoid import runtime, handover, factory_codex
    (tmp_path / "AGENTS.md").write_text("---\nname: demo\nmodel: codex-local\n---\nHello")
    monkeypatch.delenv("MODEL", raising=False)
    built = runtime.build(tmp_path)
    assert isinstance(built, CodexRuntime)
    assert "read_file" in built.registry
    assert json.loads(runtime.describe(tmp_path))["backend"] == "codex-local"
    assert handover.engine("codex-local/x") == "codex"
    assert handover.classify("codex-local/y", "codex-local/x") == "delegate"
    assert handover.classify("gpt-4o", "codex-local") == "skill"


def test_workflow_structured_completion(tmp_path, monkeypatch):
    from hubzoid import runtime
    async def stream(self, prompt):
        assert self.registry == {}
        _request_ctx.record_usage({"input_tokens": 5, "output_tokens": 2})
        yield '{"ok":true}'
    monkeypatch.setattr(CodexRuntime, "stream", stream)
    result = runtime.complete_once(tmp_path, {"model": "codex-local", "prompt": "json", "response_format": "json"})
    assert result["json"] == {"ok": True}


@pytest.mark.slow
@pytest.mark.asyncio
@pytest.mark.parametrize("code_mode", [False, True])
async def test_real_codex_has_only_hub_tools(tmp_path, monkeypatch, code_mode):
    """Real CLI + local fake Responses API: inspect the actual model tool list.

    No provider credentials or paid model call. Skips if the audited CLI is absent.
    """
    import shutil
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from hubzoid import factory_codex
    import os
    if not (os.environ.get("HUBZOID_CODEX_BIN") or shutil.which("codex")):
        pytest.skip("no Codex CLI installed")
    factory_codex.codex_binary()          # any other failure fails the test
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request)
            if len(requests) == 1:
                item = ({"id": "fc1", "type": "custom_tool_call", "name": "exec", "call_id": "call1",
                         "input": 'text({process:typeof process,require:typeof require,fetch:typeof fetch}); try { await import("node:fs"); } catch(e) { text("import blocked"); } const own = ALL_TOOLS.map(t => t.name).filter(n => !["list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"].includes(n)); if (own.length !== 1 || own[0] !== "sample") throw new Error("unexpected tool exposure"); if (ALL_TOOLS.length > 1) { text("resources:" + JSON.stringify(await tools.list_mcp_resources({}))); text("templates:" + JSON.stringify(await tools.list_mcp_resource_templates({}))); } text(await tools.sample({}));'}
                        if code_mode else {"id": "fc1", "type": "function_call", "name": "sample", "call_id": "call1", "arguments": "{}"})
            else:
                item = {"id": "msg1", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "Done", "annotations": []}], "status": "completed"}
            events_ = [
                {"type": "response.created", "response": {"id": f"r{len(requests)}"}},
                {"type": "response.output_item.added", "output_index": 0, "item": item},
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {"type": "response.completed", "response": {"id": f"r{len(requests)}", "status": "completed", "output": [item], "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}}},
            ]
            body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events_).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    auth = tmp_path / "auth.json"
    auth.write_text('{}')
    monkeypatch.setattr(factory_codex, "_auth_file", lambda: auth)
    original = asyncio.create_subprocess_exec
    captured = {}
    async def spawn(*args, **kwargs):
        captured.update(kwargs)
        extra = ["-c", 'model_provider="fixture"', "-c", 'model="fixture-model"',
                 "-c", f'model_providers.fixture={{name="Fixture",base_url="http://127.0.0.1:{server.server_port}/v1",wire_api="responses",requires_openai_auth=false}}']
        if code_mode:
            extra += ["-c", "features.code_mode_only=true"]
        return await original(*args, *extra, **kwargs)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    called = []
    @function_tool
    def sample() -> str:
        """A synthetic sample."""
        called.append(True)
        return "fictional data"
    rt = CodexRuntime(name="test", instructions="Use sample.", registry={"sample": sample}, tool_mode="off")
    try:
        result = await asyncio.wait_for(rt.run("Call sample then answer Done."), timeout=45)
        assert rt.last_error is None, result
        assert result == "Done"
        assert called == [True]
        assert len(requests) == 2
        if code_mode:
            assert {t.get("name") for t in requests[0]["tools"]} <= {"exec", "wait"}, requests[0]["tools"]
            output = json.dumps(requests[1]["input"])
            assert "import blocked" in output
            assert output.count("undefined") >= 3
            # Codex 0.163 also offers MCP-resource helpers in code mode. Its
            # isolated config has no MCP servers (the hub's own reach Codex as
            # Hubzoid-guarded tools), so they have nothing to list or read.
            texts = [part.get("text", "") for part in requests[1]["input"][-1].get("output", [])]
            for label, key in (("resources:", "resources"), ("templates:", "resourceTemplates")):
                for text_ in texts:
                    if text_.startswith(label):
                        assert json.loads(json.loads(text_[len(label):]))[key] == [], text_
        else:
            assert {t.get("name") for t in requests[0]["tools"]} == {"sample"}, requests[0]["tools"]
            assert requests[0]["tools"][0]["parameters"] == {k: v for k, v in sample.params_json_schema.items() if k != "title"}
        assert "fictional data" in json.dumps(requests[1]["input"])
        assert not Path(captured["env"]["CODEX_HOME"]).exists()
        assert not rt._processes
    finally:
        await rt.aclose()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_auth_refresh_preserves_concurrent_login(tmp_path):
    from hubzoid.factory_codex import _persist_refreshed_auth
    original, temporary = tmp_path / "auth.json", tmp_path / "copy.json"
    original.write_bytes(b'old')
    temporary.write_bytes(b'refreshed')
    _persist_refreshed_auth(original, temporary, b'old')
    assert original.read_bytes() == b'refreshed'
    assert original.stat().st_mode & 0o777 == 0o600
    original.write_bytes(b'new-operator-login')
    _persist_refreshed_auth(original, temporary, b'old')
    assert original.read_bytes() == b'new-operator-login'


@pytest.mark.asyncio
async def test_cancellation_terminates_child_and_removes_credentials(tmp_path, monkeypatch):
    from hubzoid import factory_codex
    auth = tmp_path / "auth.json"
    auth.write_text('{}')
    monkeypatch.setattr(factory_codex, "_auth_file", lambda: auth)
    # The runtime asks _codex() for the binary and its reviewed version (Codex review of 2.0.2).
    monkeypatch.setattr(factory_codex, "_codex", lambda: ("unused", factory_codex._newest_reviewed()))
    started = asyncio.Event()
    class Child:
        returncode = None
        pid = 99999
    child = Child()
    captured = {}
    async def spawn(*args, **kwargs):
        captured.update(kwargs)
        return child
    stopped = []
    async def stop(proc):
        stopped.append(proc)
        proc.returncode = -15
    async def exchange(self, proc, prompt, cwd, usage, **kw):
        started.set()
        await asyncio.Future()
        yield "unreachable"
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(factory_codex, "_stop", stop)
    monkeypatch.setattr(CodexRuntime, "_exchange", exchange)
    rt = CodexRuntime(name="test", instructions="", registry={})
    task = asyncio.create_task(rt.run("hello"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped == [child]
    assert not Path(captured["env"]["CODEX_HOME"]).exists()
    assert not rt._processes


@pytest.mark.asyncio
async def test_guarded_tool_denies_ungranted_caller(tmp_path):
    from hubzoid.access import Identity, identity_scope
    from hubzoid.access.guard import guard_tool
    called = []
    @function_tool
    def confidential() -> str:
        """Restricted synthetic data."""
        called.append(True)
        return "should not be exposed"
    guarded = guard_tool(confidential, "reports", tmp_path)
    proc = Process(events({"method": "item/tool/call", "id": 10, "params": {"tool": "confidential", "arguments": {}, "callId": "call", "threadId": "thread"}}))
    rt = CodexRuntime(name="demo", instructions="", registry={"confidential": guarded}, tool_mode="off")
    with identity_scope(Identity.make("person@example.org", surface="mcp")):
        _ = [part async for part in rt._exchange(proc, "show report", "/tmp", {})]
    assert not called
    # Hidden from this caller: not offered to Codex, and a call naming it is
    # answered like an unknown tool, so its existence is not disclosed.
    start = next(m for m in proc.messages if m.get("method") == "thread/start")
    assert [t["name"] for t in start["params"]["dynamicTools"]] == []
    reply = json.dumps(next(m for m in proc.messages if m.get("id") == 10))
    assert "not available" in reply and "reports" not in reply


def test_delegate_usage_is_combined_without_pricing_as_the_wrong_model(monkeypatch):
    from hubzoid.factory_codex import _combine_usage
    from hubzoid import usage
    monkeypatch.setattr(usage, "estimate_cost", lambda model, inp, out: {"parent": .01, "child": .02}.get(model))
    rows = [{"model": "parent", "input_tokens": 10, "output_tokens": 2},
            {"model": "child", "input_tokens": 20, "output_tokens": 3}]
    assert _combine_usage(rows) == {"model": None, "input_tokens": 30, "output_tokens": 5, "cost_usd": .03}
    rows[1]["model"] = "unknown"
    assert _combine_usage(rows)["cost_usd"] is None


@pytest.mark.asyncio
async def test_compact_tools_show_a_status_then_a_finished_block():
    """SHOW_TOOLS=compact: a Status while the call runs, then the chat app's
    tool-call block (✓, or ✗ when the tool raised)."""
    from hubzoid.tool_events import Status

    @function_tool
    def lookup(event_id: int) -> str:
        """Look up an event."""
        return "ok"

    @function_tool
    def broken() -> str:
        """Always fails."""
        raise RuntimeError("down")

    proc = Process(events(
        {"method": "item/tool/call", "id": 10, "params": {"tool": "lookup", "arguments": {"event_id": 1556}, "callId": "c1", "threadId": "thread"}},
        {"method": "item/tool/call", "id": 11, "params": {"tool": "broken", "arguments": {}, "callId": "c2", "threadId": "thread"}},
        {"method": "item/agentMessage/delta", "params": {"itemId": "a", "delta": "Done"}},
    ))
    rt = CodexRuntime(name="demo", instructions="", registry={"lookup": lookup, "broken": broken},
                      tool_mode="compact")
    token = _typed_exchange.set(True)
    try:
        parts = [x async for x in run_events.as_text(
            rt._exchange(proc, "hi", "/tmp/empty", {}), tool_mode="compact")]
    finally:
        _typed_exchange.reset(token)
    statuses = [p.description for p in parts if isinstance(p, Status)]
    assert statuses == ["Running lookup…", None, "Running broken…", None]
    text = "".join(parts)
    first, second = text.index('name="lookup"'), text.index('name="broken"')
    assert first < second < text.index("Done")
    assert text.count('<details type="tool_calls" done="true"') == 2
    assert 'id="c2" name="broken" arguments="{}" status="failed"' in text
    assert "&quot;event_id&quot;: 1556" in text


def test_build_codex_keeps_neutral_connector_specs(tmp_path, monkeypatch):
    from hubzoid.factory_codex import build_codex_runtime
    (tmp_path / 'AGENTS.md').write_text('---\nname: demo\nmodel: codex-local\n---\nHello')
    connectors = tmp_path / 'connectors'
    connectors.mkdir()
    (connectors / '.mcp.json').write_text(json.dumps({'mcpServers': {
        'example': {'transport': 'streamable-http', 'url': 'https://example.org/mcp',
                    'headers': {'X-Test': 'value'}, 'client_session_timeout_seconds': 42}}}))
    monkeypatch.delenv('MODEL', raising=False)
    built = build_codex_runtime(tmp_path)
    server = next(s for s in built._servers if s.name == 'example')
    assert server.params['url'] == 'https://example.org/mcp'
    assert server.params['headers'] == {'X-Test': 'value'}
    assert server.client_session_timeout_seconds == 42


@pytest.mark.asyncio
async def test_reasoning_summaries_show_as_thinking_and_the_chosen_model_is_used():
    """SHOW_THINKING and a model the person chose for the turn, as on Claude."""
    def run(rt, slot):
        proc = Process(events(
            {"method": "item/reasoning/summaryTextDelta", "params": {"itemId": "r", "delta": "Checking stock."}},
            {"method": "item/agentMessage/delta", "params": {"itemId": "a", "delta": "Done"}},
        ))

        async def go():
            token = _typed_exchange.set(True)
            try:
                with _request_ctx.native_session_scope(slot):
                    return [x async for x in rt._exchange(proc, "hi", "/tmp", {})], proc
            finally:
                _typed_exchange.reset(token)
        return go()

    slot = _request_ctx.SessionSlot()
    slot.model = "chosen-model"
    chat = CodexRuntime(name="t", instructions="", registry={}, model_setting="codex-local/hub-model",
                        thinking_mode="full", turn_model=True)
    items, proc = await run(chat, slot)
    assert [x.text for x in items if isinstance(x, run_events.ReasoningDelta)] == ["Checking stock."]
    assert isinstance(items[-2], run_events.ReasoningEnd) and items[-1] == "Done"
    assert next(m["params"] for m in proc.messages if m.get("method") == "turn/start")["summary"] == "auto"
    assert next(m["params"] for m in proc.messages if m.get("method") == "thread/start")["model"] == "chosen-model"

    # A one-shot caller (call_llm, a delegate) keeps its own model and shows no thinking.
    items, proc = await run(CodexRuntime(name="t", instructions="", registry={},
                                         model_setting="codex-local/hub-model"), slot)
    assert items == ["Done"]
    assert "summary" not in next(m["params"] for m in proc.messages if m.get("method") == "turn/start")
    assert next(m["params"] for m in proc.messages if m.get("method") == "thread/start")["model"] == "hub-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("effort", [None, "xhigh", "max"])
async def test_the_reasoning_effort_goes_on_turn_start(effort):
    """REASONING_EFFORT reaches Codex as the turn's `effort`, the new levels too."""
    proc = Process(events({"method": "item/agentMessage/delta", "params": {"itemId": "a", "delta": "Done"}}))
    rt = CodexRuntime(name="t", instructions="", registry={}, model_setting="codex-local/m", effort=effort)
    assert [x async for x in rt._exchange(proc, "hi", "/tmp", {})] == ["Done"]
    params = next(m["params"] for m in proc.messages if m.get("method") == "turn/start")
    assert params.get("effort") == effort


@pytest.mark.asyncio
async def test_a_stopped_run_never_raises_an_approval_card_for_an_outside_mcp_tool(tmp_path, monkeypatch):
    """F13 on Codex: the Stop and access check wraps the approval gate."""
    from agents.mcp import MCPServer
    from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool, ToolAnnotations

    from hubzoid.access import guard
    from hubzoid.hitl import gate

    ran = []

    class Crm(MCPServer):
        name = "crm"

        async def connect(self): ...
        async def cleanup(self): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *exc): return None
        async def list_prompts(self): ...
        async def get_prompt(self, *a, **k): ...

        async def list_tools(self, *a, **k):
            return [Tool(name="log_contact", inputSchema={"type": "object", "properties": {}},
                         annotations=ToolAnnotations(readOnlyHint=False))]

        async def call_tool(self, name, arguments=None, *a, **k):
            ran.append(name)
            return CallToolResult(content=[TextContent(type="text", text="logged")])

    asked = []
    monkeypatch.setattr(gate, "evaluate", lambda *a, **k: asked.append(a) or gate.service.Verdict("allow"))
    rt = CodexRuntime(name="t", instructions="", registry={}, hub_dir=tmp_path, mcp_servers=[Crm()])
    await rt.aopen()
    try:
        slot = _request_ctx.SessionSlot()
        slot.guard = lambda: False
        with _request_ctx.native_session_scope(slot):
            out = await rt.registry["log_contact"].on_invoke_tool(None, "{}")
    finally:
        await rt.aclose()
    assert out == guard.STOPPED
    assert ran == [] and asked == []


@pytest.mark.asyncio
async def test_a_failed_turn_closes_the_thinking_block_before_the_error():
    proc = Process([
        {"id": 1, "result": {}},
        {"id": 2, "result": {"thread": {"id": "thread"}, "model": "m"}},
        {"method": "item/reasoning/summaryTextDelta", "params": {"itemId": "r", "delta": "Thinking."}},
    ])  # then EOF: Codex stopped
    rt = CodexRuntime(name="t", instructions="", registry={}, thinking_mode="full")
    items = []
    token = _typed_exchange.set(True)
    try:
        with pytest.raises(RuntimeError, match="stopped unexpectedly"):
            async for x in rt._exchange(proc, "hi", "/tmp", {}):
                items.append(x)
    finally:
        _typed_exchange.reset(token)
    assert isinstance(items[-1], run_events.ReasoningEnd) and "</think>" in items[-1].legacy
