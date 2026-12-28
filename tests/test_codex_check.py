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


CODE = (("custom", "exec"), ("function", "wait"))


def test_code_mode_names_what_the_sandbox_could_reach():
    out = [codex_check._LEAK + "process,import,tool:shell", MARK]
    reqs = [req(*CODE), req(*CODE, outputs=out)]
    assert verdict(reqs, code_mode=True) == ("refused", ["process", "import", "tool:shell"])


def test_code_mode_with_a_tool_beside_exec_is_refused():
    reqs = [req(*CODE, ("web_search", None)), req(*CODE, outputs=[codex_check._ISOLATED, MARK])]
    assert verdict(reqs, code_mode=True) == ("refused", ["web_search"])


def test_the_hubs_tool_offered_twice_is_refused():
    assert verdict([req(PLAIN, PLAIN), req(PLAIN, outputs=[MARK])]) == ("refused", [TOOL])


def test_a_declaration_with_tools_inside_never_passes():
    nested = {"tools": [{"type": "namespace", "name": TOOL, "tools": [{"type": "function", "name": "shell"}]}],
              "input": []}
    outcome, found = verdict([nested, req(PLAIN, outputs=[MARK])])
    assert outcome == "refused" and found == [f"{TOOL} (namespace with nested tools)"]


def test_a_tool_codex_ran_itself_during_the_check_is_refused():
    error = codex_check.CodexOwnTool("webSearch")
    assert verdict([req(PLAIN), req(PLAIN, outputs=[MARK])], error=error) == ("refused", ["webSearch"])


def test_an_item_hubzoid_does_not_know_leaves_the_check_unchecked_not_refused():
    error = codex_check.CodexOwnTool("hookPrompt", native=False)
    assert verdict([req(PLAIN), req(PLAIN, outputs=[MARK])], error=error)[0] == "unchecked"


@pytest.mark.parametrize("tools", [
    [PLAIN, ("function", "wait")],                       # wait without exec
    [("custom", "exec")],                                # exec without wait
    [PLAIN, ("custom", "exec"), ("function", "wait")],   # the hub's tool beside code mode's
])
def test_code_mode_accepts_only_the_exact_set(tools):
    out = [codex_check._ISOLATED, MARK]
    outcome, found = verdict([req(*tools), req(*tools, outputs=out)], code_mode=True)
    assert outcome == "refused" and found


def test_code_mode_that_never_reports_back_is_not_a_pass():
    reqs = [req(*CODE), req(*CODE, outputs=["something else"])]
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
    files = list(codex_check.cache_dir().glob("*.json"))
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


def test_a_refusal_is_kept_on_disk_until_codex_changes(fake_check):
    binary, runs, outcome = fake_check
    outcome["raise"] = codex_check.CodexRefused("no", binary=binary, version="0.190.0", fix="npm i")
    raised = []
    for _ in range(2):
        with pytest.raises(codex_check.CodexRefused) as caught:
            codex_check.require(binary, "0.190.0")
        raised.append(caught.value)
    assert runs == ["0.190.0"] and codex_check.status(binary, "0.190.0") == "refused"
    # Each caller gets its own exception, so a kept one's traceback never grows.
    assert raised[0] is not raised[1] and raised[1].fix == "npm i"
    codex_check.forget()                       # a new process: refused from disk, not checked again
    with pytest.raises(codex_check.CodexRefused, match="no"):
        codex_check.require(binary, "0.190.0")
    assert runs == ["0.190.0"]
    Path(binary).write_text("#!/bin/sh\n# another version\n")
    outcome["raise"] = None
    codex_check.require(binary, "0.190.0")
    assert runs == ["0.190.0", "0.190.0"]


