"""Hubzoid's own check of a Codex CLI (hubzoid.codex_check): what passes, what
is refused, what is kept, and the real check against a real Codex binary."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil

import pytest

from hubzoid import codex_check, factory_codex
from hubzoid.codex_check import TOOL, MARK

pytestmark = pytest.mark.real_codex_check


def req(*tools, outputs=()):
    """A model request offering `tools` ((type, name) pairs), with tool outputs in its input."""
    return {"tools": [{"type": kind, "name": name} if name else {"type": kind} for kind, name in tools],
            "input": [{"type": "user", "content": "hi"}]
            + [{"type": "custom_tool_call_output", "output": [{"type": "input_text", "text": t}]} for t in outputs]}


PLAIN = ("function", TOOL)


def verdict(requests, *, code_mode=False, calls=1, answer="Done", error=None):
    return codex_check.verdict(requests, code_mode=code_mode, calls=calls, answer=answer, error=error)


# --- verdicts -------------------------------------------------------------------

def test_only_the_hubs_tool_passes():
    assert verdict([req(PLAIN), req(PLAIN, outputs=[MARK])]) == ("pass", [])


@pytest.mark.parametrize("extra, named", [
    (("web_search", None), "web_search"), (("function", "shell"), "shell"),
    (("local_shell", None), "local_shell"), (("custom", "apply_patch"), "apply_patch"),
])
def test_any_tool_of_codex_own_is_refused_by_name(extra, named):
    outcome, found = verdict([req(PLAIN, extra), req(PLAIN, outputs=[MARK])])
    assert outcome == "refused" and found == [named]


def test_a_tool_offered_only_after_the_first_call_is_refused():
    assert verdict([req(PLAIN), req(PLAIN, ("function", "browser"), outputs=[MARK])]) == ("refused", ["browser"])


def test_a_request_without_tools_is_not_a_leak():
    assert verdict([req(PLAIN), {"input": [], "instructions": "summarise"}, req(PLAIN, outputs=[MARK])])[0] == "pass"


def test_code_mode_passes_with_exec_and_wait_and_a_clean_sandbox():
    out = [codex_check._ISOLATED, MARK]
    reqs = [req(("custom", "exec"), ("function", "wait")), req(("custom", "exec"), ("function", "wait"), outputs=out)]
    assert verdict(reqs, code_mode=True) == ("pass", [])


def test_a_codex_without_code_mode_passes_the_code_mode_turn_plainly():
    assert verdict([req(PLAIN), req(PLAIN, outputs=[MARK])], code_mode=True) == ("pass", [])


def test_code_mode_names_what_the_sandbox_could_reach():
    out = [codex_check._LEAK + "process,import,tool:shell", MARK]
    reqs = [req(("custom", "exec")), req(("custom", "exec"), outputs=out)]
    assert verdict(reqs, code_mode=True) == ("refused", ["process", "import", "tool:shell"])


def test_code_mode_with_a_tool_beside_exec_is_refused():
    reqs = [req(("custom", "exec"), ("web_search", None)), req(("custom", "exec"), outputs=[codex_check._ISOLATED, MARK])]
    assert verdict(reqs, code_mode=True) == ("refused", ["web_search"])


def test_code_mode_that_never_reports_back_is_not_a_pass():
    reqs = [req(("custom", "exec")), req(("custom", "exec"), outputs=["something else"])]
    assert verdict(reqs, code_mode=True)[0] == "unchecked"


@pytest.mark.parametrize("kwargs, why", [
    ({"error": RuntimeError("Codex stopped unexpectedly")}, "Codex stopped unexpectedly"),
    ({"calls": 0}, "ran 0 times"),
    ({"calls": 2}, "ran 2 times"),
    ({"answer": ""}, "answer"),
])
def test_a_turn_that_did_not_complete_is_unchecked_not_passed(kwargs, why):
    outcome, reason = verdict([req(PLAIN), req(PLAIN, outputs=[MARK])], **kwargs)
    assert outcome == "unchecked" and why in reason


def test_no_request_at_all_is_unchecked():
    assert verdict([], calls=0, answer="", error=RuntimeError("no port"))[0] == "unchecked"


def test_the_stand_in_model_answers_by_what_it_is_offered():
    assert codex_check._reply(req(PLAIN))["type"] == "function_call"
    call = codex_check._reply(req(("custom", "exec"), ("function", "wait")))
    assert (call["type"], call["name"]) == ("custom_tool_call", "exec") and "ALL_TOOLS" in call["input"]
    assert codex_check._reply(req(PLAIN, outputs=[MARK]))["type"] == "message"


# --- versions -------------------------------------------------------------------

@pytest.mark.parametrize("text, parsed", [
    ("0.147.0", (0, 147, 0)), ("0.181.0-alpha.33", (0, 181, 0)), ("1.2", (1, 2)), ("2.0.0+build", (2, 0, 0)),
    ("", None), ("codex", None), ("0.x.1", None),
])
def test_version_numbers(text, parsed):
    assert factory_codex.version_tuple(text) == parsed


def test_one_disable_list_for_every_version():
    assert factory_codex.disabled_features("0.147.0") == factory_codex.disabled_features("0.190.0")
    for name in ("sleep_tool", "daemon_auto_start", "statsig_gates", "shell_tool", "code_mode_only"):
        assert name in factory_codex.disabled_features()
    assert "code_mode_host" not in factory_codex.disabled_features()


# --- what is kept ---------------------------------------------------------------

@pytest.fixture
def fake_check(tmp_path, monkeypatch):
    """A Codex binary file and a check that passes or fails as told, counted."""
    monkeypatch.setattr(codex_check, "cache_dir", lambda: tmp_path / "checks")
    codex_check.forget()
    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\n")
    runs = []
    outcome = {"raise": None}

    def run(b, version, fix):
        runs.append(version)
        if outcome["raise"]:
            raise outcome["raise"]

    monkeypatch.setattr(codex_check, "_run_in_thread", run)
    yield str(binary), runs, outcome
    codex_check.forget()


def test_a_pass_is_checked_once_and_kept_on_disk(fake_check):
    binary, runs, _ = fake_check
    codex_check.require(binary, "0.180.0")
    codex_check.require(binary, "0.180.0")
    assert runs == ["0.180.0"]
    codex_check.forget()                       # a new process reads the pass from disk
    codex_check.require(binary, "0.180.0")
    assert runs == ["0.180.0"] and codex_check.status(binary, "0.180.0") == "passed"
    files = list(codex_check.cache_dir().iterdir())
    assert len(files) == 1 and json.loads(files[0].read_text())["version"] == "0.180.0"


def test_a_new_version_or_a_changed_binary_is_checked_again(fake_check):
    binary, runs, _ = fake_check
    codex_check.require(binary, "0.180.0")
    codex_check.require(binary, "0.181.0")
    Path(binary).write_text("#!/bin/sh\n# reinstalled\n")
    codex_check.require(binary, "0.181.0")
    assert runs == ["0.180.0", "0.181.0", "0.181.0"]


def test_a_hubzoid_upgrade_checks_again(fake_check, monkeypatch):
    import hubzoid

    binary, runs, _ = fake_check
    codex_check.require(binary, "0.180.0")
    codex_check.forget()
    monkeypatch.setattr(hubzoid, "__version__", "9.9.9")
    codex_check.require(binary, "0.180.0")
    assert runs == ["0.180.0", "0.180.0"]


def test_a_refusal_is_kept_for_the_process_and_never_written(fake_check):
    binary, runs, outcome = fake_check
    outcome["raise"] = codex_check.CodexRefused("no", binary=binary, version="0.190.0")
    for _ in range(2):
        with pytest.raises(codex_check.CodexRefused):
            codex_check.require(binary, "0.190.0")
    assert runs == ["0.190.0"] and not codex_check.cache_dir().exists()
    assert codex_check.status(binary, "0.190.0") == "refused"


def test_a_check_that_could_not_run_is_tried_again_later(fake_check, monkeypatch):
    binary, runs, outcome = fake_check
    clock = [1000.0]
    monkeypatch.setattr(codex_check.time, "monotonic", lambda: clock[0])
    outcome["raise"] = codex_check.CodexUnchecked("busy", binary=binary, version="0.180.0")
    with pytest.raises(codex_check.CodexUnchecked):
        codex_check.require(binary, "0.180.0")
    with pytest.raises(codex_check.CodexUnchecked):
        codex_check.require(binary, "0.180.0")          # not again within the wait
    assert runs == ["0.180.0"]
    clock[0] += codex_check.RETRY_SECONDS + 1
    outcome["raise"] = None
    codex_check.require(binary, "0.180.0")
    assert runs == ["0.180.0", "0.180.0"]


def test_an_unwritable_home_keeps_the_pass_in_memory(fake_check, monkeypatch, tmp_path):
    binary, runs, _ = fake_check
    blocker = tmp_path / "file"
    blocker.write_text("")
    monkeypatch.setattr(codex_check, "cache_dir", lambda: blocker / "checks")   # a file in the way
    codex_check.require(binary, "0.180.0")
    codex_check.require(binary, "0.180.0")
    assert runs == ["0.180.0"]


def test_an_error_inside_the_check_is_unchecked_with_its_reason(monkeypatch):
    async def boom(binary, version, fix):
        raise OSError("no free port")

    monkeypatch.setattr(codex_check, "_check", boom)
    with pytest.raises(codex_check.CodexUnchecked, match="no free port"):
        codex_check._run_in_thread("/bin/codex", "0.180.0", "")


def test_the_check_runs_from_inside_a_running_event_loop(monkeypatch):
    import asyncio

    seen = []

    async def ok(binary, version, fix):
        seen.append(asyncio.get_running_loop())

    monkeypatch.setattr(codex_check, "_check", ok)

    async def caller():
        codex_check._run_in_thread("/bin/codex", "0.180.0", "")
        return asyncio.get_running_loop()

    outer = asyncio.run(caller())
    assert seen and seen[0] is not outer


def test_codex_refuses_below_the_oldest_supported_version(tmp_path, monkeypatch):
    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\necho 'codex-cli 0.140.0'\n")
    binary.chmod(0o755)
    monkeypatch.setenv("HUBZOID_CODEX_BIN", str(binary))
    with pytest.raises(codex_check.CodexTooOld, match="0.147.0 or newer"):
        factory_codex._codex()


def test_a_refused_codex_says_which_version_to_install(tmp_path, monkeypatch):
    binary = tmp_path / "codex"
    binary.write_text("#!/bin/sh\necho 'codex-cli 0.190.0'\n")
    binary.chmod(0o755)
    monkeypatch.setenv("HUBZOID_CODEX_BIN", str(binary))

    def refuse(b, version, **kw):
        raise codex_check.CodexRefused(codex_check._refused_text(version, ["web_search"]), binary=b,
                                       version=version, fix=kw.get("fix", ""))

    monkeypatch.setattr(codex_check, "require", refuse)
    with pytest.raises(codex_check.CodexRefused) as caught:
        factory_codex._codex()
    text = str(caught.value)
    assert "Codex 0.190.0 offers the model tools of its own (web_search)" in text
    assert f"npm install -g @openai/codex@{factory_codex.TESTED_CODEX_VERSIONS[-1]}" in text
    assert "HUBZOID_CODEX_BIN" in text


# --- the real check, against a real Codex (CI installs one) ---------------------

def _real_codex():
    configured = os.environ.get("HUBZOID_CODEX_BIN") or shutil.which("codex")
    if not configured:
        pytest.skip("no Codex CLI installed")
    binary, version = factory_codex._codex_found()
    return binary, version


def test_real_codex_passes_hubzoids_check():
    binary, version = _real_codex()
    codex_check._run_in_thread(binary, version, "")       # raises when refused or unchecked


def test_real_codex_offering_web_search_is_refused(monkeypatch):
    """The same real Codex, told to offer the model its web search: the check
    sees the tool in the model request and names it."""
    binary, version = _real_codex()
    original = factory_codex.CodexRuntime._stream

    def with_web_search(self, prompt, registry):
        b, v, auth, extra = self._launch
        self._launch = (b, v, auth, [*extra, "-c", 'web_search="live"'])
        return original(self, prompt, registry)

    monkeypatch.setattr(factory_codex.CodexRuntime, "_stream", with_web_search)
    with pytest.raises(codex_check.CodexRefused, match="web_search"):
        codex_check._run_in_thread(binary, version, "")
