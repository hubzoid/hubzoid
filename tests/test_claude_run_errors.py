"""A Claude run the SDK reports as failed (ResultMessage.is_error) surfaces the
same '[agent error: ...]' marker as the OpenAI backend, and records last_error
so run_once raises. A successful run records nothing."""
from __future__ import annotations

import anyio
import claude_agent_sdk
from claude_agent_sdk import ResultMessage

from hubzoid.factory_claude import ClaudeRuntime


class _FakeOptions:
    system_prompt = "sys"


def _result(*, is_error: bool, subtype: str, result: str | None):
    return ResultMessage(subtype=subtype, duration_ms=1, duration_api_ms=1,
                         is_error=is_error, num_turns=1, session_id="s", result=result)


def _run(monkeypatch, message):
    async def _fake_query(*, prompt, options):
        yield message

    monkeypatch.setattr(claude_agent_sdk, "query", _fake_query, raising=False)
    rt = ClaudeRuntime(name="t", options=_FakeOptions(), hub_dir=None)
    rt._options_for_turn = lambda: _FakeOptions()
    text = anyio.run(rt.run, "hi")
    return rt, text


def test_sdk_reported_failure_shows_marker_and_sets_last_error(monkeypatch):
    rt, text = _run(monkeypatch, _result(is_error=True, subtype="error_max_turns", result=None))
    assert "[agent error: claude run ended with error_max_turns]" in text
    assert rt.last_error is not None


def test_success_result_is_not_an_error(monkeypatch):
    rt, text = _run(monkeypatch, _result(is_error=False, subtype="success", result="done"))
    assert text == "done"
    assert rt.last_error is None


# --- one-shot calls (check-model, doctor, stations): the CLI's own words ------

import asyncio

import pytest

from hubzoid import factory_claude

SAID = "Invalid API key · Fix external API key"


def _rejected_key():
    """What claude-agent-sdk 0.2.205 yields for a key the API refuses: a failed
    assistant message, then a result with is_error set and subtype "success"."""
    from claude_agent_sdk import AssistantMessage, TextBlock

    return [AssistantMessage(content=[TextBlock(text=SAID)], model="<synthetic>", error="authentication_failed"),
            _result(is_error=True, subtype="success", result=SAID)]


def _fake_query(monkeypatch, messages):
    closed = []

    async def fake(*, prompt, options, hub_dir=None):
        try:
            for m in messages:
                yield m
        finally:
            closed.append(True)

    monkeypatch.setattr(factory_claude, "_query_with_failover", fake)
    return closed


@pytest.mark.parametrize("call", ["complete", "station"])
def test_a_rejected_key_raises_the_clis_words_not_the_subtype(monkeypatch, call):
    closed = _fake_query(monkeypatch, _rejected_key())
    coro = (factory_claude.claude_complete("hi") if call == "complete" else
            factory_claude.claude_station("hi", instructions="x", registry={}, schema=None))
    with pytest.raises(factory_claude.ClaudeRunError) as caught:
        asyncio.run(coro)
    assert str(caught.value) == SAID and caught.value.kind == "auth"
    assert closed == [True]                  # the CLI is closed before the error is raised


def test_a_failed_assistant_message_is_never_the_answer(monkeypatch):
    from claude_agent_sdk import AssistantMessage, TextBlock

    _fake_query(monkeypatch, [AssistantMessage(content=[TextBlock(text=SAID)], model="<synthetic>",
                                               error="authentication_failed"),
                              _result(is_error=True, subtype="success", result=None)])
    with pytest.raises(factory_claude.ClaudeRunError, match="Invalid API key"):
        asyncio.run(factory_claude.claude_complete("hi"))


@pytest.mark.parametrize("result, errors, assistant, status, text, kind", [
    (None, ["OAuth token has expired"], (None, ""), None, "OAuth token has expired", "auth"),
    (None, [], ("rate_limit", "Slow down"), None, "Slow down", "usage_limit"),
    ("API Error: 529 Overloaded", [], (None, ""), 529, "API Error: 529 Overloaded", "overloaded"),
    (None, [], (None, ""), None, "Claude Code ended the run with error_during_execution", "other"),
])
def test_a_failed_run_says_what_the_cli_said(result, errors, assistant, status, text, kind):
    message = _result(is_error=True, subtype="error_during_execution", result=result)
    message.errors, message.api_error_status = errors, status
    error = factory_claude._run_error(message, *assistant)
    assert (str(error), error.kind) == (text, kind)
    assert error.error_kind == (None if kind == "other" else kind)


def test_the_reason_a_person_reads_keeps_the_clis_words_and_no_secret():
    from hubzoid import runtime

    assert runtime.plain_reason(factory_claude.ClaudeRunError(SAID + ".")) == SAID
    leaked = runtime.plain_reason(factory_claude.ClaudeRunError("refused sk-ant-api03-" + "x" * 40))
    assert "x" * 40 not in leaked and leaked.startswith("refused")
    assert runtime.plain_reason(TimeoutError()) == "no answer in time"
    assert runtime.plain_reason(ValueError("boom")) == "ValueError: boom"


def _sdk_shaped_call(closed):
    """claude-agent-sdk's query(): `async for m in process_query(): yield m`,
    so closing query() leaves process_query to the garbage collector."""
    async def process_query():
        try:
            yield "a"
            yield "b"
        finally:
            await asyncio.sleep(0.01)        # stopping the CLI process takes awaits
            closed.append("process")

    async def query():
        async for m in process_query():
            yield m

    async def call():
        from contextlib import aclosing

        async with aclosing(query()) as messages:
            async for _ in messages:
                break
        return "done"

    return call()


def test_a_run_finishes_closing_what_the_sdk_left_before_the_loop_ends():
    """Python 3.12's asyncio.run cancels that close (CI runs 3.12)."""
    from hubzoid import runtime

    closed = []
    assert runtime.run_settled(_sdk_shaped_call(closed)) == "done"
    assert closed == ["process"]


def test_a_settled_run_still_raises_its_error():
    from hubzoid import runtime

    async def boom():
        raise factory_claude.ClaudeRunError(SAID, "auth")

    with pytest.raises(factory_claude.ClaudeRunError):
        runtime.run_settled(boom())