def test_a_real_turn_refuses_a_codex_that_had_passed(fake_check):
    binary, runs, _ = fake_check
    codex_check.require(binary, "0.180.0")
    exc = codex_check.refuse(binary, "0.180.0", ["commandExecution"], fix="npm i")
    assert "started a tool of its own (commandExecution)" in str(exc) and exc.fix == "npm i"
    with pytest.raises(codex_check.CodexRefused, match="commandExecution"):
        codex_check.require(binary, "0.180.0")
    codex_check.forget()
    with pytest.raises(codex_check.CodexRefused, match="commandExecution"):
        codex_check.require(binary, "0.180.0")
    assert runs == ["0.180.0"]


_OTHER_PROCESS = """
import sys, time
from pathlib import Path
from hubzoid import codex_check
binary, log = sys.argv[1], Path(sys.argv[2])
def run(b, version, fix):
    log.write_text(log.read_text() + "other\\n")
    time.sleep(1.5)
codex_check._run_in_thread = run
codex_check.require(binary, "0.180.0")
"""


@pytest.mark.slow
def test_two_processes_run_one_check(fake_check, tmp_path):
    """Two real require() calls in two processes: the second waits on the
    lock, then takes the pass the first published before letting go."""
    import subprocess
    import sys
    import time

    binary, runs, _ = fake_check
    log = tmp_path / "runs.log"
    log.write_text("")
    env = {**os.environ, "HOME": str(tmp_path / "home")}
    Path(env["HOME"]).mkdir()
    other = subprocess.Popen([sys.executable, "-c", _OTHER_PROCESS, binary, str(log)], env=env)
    try:
        deadline = time.monotonic() + 20
        while "other" not in log.read_text():
            assert time.monotonic() < deadline and other.poll() is None
            time.sleep(0.05)
        codex_check.cache_dir = lambda: Path(env["HOME"]) / ".hubzoid" / "codex-checks"
        codex_check.require(binary, "0.180.0")
    finally:
        assert other.wait(timeout=20) == 0
    assert log.read_text() == "other\n" and runs == []


def test_a_running_process_sees_a_refusal_another_wrote(fake_check):
    binary, runs, _ = fake_check
    codex_check.require(binary, "0.180.0")
    key = codex_check._key(binary, "0.180.0")
    codex_check._write(key, binary, "0.180.0", outcome="refused", message="Codex 0.180.0 started webSearch")
    with pytest.raises(codex_check.CodexRefused, match="webSearch"):
        codex_check.require(binary, "0.180.0")
    assert codex_check.status(binary, "0.180.0") == "refused" and runs == ["0.180.0"]


def test_a_pass_is_never_paired_with_the_stamp_of_a_refusal_written_meanwhile(fake_check, monkeypatch):
    """Another process replaces the pass with a refusal right after this one
    read it: the stamp kept is the pass file's, so the next call sees the
    refusal instead of trusting the pass for good."""
    binary, runs, _ = fake_check
    key = codex_check._key(binary, "0.180.0")
    codex_check._write(key, binary, "0.180.0")
    real_loads = codex_check.json.loads

    def loads(text, *a, **k):
        data = real_loads(text, *a, **k)
        if data.get("outcome") == "passed" and not runs:
            runs.append("replaced")
            codex_check._write(key, binary, "0.180.0", outcome="refused", message="Codex 0.180.0 ran webSearch")
        return data

    monkeypatch.setattr(codex_check.json, "loads", loads)
    assert codex_check.status(binary, "0.180.0") == "passed"      # it read the pass
    with pytest.raises(codex_check.CodexRefused, match="webSearch"):
        codex_check.require(binary, "0.180.0")


def test_a_refusal_still_being_written_outweighs_the_pass_on_disk(fake_check):
    import threading

    binary, runs, _ = fake_check
    codex_check.require(binary, "0.180.0")
    key = codex_check._key(binary, "0.180.0")
    with codex_check._cache_lock(key):                 # the refusal's file write has to wait
        codex_check.refuse(binary, "0.180.0", ["webSearch"], wait=False)
        assert codex_check._read(key)["outcome"] == "passed"
        assert codex_check.status(binary, "0.180.0") == "refused"
        with pytest.raises(codex_check.CodexRefused, match="webSearch"):
            codex_check.require(binary, "0.180.0")
    writer = next(t for t in threading.enumerate() if t.name == "hubzoid-codex-refuse")
    assert not writer.daemon                           # a process ending now still writes it
    writer.join(timeout=10)
    assert codex_check._read(key)["outcome"] == "refused" and runs == ["0.180.0"]


