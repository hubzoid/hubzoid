"""REASONING_EFFORT: one hub-level knob mapped onto each backend.

The levels are low, medium, high, xhigh and max. OpenAI/Azure (through
LiteLLM) get ModelSettings(reasoning=Reasoning(effort=...)). Claude gets the
level as ClaudeAgentOptions(effort=...) plus a thinking budget for older
models. Unset means nothing is passed and the model's own default applies. A
value that isn't a level is reported, not quietly dropped.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from hubzoid import reasoning as reasoninglib

FIXTURES = Path(__file__).parent / "fixtures"
MINIMAL = FIXTURES / "minimal_hub"


# ---------------------------------------------------------------------------
# Pure mapping helpers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("low", "low"),
        ("medium", "medium"),
        ("high", "high"),
        ("xhigh", "xhigh"),
        ("max", "max"),
        ("HIGH", "high"),
        (" XHigh ", "xhigh"),
        ("  Medium ", "medium"),
        (None, None),
        ("", None),
        ("  ", None),
        ("ultra", None),
        ("none", None),
        ("minimal", None),
    ],
)
def test_normalize(raw, expected):
    assert reasoninglib.normalize(raw) == expected


@pytest.mark.parametrize("raw", ["ultra", "none", "x-high", "maximum"])
def test_parse_names_the_levels_for_an_unknown_value(raw):
    with pytest.raises(reasoninglib.InvalidEffort) as err:
        reasoninglib.parse(raw)
    assert isinstance(err.value, ValueError)
    assert str(err.value) == (f"REASONING_EFFORT={raw!r} is not a reasoning effort. "
                              "Use low, medium, high, xhigh or max.")


@pytest.mark.parametrize("raw,expected", [(None, None), ("", None), (" ", None), ("Max", "max")])
def test_parse_unset_or_valid(raw, expected):
    assert reasoninglib.parse(raw) == expected


@pytest.mark.parametrize(
    "effort,expected",
    # Budgets for models that think only with one: unchanged for low/medium/high,
    # and xhigh/max stop at high's, as Claude does for a level a model lacks.
    [("low", 4000), ("medium", 12000), ("high", 24000), ("xhigh", 24000), ("max", 24000),
     (None, None), ("bogus", None)],
)
def test_claude_thinking_budget(effort, expected):
    assert reasoninglib.claude_thinking_budget(effort) == expected


# ---------------------------------------------------------------------------
# settings.load
# ---------------------------------------------------------------------------
def test_settings_reads_reasoning_effort(monkeypatch, tmp_path):
    from hubzoid import settings as settingslib

    monkeypatch.setenv("REASONING_EFFORT", "High")  # normalised to "high"
    assert settingslib.load(tmp_path).reasoning_effort == "high"


def test_settings_reasoning_effort_unset_is_none(monkeypatch, tmp_path):
    from hubzoid import settings as settingslib

    monkeypatch.delenv("REASONING_EFFORT", raising=False)
    assert settingslib.load(tmp_path).reasoning_effort is None


@pytest.mark.parametrize("raw", ["xhigh", "max"])
def test_settings_reads_the_new_levels(monkeypatch, tmp_path, raw):
    from hubzoid import settings as settingslib

    monkeypatch.setenv("REASONING_EFFORT", raw)
    assert settingslib.load(tmp_path).reasoning_effort == raw


def test_settings_logs_an_unknown_effort_once(monkeypatch, tmp_path, caplog):
    import logging

    from hubzoid import settings as settingslib

    monkeypatch.setattr(settingslib, "_warned_efforts", set())
    monkeypatch.setenv("REASONING_EFFORT", "ultra")
    with caplog.at_level(logging.ERROR, logger="hubzoid.settings"):
        assert settingslib.load(tmp_path).reasoning_effort is None   # the hub still starts
        assert settingslib.load(tmp_path).reasoning_effort is None
    errors = [r.getMessage() for r in caplog.records if r.name == "hubzoid.settings"]
    assert errors == ["REASONING_EFFORT='ultra' is not a reasoning effort. Use low, medium, high, "
                      "xhigh or max. It is not applied, so the model's own default runs."]


@pytest.mark.parametrize("raw,status", [("xhigh", "ok"), ("ultra", "fail")])
def test_doctor_checks_reasoning_effort(monkeypatch, raw, status):
    from hubzoid import doctor

    monkeypatch.setenv("REASONING_EFFORT", raw)
    check = doctor._reasoning_effort()
    assert (check.id, check.status) == ("model.reasoning_effort", status)
    if status == "fail":
        assert "ultra" in check.summary and "xhigh, max" in check.fix


def test_doctor_skips_reasoning_effort_when_unset(monkeypatch):
    from hubzoid import doctor

    monkeypatch.delenv("REASONING_EFFORT", raising=False)
    assert doctor._reasoning_effort() is None


# ---------------------------------------------------------------------------
# OpenAI/Azure factory wiring
# ---------------------------------------------------------------------------
@pytest.fixture
def _openai_env(monkeypatch):
    monkeypatch.setenv("MODEL", "openrouter/anthropic/claude-haiku-4.5")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-used-during-build")
    yield


def test_build_agent_sets_reasoning_effort(_openai_env, monkeypatch):
    from hubzoid.factory import build_agent

    monkeypatch.setenv("REASONING_EFFORT", "high")
    agent = build_agent(MINIMAL)
    assert agent.model_settings.reasoning is not None
    assert agent.model_settings.reasoning.effort == "high"


def test_build_agent_passes_max_through(_openai_env, monkeypatch):
    from hubzoid.factory import build_agent

    # The pinned openai types stop at xhigh; max still reaches LiteLLM.
    monkeypatch.setenv("REASONING_EFFORT", "max")
    agent = build_agent(MINIMAL)
    assert agent.model_settings.reasoning.effort == "max"


def test_build_agent_without_effort_leaves_reasoning_unset(_openai_env, monkeypatch):
    from hubzoid.factory import build_agent

    monkeypatch.delenv("REASONING_EFFORT", raising=False)
    agent = build_agent(MINIMAL)
    # Default ModelSettings -> reasoning None -> provider default applies.
    assert agent.model_settings.reasoning is None


# ---------------------------------------------------------------------------
# Claude factory wiring
# ---------------------------------------------------------------------------
@pytest.fixture
def _claude_env(monkeypatch):
    monkeypatch.setenv("MODEL", "claude-local")
    monkeypatch.setenv("BRIDGE_API_KEYS", "dev")
    yield


def test_build_claude_runtime_sets_thinking_budget(_claude_env, monkeypatch):
    from hubzoid.factory_claude import build_claude_runtime

    # Default SHOW_THINKING mode (indicator) routes the budget through the
    # `thinking` config with display=summarized, not the deprecated knob.
    monkeypatch.setenv("REASONING_EFFORT", "medium")
    monkeypatch.delenv("SHOW_THINKING", raising=False)
    rt = build_claude_runtime(MINIMAL)
    assert rt._options.thinking == {
        "type": "enabled", "budget_tokens": 12000, "display": "summarized",
    }
    assert rt._options.max_thinking_tokens is None
    assert rt._options.effort == "medium"


@pytest.mark.parametrize("level", ["xhigh", "max"])
def test_build_claude_runtime_passes_the_new_levels_as_effort(_claude_env, monkeypatch, level):
    from hubzoid.factory_claude import build_claude_runtime

    monkeypatch.setenv("REASONING_EFFORT", level)
    monkeypatch.delenv("SHOW_THINKING", raising=False)
    rt = build_claude_runtime(MINIMAL)
    assert rt._options.effort == level
    # Older, budget-only models stop at high's budget.
    assert rt._options.thinking == {"type": "enabled", "budget_tokens": 24000, "display": "summarized"}


def test_claude_effort_reaches_the_cli(_claude_env, monkeypatch):
    import dataclasses

    from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

    from hubzoid.factory_claude import build_claude_runtime

    monkeypatch.setenv("REASONING_EFFORT", "xhigh")
    rt = build_claude_runtime(MINIMAL)
    options = dataclasses.replace(rt._options, cli_path="/usr/local/bin/claude")
    cmd = SubprocessCLITransport(prompt="hi", options=options)._build_command()
    # Newer SDKs join flag and value; older ones pass them as two arguments.
    assert "--effort=xhigh" in cmd or cmd[cmd.index("--effort") + 1] == "xhigh"


def test_build_claude_runtime_off_mode_uses_legacy_budget_knob(_claude_env, monkeypatch):
    from hubzoid.factory_claude import build_claude_runtime

    # SHOW_THINKING=off preserves the legacy behaviour: budget only, no display.
    monkeypatch.setenv("REASONING_EFFORT", "medium")
    monkeypatch.setenv("SHOW_THINKING", "off")
    rt = build_claude_runtime(MINIMAL)
    assert rt._options.max_thinking_tokens == 12000
    assert rt._options.thinking is None
    assert rt._options.effort == "medium"


def test_build_claude_runtime_without_effort_thinks_adaptively(_claude_env, monkeypatch):
    from hubzoid.factory_claude import build_claude_runtime

    # No effort + default mode: surface the adaptive thinking the model already
    # does, with no forced budget.
    monkeypatch.delenv("REASONING_EFFORT", raising=False)
    monkeypatch.delenv("SHOW_THINKING", raising=False)
    rt = build_claude_runtime(MINIMAL)
    assert rt._options.thinking == {"type": "adaptive", "display": "summarized"}
    assert rt._options.max_thinking_tokens is None
    assert rt._options.effort is None


# ---------------------------------------------------------------------------
# An inherited CLAUDE_CODE_EFFORT_LEVEL ranks above --effort in the CLI
# ---------------------------------------------------------------------------
def test_hub_effort_wins_over_an_inherited_effort_env(_claude_env, monkeypatch):
    from hubzoid.factory_claude import build_claude_runtime, tool_free_options

    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")
    monkeypatch.setenv("REASONING_EFFORT", "low")
    assert build_claude_runtime(MINIMAL)._options.env["CLAUDE_CODE_EFFORT_LEVEL"] == "low"
    opts = tool_free_options("sys", effort="medium")
    assert (opts.effort, opts.env["CLAUDE_CODE_EFFORT_LEVEL"]) == ("medium", "medium")


def test_no_hub_effort_leaves_the_inherited_env_alone(_claude_env, monkeypatch):
    from hubzoid.factory_claude import build_claude_runtime, tool_free_options

    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")
    monkeypatch.delenv("REASONING_EFFORT", raising=False)
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in (build_claude_runtime(MINIMAL)._options.env or {})
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in (tool_free_options("sys").env or {})


# ---------------------------------------------------------------------------
# LiteLLM gets the level as reasoning_effort; it may refuse one a model lacks
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("level", ["xhigh", "max"])
def test_call_llm_passes_the_new_levels_to_litellm(tmp_path, monkeypatch, level):
    import litellm

    from hubzoid import runtime

    (tmp_path / "AGENTS.md").write_text("---\nname: hub\nmodel: openai/gpt-x\n---\nbody")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    got = {}

    class Resp:
        choices = [type("C", (), {"message": type("M", (), {"content": "ok"})()})()]
        usage = None

    async def fake_acompletion(**kw):
        got.update(kw)
        return Resp()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    runtime.complete_once(tmp_path, {"prompt": "hi", "model": "openai/gpt-x", "effort": level})
    assert got["reasoning_effort"] == level


def test_doctor_text_report_shows_a_value_that_looks_like_markup(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from hubzoid import cli, doctor

    (tmp_path / "AGENTS.md").write_text("---\nname: hub\n---\nbody")
    monkeypatch.setenv("REASONING_EFFORT", "[/red]")
    monkeypatch.setattr(doctor, "run", lambda hub, fetch_secrets=True, **kw: [doctor._reasoning_effort()])
    r = CliRunner().invoke(cli.app, ["doctor", str(tmp_path)])
    assert r.exit_code == 1, r.output
    assert "REASONING_EFFORT='[/red]' is not a reasoning effort" in r.output