def test_a_check_that_passes_after_a_real_turn_refused_records_no_pass(fake_check, monkeypatch):
    import threading

    binary, runs, _ = fake_check

    def run(b, version, fix):                          # a real turn refuses it while the check runs
        runs.append(version)
        codex_check.refuse(b, version, ["commandExecution"], wait=False)
        codex_check._remember(codex_check._key(b, version),
                              codex_check.CodexUnchecked("late", binary=b, version=version))

    monkeypatch.setattr(codex_check, "_run_in_thread", run)
    with pytest.raises(codex_check.CodexRefused, match="commandExecution"):
        codex_check.require(binary, "0.180.0")
    for t in threading.enumerate():
        if t.name == "hubzoid-codex-refuse":
            t.join(timeout=10)
    assert codex_check._read(codex_check._key(binary, "0.180.0"))["outcome"] == "refused"


def test_a_check_another_process_could_not_run_is_not_run_again_at_once(fake_check, monkeypatch):
    binary, runs, _ = fake_check
    clock = [1000.0]
    monkeypatch.setattr(codex_check, "_clock", lambda: clock[0])
    key = codex_check._key(binary, "0.180.0")
    codex_check._write(key, binary, "0.180.0", outcome="unchecked", message="busy")
    with pytest.raises(codex_check.CodexUnchecked, match="busy"):
        codex_check.require(binary, "0.180.0")
    clock[0] += codex_check.RETRY_SECONDS + 1
    codex_check.require(binary, "0.180.0")
    assert runs == ["0.180.0"]


@pytest.mark.slow
def test_a_lock_held_too_long_is_unchecked_not_a_hang(fake_check, monkeypatch):
    import subprocess
    import sys

    binary, runs, _ = fake_check
    key = codex_check._key(binary, "0.180.0")
    lock = codex_check._cache_file(key).with_suffix(".lock")
    lock.parent.mkdir(parents=True)
    holder = subprocess.Popen([sys.executable, "-c", (
        "import sys, time\nfrom hubzoid import _file_lock\n"
        "fh = open(sys.argv[1], 'a+b'); _file_lock.lock(fh); print('locked', flush=True); time.sleep(5)\n"),
        str(lock)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "locked"
        monkeypatch.setattr(codex_check, "MAX_SECONDS", 0.5)
        with pytest.raises(codex_check.CodexUnchecked, match="another process kept checking"):
            codex_check.require(binary, "0.180.0")
    finally:
        holder.kill()
        holder.wait()
    assert runs == []


def test_a_check_that_could_not_run_is_tried_again_later(fake_check, monkeypatch):
    binary, runs, outcome = fake_check
    clock = [1000.0]
    monkeypatch.setattr(codex_check, "_clock", lambda: clock[0])
    outcome["raise"] = codex_check.CodexUnchecked("busy", binary=binary, version="0.180.0")
    with pytest.raises(codex_check.CodexUnchecked):
        codex_check.require(binary, "0.180.0")
    with pytest.raises(codex_check.CodexUnchecked):
        codex_check.require(binary, "0.180.0")          # not again within the wait
    codex_check.forget()
    with pytest.raises(codex_check.CodexUnchecked):
        codex_check.require(binary, "0.180.0")          # nor from another process (kept on disk)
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


def test_a_check_that_never_finishes_is_unchecked(monkeypatch):
    import asyncio

    async def stuck(binary, version, fix):
        await asyncio.sleep(5)

    monkeypatch.setattr(codex_check, "_check", stuck)
    monkeypatch.setattr(codex_check, "MAX_SECONDS", 0.2)
    with pytest.raises(codex_check.CodexUnchecked, match="did not finish in time"):
        codex_check._run_in_thread("/bin/codex", "0.180.0", "")


def _npm_codex(root: Path) -> tuple[Path, Path]:
    """npm's layout: .bin/codex -> the package's launcher script, and the
    native executables in a platform package beside it."""
    package = root / "node_modules" / "@openai" / "codex"
    (package / "bin").mkdir(parents=True)
    (package / "package.json").write_text("{}")
    (package / "bin" / "codex.js").write_text("#!/usr/bin/env node\n")
    native = root / "node_modules" / "@openai" / "codex-linux-x64" / "vendor" / "x86_64-unknown-linux-musl"
    for name in ("bin/codex", "bin/codex-code-mode-host", "path/rg"):
        (native / name).parent.mkdir(parents=True, exist_ok=True)
        (native / name).write_bytes(b"\x7fELF")
        (native / name).chmod(0o755)
    (root / "node_modules" / ".bin").mkdir()
    link = root / "node_modules" / ".bin" / "codex"
    link.symlink_to("../@openai/codex/bin/codex.js")
    return link, native / "bin" / "codex"


def test_the_native_codex_behind_npms_launcher_is_part_of_the_key(tmp_path):
    link, native = _npm_codex(tmp_path)
    names = [p.name for p in codex_check.components(str(link))]
    assert names == ["codex.js", "codex", "codex-code-mode-host"]           # not rg
    before = codex_check._key(str(link), "0.180.0")
    stat = native.stat()
    native.write_bytes(b"\x7fELG")                    # same size, then the old times back
    os.utime(native, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert codex_check._key(str(link), "0.180.0") != before


def test_a_platform_package_nested_in_npms_package_is_part_of_the_key(tmp_path):
    link, native = _npm_codex(tmp_path)
    nested = tmp_path / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai"
    (tmp_path / "node_modules" / "@openai" / "codex-linux-x64").rename(tmp_path / "moved")
    nested.mkdir(parents=True)
    (tmp_path / "moved").rename(nested / "codex-linux-x64")
    assert [p.name for p in codex_check.components(str(link))] == ["codex.js", "codex", "codex-code-mode-host"]


def test_npms_launcher_without_its_code_mode_host_is_incomplete(tmp_path):
    link, native = _npm_codex(tmp_path)
    factory_codex._check_code_mode_host(str(link))
    (native.parent / "codex-code-mode-host").unlink()
    with pytest.raises(codex_check.CodexIncomplete, match="codex-code-mode-host is missing"):
        factory_codex._check_code_mode_host(str(link))


@pytest.mark.parametrize("where", ["another platform", "not runnable"])
def test_npms_host_must_sit_beside_the_native_codex_and_run(tmp_path, where):
    link, native = _npm_codex(tmp_path)
    host = native.parent / "codex-code-mode-host"
    if where == "another platform":
        other = tmp_path / "node_modules" / "@openai" / "codex-linux-x64" / "vendor" / "aarch64-unknown-linux-musl" / "bin"
        other.mkdir(parents=True)
        host.rename(other / host.name)
    else:
        host.chmod(0o644)
    with pytest.raises(codex_check.CodexIncomplete, match="codex-code-mode-host is missing"):
        factory_codex._check_code_mode_host(str(link))


def test_a_native_codex_keys_on_its_code_mode_host(tmp_path):
    native = tmp_path / "codex"
    native.write_bytes(b"\x7fELF")
    host = tmp_path / "codex-code-mode-host"
    host.write_bytes(b"\x7fELF")
    assert codex_check.components(str(native)) == [native.resolve(), host.resolve()]
    before = codex_check._key(str(native), "0.180.0")
    host.write_bytes(b"\x7fELF2")
    assert codex_check._key(str(native), "0.180.0") != before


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


@pytest.mark.slow
def test_real_codex_passes_hubzoids_check():
    binary, version = _real_codex()
    codex_check._run_in_thread(binary, version, "")       # raises when refused or unchecked


@pytest.mark.slow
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
