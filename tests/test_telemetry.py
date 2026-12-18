"""Usage telemetry (docs/telemetry.md): the switch, what an event may hold,
the sender, the saved state and the CLI. Events go to a collector on
localhost, never to the real destination."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hubzoid import telemetry
from hubzoid.telemetry import fold, schema, sender, state, switch

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs" / "telemetry.md"

# Anything that must never leave: a prompt, a path, an email, a key.
SECRETS = ("Summarise the Q3 refund policy", "/" + "Users/someone/acme-hub", "ceo@acme.example",
           "sk-ant-api03-SECRET", "acme-private-model")


# ---- a local collector -----------------------------------------------------------

class Collector:
    def __init__(self, status: int = 200, delay: float = 0.0):
        self.batches: list[dict] = []
        self.status, self.delay = status, delay
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if outer.delay:
                    time.sleep(outer.delay)
                try:
                    outer.batches.append({"path": self.path, "body": json.loads(body),
                                          "agent": self.headers.get("User-Agent")})
                except ValueError:
                    pass
                self.send_response(outer.status)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def events(self) -> list[dict]:
        return [e for b in self.batches for e in b["body"]["batch"]]

    def wait(self, count: int, timeout: float = 5.0) -> list[dict]:
        end = time.monotonic() + timeout
        while time.monotonic() < end and len(self.events()) < count:
            time.sleep(0.02)
        return self.events()

    def close(self):
        self.server.shutdown()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An empty config folder, no off switch set, and a fresh process state."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for key in ("HUBZOID_TELEMETRY", "DO_NOT_TRACK", "CI", "GITHUB_ACTIONS", "HUBZOID_TELEMETRY_URL",
                "HUBZOID_TELEMETRY_KEY", "HUBZOID_TELEMETRY_TAG", "HUBZOID_DATA_DIR", "HUBZOID_AUTH"):
        monkeypatch.delenv(key, raising=False)
    sender.reset()
    telemetry._claimed.clear()
    telemetry._answered.clear()
    telemetry._pending.clear()
    telemetry._cache.clear()
    fold.reset()
    yield tmp_path
    sender.reset()


@pytest.fixture
def collector(home, monkeypatch):
    c = Collector()
    monkeypatch.setenv("HUBZOID_TELEMETRY_URL", c.url)
    monkeypatch.setenv("HUBZOID_TELEMETRY_KEY", "phc_test")
    yield c
    c.close()


# ---- the switch ------------------------------------------------------------------

@pytest.mark.parametrize("values, mode", [
    ({}, "on"),
    ({"DO_NOT_TRACK": "1"}, "off"),
    ({"DO_NOT_TRACK": "true", "HUBZOID_TELEMETRY": "1"}, "off"),
    ({"HUBZOID_TELEMETRY": "0"}, "off"),
    ({"HUBZOID_TELEMETRY": "false"}, "off"),
    ({"HUBZOID_TELEMETRY": "OFF"}, "off"),
    ({"HUBZOID_TELEMETRY": "log"}, "log"),
    ({"HUBZOID_TELEMETRY": "nonsense"}, "on"),
    ({"CI": "true"}, "off"),
    ({"CI": "true", "HUBZOID_TELEMETRY_URL": "http://127.0.0.1:9"}, "on"),
    ({"GITHUB_ACTIONS": "true"}, "off"),
    ({"GITHUB_ACTIONS": "true", "HUBZOID_TELEMETRY_URL": "http://127.0.0.1:9"}, "on"),
    ({"CI": "false"}, "on"),
])
def test_switch_order(values, mode, monkeypatch):
    monkeypatch.setattr(switch, "_under_pytest", lambda: False)
    assert switch.status(values).mode == mode


def test_saved_off_wins_over_default(monkeypatch):
    monkeypatch.setattr(switch, "_under_pytest", lambda: False)
    got = switch.status({}, saved_off="this computer")
    assert got.mode == "off" and "telemetry off" in got.reason


def test_test_runs_never_reach_our_destination():
    assert switch.status({}).mode == "off"
    assert "tests" in switch.status({}).reason


def test_destination_default_and_custom():
    assert switch.destination({}) == (switch.DEFAULT_URL, switch.DEFAULT_KEY, True)
    assert switch.destination({"HUBZOID_TELEMETRY_URL": "ftp://x"})[2] is True
    url, key, ours = switch.destination({"HUBZOID_TELEMETRY_URL": "https://ph.example.com/",
                                         "HUBZOID_TELEMETRY_KEY": "phc_mine"})
    assert (url, key, ours) == ("https://ph.example.com", "phc_mine", False)


def test_hub_env_reads_only_telemetry_keys(tmp_path):
    (tmp_path / ".env").write_text("HUBZOID_TELEMETRY=0\nANTHROPIC_API_KEY=sk-secret\n")
    assert switch.hub_env(tmp_path) == {"HUBZOID_TELEMETRY": "0"}
    assert switch.hub_env(tmp_path / "missing") == {}


# ---- what an event may hold ---------------------------------------------------------

def test_clean_keeps_only_listed_fields():
    props = {"command": "init", "outcome": "ok", "duration": "1_5s", "prompt": SECRETS[0],
             "path": SECRETS[1], "email": SECRETS[2], "hubzoid_version": "2.1.4", "os": "darwin"}
    out = schema.clean("cli_command", props)
    assert set(out) == {"command", "outcome", "duration", "hubzoid_version", "os"}


def test_clean_turns_odd_values_into_other():
    out = schema.clean("cli_command", {"command": "../etc/passwd", "outcome": "exploded",
                                       "error_type": "Acme Corp Failure!", "model_kind": "my-gateway"})
    assert out == {"command": "other", "outcome": "other", "error_type": "other", "model_kind": "other"}
    out = schema.clean("hub_started", {"agents": -3, "skills": True, "sign_in": "yes", "connectors": 10**12})
    assert out == {"agents": 0, "connectors": 10_000_000}


def test_models_as_coarse_families():
    """LiteLLM ids become a provider and a family built from fixed words and
    version digits, with no table lookup. A custom name never leaves."""
    assert schema.resolve_model("claude-local") == ("anthropic", "claude-local")
    for raw, want in (("openai/gpt-5-mini", ("openai", "gpt-5-mini")),
                      ("anthropic/claude-sonnet-4-5", ("anthropic", "claude-sonnet-4")),
                      ("openrouter/anthropic/claude-haiku-4.5", ("openrouter", "claude-haiku-4")),
                      ("gemini/gemini-2.5-flash", ("gemini", "gemini-2.5-flash")),
                      ("bedrock/us.anthropic.claude-sonnet-4-5-20250929-v1:0", ("bedrock", "claude-sonnet-4")),
                      ("litellm/openai/o3-mini", ("openai", "o3-mini")),
                      ("gpt-4o", ("openai", "gpt-4o")),
                      ("ollama/llama3.1", ("ollama", "llama"))):
        assert schema.resolve_model(raw) == want, raw
    assert schema.resolve_model("openai/" + SECRETS[4]) == ("openai", "other")
    assert schema.resolve_model("azure/acme-prod-deployment") == ("azure", "other")
    assert schema.resolve_model("my-company/llama-finetune-v3")[1] == "llama"  # the family, never the name
    assert schema.clean("run_finished", {"model": SECRETS[4]})["model"] == "other"
    assert schema.clean("run_finished", {"model": "openrouter/anthropic/claude-haiku-4.5"})["model"] == \
        "claude-haiku-4"
    assert schema.resolve_model(None) == (None, None)


def test_error_types_from_known_modules_only():
    class AcmeLedgerError(Exception):
        pass

    AcmeLedgerError.__module__ = "acme_connector.errors"
    assert schema.error_type(TimeoutError()) == "TimeoutError"
    assert schema.error_type(AcmeLedgerError()) == "other"
    assert schema.error_type(None) is None


def test_buckets():
    assert [schema.duration(s) for s in (0.2, 3, 10, 60, 300, 4000)] == list(schema.DURATIONS)
    assert [schema.people(n) for n in (0, 1, 4, 9, 50)] == list(schema.PEOPLE)


def test_docs_list_every_event_and_field():
    text = DOCS.read_text()
    for event, fields in schema.EVENTS.items():
        assert f"`{event}`" in text, event
        for field in fields:
            assert f"`{field}`" in text, f"{event}.{field}"
    for field in schema.COMMON:
        assert f"`{field}`" in text, field
    for name in schema.MILESTONES:
        assert f"`{name}`" in text, name


# ---- the saved state --------------------------------------------------------------

def test_file_state_install_id_off_claims_notice(home):
    files = state.FileState()
    assert files.install_id(create=False) == (None, False)
    made, created = files.install_id(create=True)
    assert created and re.match(r"^[0-9a-f-]{36}$", made)
    assert files.install_id(create=True) == (made, False)
    assert oct(files.path.stat().st_mode & 0o777) == "0o600"
    assert files.claim("first_run") and not files.claim("first_run")
    assert files.set_disabled(True) and files.disabled()
    assert state.saved_off(None) == "this computer"
    files.set_disabled(False)
    assert state.saved_off(None) is None


def test_notice_once(home, monkeypatch):
    monkeypatch.setattr(switch, "_under_pytest", lambda: False)
    assert telemetry.cli_notice() == telemetry.NOTICE
    assert telemetry.cli_notice() is None


def test_no_notice_when_off(home, monkeypatch):
    monkeypatch.setenv("HUBZOID_TELEMETRY", "0")
    assert telemetry.cli_notice() is None
    assert not state.FileState().notice_shown()


def test_hosted_folds_are_shared_through_the_store(tmp_path):
    hub = tmp_path / "store-hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    one, two = state.StoreState(hub), state.StoreState(hub)  # two processes of one deployment
    day = 1765065600.0
    sent = [fold.note(one if i % 2 else two, "hub_started", {"agents": 1}, hub, True, day + i)
            for i in range(5)]
    assert sent == [True] * fold.FIRST + [False] * 2
    (item,) = fold.due(one, day + 86400, lambda held: True)
    assert item["props"] == {"agents": 1, "count": 2} and item["hub"] == str(hub) and item["store"]
    assert fold.due(two, day + 86400, lambda held: True) == []


def test_store_state_claims_once_and_off(tmp_path):
    hub = tmp_path / "store-hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    one, two = state.StoreState(hub), state.StoreState(hub)
    assert one.claim("milestone:first_run") is True
    assert two.claim("milestone:first_run") is False
    install, created = one.install_id(create=True)
    assert created and two.install_id(create=True) == (install, False)
    project = one.project_id("store-hub")
    assert project and two.project_id("store-hub") == project and one.project_id("other") != project
    assert not one.disabled()
    assert two.set_disabled(True) and one.disabled()  # no cache: another process's off counts at once


# ---- sending ----------------------------------------------------------------------

def test_events_reach_the_collector_clean(collector, home):
    telemetry.cli_command("init", seconds=2.5, outcome="ok",
                          extra={"model_kind": "claude-local", "key_saved": False, "interactive": True,
                                 "prompt": SECRETS[0]})
    telemetry.flush(5)
    events = collector.wait(2)
    names = [e["event"] for e in events]
    assert names == ["milestone", "cli_command"]
    assert events[0]["properties"]["name"] == "installed"
    cmd = events[1]
    assert cmd["properties"]["command"] == "init" and cmd["properties"]["duration"] == "1_5s"
    assert cmd["properties"]["$process_person_profile"] is False
    # Location is worked out at the destination, which then drops the IP.
    assert "$geoip_disable" not in cmd["properties"] and "$ip" not in cmd["properties"]
    assert cmd["properties"]["seconds"] == 2.5 and cmd["properties"]["caller"] in schema.CALLERS + ("other",)
    assert cmd["properties"]["python"].count(".") == 2
    assert cmd["distinct_id"] == state.FileState().install_id(create=False)[0]
    body = json.dumps(collector.batches)
    for secret in SECRETS:
        assert secret not in body
    assert collector.batches[0]["path"] == "/batch/"
    assert collector.batches[0]["body"]["api_key"] == "phc_test"
    assert collector.batches[0]["agent"].startswith("hubzoid/")


def test_installed_only_once(collector, home):
    telemetry.cli_command("doctor")
    telemetry.flush(5)
    sender.reset()
    telemetry._claimed.clear()
    telemetry.cli_command("doctor")
    telemetry.flush(5)
    names = [e["event"] for e in collector.wait(3)]
    assert names.count("milestone") == 1 and names.count("cli_command") == 2


def test_off_sends_nothing_at_once(collector, home):
    telemetry.cli_command("doctor")
    telemetry.flush(5)
    collector.wait(2)
    state.FileState().set_disabled(True)
    telemetry._cache.clear()
    telemetry.cli_command("doctor")
    telemetry.flush(2)
    time.sleep(0.2)
    assert [e["event"] for e in collector.events()].count("cli_command") == 1


@pytest.mark.parametrize("var, value", [("HUBZOID_TELEMETRY", "0"), ("DO_NOT_TRACK", "1")])
def test_env_off_never_queues(collector, home, monkeypatch, var, value):
    monkeypatch.setenv(var, value)
    telemetry.cli_command("doctor")
    telemetry.run_finished(None, kind="chat", outcome="ok")
    telemetry.flush(1)
    time.sleep(0.2)
    assert collector.events() == []
    assert not state.FileState().path.exists()  # not even an install id


def test_log_mode_prints_and_sends_nothing(collector, home, monkeypatch, capsys):
    monkeypatch.setenv("HUBZOID_TELEMETRY", "log")
    telemetry.cli_command("doctor", outcome="error", error=ValueError("bad " + SECRETS[2]))
    telemetry.flush(5)
    err = capsys.readouterr().err
    assert '"event": "cli_command"' in err and '"error_type": "ValueError"' in err
    assert SECRETS[2] not in err
    time.sleep(0.2)
    assert collector.events() == []
    assert not state.FileState().path.exists()


def test_run_finished_and_milestones(collector, home, tmp_path):
    hub = tmp_path / "my-hub"
    (hub / "knowledge").mkdir(parents=True)
    (hub / "AGENTS.md").write_text("# hub\n")
    (hub / "knowledge" / "refund-policy.md").write_text(SECRETS[0])
    telemetry.run_finished(None, kind="chat", trigger="chat", surface="web", model="claude-local",
                           outcome="ok", seconds=12)
    telemetry.run_finished(None, kind="workflow", trigger="schedule", surface="workflow", outcome="ok",
                           seconds=1)
    telemetry.flush(5)
    events = collector.wait(5)
    runs = [e["properties"] for e in events if e["event"] == "run_finished"]
    assert runs[0]["kind"] == "chat" and runs[0]["model"] == "claude-local" and runs[0]["provider"] == "anthropic"
    milestones = [e["properties"]["name"] for e in events if e["event"] == "milestone"]
    assert milestones == ["installed", "first_answer", "first_schedule_ran"]


def test_pages_and_messages_are_counted_with_their_firsts(collector, home):
    for _ in range(2):
        telemetry.page_opened(None, "chat")
        telemetry.message_sent(None, surface="web", model="claude-local", attachments=True)
    telemetry.page_opened(None, "/" + "Users/someone/acme-hub")  # not a page kind
    telemetry.flush(5)
    events = collector.wait(7)
    pages = [e["properties"]["page"] for e in events if e["event"] == "page_opened"]
    assert pages == ["chat", "chat", "other"]
    messages = [e["properties"] for e in events if e["event"] == "message_sent"]
    assert len(messages) == 2 and messages[0]["surface"] == "web" and messages[0]["attachments"] is True
    assert messages[0]["runtime"] == "claude-local"
    milestones = [e["properties"]["name"] for e in events if e["event"] == "milestone"]
    assert milestones.count("first_page_opened") == 1 and milestones.count("first_message_sent") == 1
    for secret in SECRETS:
        assert secret not in json.dumps(events)


def test_repeats_fold_into_one_event_with_a_count(collector, home, monkeypatch):
    for _ in range(6):
        telemetry.run_finished(None, kind="chat", outcome="error", seconds=2)
    telemetry.run_finished(None, kind="workflow", outcome="ok", seconds=1)  # another kind: sent
    telemetry.flush(5)
    time.sleep(0.2)
    runs = [e["properties"] for e in collector.events() if e["event"] == "run_finished"]
    assert [r["kind"] for r in runs] == ["chat"] * fold.FIRST + ["workflow"]
    held = json.loads((home / "config" / "hubzoid" / state.FOLDS_FILE).read_text())
    (rec,) = [r for day in held.values() for r in day.values() if r.get("held")]
    assert rec["n"] == 6 and rec["held"]["count"] == 3
    telemetry.send_held(force=True)
    telemetry.flush(5)
    folded = [e["properties"] for e in collector.wait(len(runs) + 2) if e["event"] == "run_finished"][-1]
    assert folded["count"] == 3 and folded["seconds"] == 6 and folded["seconds_max"] == 2
    assert folded["kind"] == "chat" and folded["outcome"] == "error"


def test_folds_are_due_after_an_hour_or_a_closed_day(home):
    where = state.FileState()
    day = 1765065600.0
    for i in range(5):
        assert fold.note(where, "cli_command", {"command": "status", "seconds": 1.0}, None, False,
                         day + i) is (i < fold.FIRST)
    accept = lambda held: True  # noqa: E731
    assert fold.due(where, day + 60, accept) == []
    (item,) = fold.due(where, day + 3 + fold.EVERY, accept)
    assert item["props"] == {"command": "status", "count": 2, "seconds": 2.0, "seconds_max": 1.0}
    assert fold.note(where, "cli_command", {"command": "status"}, None, False, day + 86400) is True
    assert fold.due(where, day + 86400, accept) == []
    assert list(where.read(where.folder / state.FOLDS_FILE)) == ["2025-12-08"]  # the closed day is gone


def test_a_fold_for_an_off_destination_stays_held(home):
    where = state.FileState()
    for i in range(4):
        fold.note(where, "cli_command", {"command": "status"}, None, False, 1765065600.0 + i)
    assert fold.due(where, 1765065600.0 + 86400, lambda held: False) == []
    assert len(fold.due(where, 1765065600.0 + 86400, lambda held: True)) == 1


def test_too_many_kinds_share_one_fold(home, monkeypatch):
    monkeypatch.setattr(fold, "MAX_KINDS", 2)
    where = state.FileState()
    sent = [fold.note(where, "cli_command", {"command": f"c{i}"}, None, False, 1765065600.0 + i)
            for i in range(2 + fold.FIRST + 2)]
    assert sent == [True] * (2 + fold.FIRST) + [False] * 2
    (item,) = fold.due(where, 1765065600.0 + 86400, lambda held: True)
    assert item["props"] == {"count": 2}


def test_destination_down_never_blocks(home, monkeypatch):
    monkeypatch.setenv("HUBZOID_TELEMETRY_URL", "http://127.0.0.1:9")  # nothing listens
    started = time.monotonic()
    for _ in range(20):
        telemetry.cli_command("doctor")
    assert time.monotonic() - started < 0.5  # queuing never waits on the network
    started = time.monotonic()
    telemetry.flush(0.5)
    assert time.monotonic() - started < 0.8


def test_slow_destination_bounded_exit_wait(home, monkeypatch):
    slow = Collector(delay=5)
    try:
        monkeypatch.setenv("HUBZOID_TELEMETRY_URL", slow.url)
        telemetry.cli_command("doctor")
        started = time.monotonic()
        telemetry.flush()  # the CLI's exit wait: longer while a post is under way, still bounded
        assert time.monotonic() - started < sender.EXIT_WAIT_POSTING + 0.4
    finally:
        slow.close()


def test_exit_wait_covers_the_count_behind_a_post(home, monkeypatch):
    """An eval run posts its result first; the command's own count, queued at
    exit behind that post, still goes out on a slow (not stuck) link."""
    slow = Collector(delay=0.6)
    try:
        monkeypatch.setenv("HUBZOID_TELEMETRY_URL", slow.url)
        telemetry.run_finished(None, kind="eval", trigger="cli", outcome="ok")
        time.sleep(0.1)  # its post is under way
        telemetry.cli_command("eval", subcommand="run")
        telemetry.flush()
        assert [e["event"] for e in slow.events()].count("cli_command") == 1
    finally:
        slow.close()


def test_full_queue_drops(home, monkeypatch):
    monkeypatch.setattr(sender, "QUEUE_SIZE", 2)
    s = sender.Sender()
    s.thread = object()  # no worker: the queue only fills
    for i in range(5):
        s.put(i)
    assert s.queue.qsize() == 2 and s.dropped == 3


def test_dependency_env(home, monkeypatch):
    monkeypatch.setattr(switch, "_under_pytest", lambda: False)
    assert telemetry.dependency_env() == {}
    monkeypatch.setenv("HUBZOID_TELEMETRY", "0")
    assert telemetry.dependency_env() == {"DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}


# ---- the CLI ------------------------------------------------------------------------

def _cli(args, env, cwd=None):
    return subprocess.run([sys.executable, "-m", "hubzoid", *args], capture_output=True, text=True,
                          env=env, cwd=cwd, timeout=120)


@pytest.fixture
def cli_env(home):
    env = {k: v for k, v in os.environ.items()
           if k not in ("HUBZOID_TELEMETRY", "CI", "GITHUB_ACTIONS", "DO_NOT_TRACK", "PYTEST_CURRENT_TEST")}
    env["XDG_CONFIG_HOME"] = str(home / "config")
    env["HUBZOID_TELEMETRY_URL"] = "http://127.0.0.1:9"  # on, but nothing listens: never the real one
    return env


def test_cli_off_on_status(cli_env, home):
    env = {**cli_env, "HUBZOID_TELEMETRY": "log"}
    got = _cli(["telemetry", "status"], env)
    assert got.returncode == 0 and "log" in got.stdout
    got = _cli(["telemetry", "off"], cli_env)
    assert got.returncode == 0 and "off" in got.stdout
    assert json.loads((home / "config" / "hubzoid" / "telemetry.json").read_text())["disabled"] is True
    got = _cli(["telemetry", "status"], cli_env)
    assert "off" in got.stdout and "telemetry off" in got.stdout
    got = _cli(["telemetry", "on"], cli_env)
    assert got.returncode == 0 and "on" in got.stdout


def test_cli_wrapper_keeps_exit_codes_and_logs(cli_env):
    env = {**cli_env, "HUBZOID_TELEMETRY": "log"}
    got = _cli(["telemetry", "show"], env)
    assert got.returncode == 0 and '"event": "cli_command"' in got.stdout + got.stderr
    bad = _cli(["no-such-command"], env)
    assert bad.returncode == 2
    line = [x for x in bad.stderr.splitlines() if x.startswith("[hubzoid telemetry]")][-1]
    props = json.loads(line.split("] ", 1)[1])["properties"]
    assert props["command"] == "other" and props["outcome"] == "error"
    ok = _cli(["secrets", "--help"], env)
    assert "[hubzoid telemetry]" not in ok.stderr  # help is not counted


def test_cli_error_traced_to_hubzoid_code(cli_env, tmp_path):
    """`hubzoid status` with no hub running: the handler's ConnectionError,
    traced to its line in Hubzoid, behind the typer.Exit it raised."""
    root = str(Path(__file__).resolve().parents[1])  # this checkout, not an installed copy
    env = {**cli_env, "HUBZOID_TELEMETRY": "log", "PYTHONPATH": root}
    got = _cli(["status"], env, cwd=tmp_path)
    assert got.returncode == 1
    line = [x for x in got.stderr.splitlines() if x.startswith("[hubzoid telemetry]")][-1]
    props = json.loads(line.split("] ", 1)[1])["properties"]
    assert props["error_type"] == "ConnectionError"
    assert props["error_where"].startswith("hubzoid.") and props["error_line"] > 0
    assert str(tmp_path) not in line


def test_cli_notice_printed_once(cli_env):
    first = _cli(["version"], cli_env)
    second = _cli(["version"], cli_env)
    assert "anonymous usage data" in first.stderr
    assert "anonymous usage data" not in second.stderr


def test_hub_env_destination_is_used(home, tmp_path, monkeypatch):
    """A hub's own HUBZOID_TELEMETRY_URL is where its events go, CI or not."""
    own = Collector()
    try:
        monkeypatch.setenv("CI", "true")
        hub = tmp_path / "hub"
        hub.mkdir()
        (hub / "AGENTS.md").write_text("# hub\n")
        (hub / ".env").write_text(f"HUBZOID_TELEMETRY_URL={own.url}\nHUBZOID_TELEMETRY_KEY=phc_mine\n")
        telemetry.cli_command("doctor", hub_dir=hub)
        telemetry.flush(5)
        events = own.wait(2)
        assert [e["event"] for e in events] == ["milestone", "cli_command"]
        assert own.batches[0]["body"]["api_key"] == "phc_mine"
    finally:
        own.close()


def test_hub_env_off_wins_over_shell(tmp_path, monkeypatch):
    monkeypatch.setenv("HUBZOID_TELEMETRY", "1")
    monkeypatch.setenv("DO_NOT_TRACK", "0")
    assert switch.env({"HUBZOID_TELEMETRY": "0"})["HUBZOID_TELEMETRY"] == "0"
    assert switch.env({"DO_NOT_TRACK": "1"})["DO_NOT_TRACK"] == "1"
    assert switch.env({"HUBZOID_TELEMETRY": "1"})["HUBZOID_TELEMETRY"] == "1"


def test_off_never_touches_the_hosted_store(home, tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setenv("HUBZOID_DATA_DIR", str(data))
    monkeypatch.setenv("DO_NOT_TRACK", "1")
    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("# hub\n")
    assert telemetry.cli_notice(hub) is None
    assert telemetry.status(hub).mode == "off"
    assert telemetry.dependency_env(hub)["DISABLE_TELEMETRY"] == "1"
    assert not any(p.suffix == ".db" for p in tmp_path.rglob("*"))
    assert state.StoreState(hub).disabled() is False  # no store: nothing saved, none made
    assert not any(p.suffix == ".db" for p in tmp_path.rglob("*"))


def test_test_guard_allows_only_a_local_collector(monkeypatch):
    assert switch.status({"HUBZOID_TELEMETRY_URL": "https://ph.example.com"}).mode == "off"
    assert switch.status({"HUBZOID_TELEMETRY_URL": "http://127.0.0.1:8"}).mode == "on"


def test_unreadable_hosted_setting_fails_closed(home, tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    hub.mkdir()
    monkeypatch.setattr(state.StoreState, "disabled", lambda self: (_ for _ in ()).throw(OSError("db down")))
    assert "could not be read" in state.saved_off(hub, store=True)


def test_milestones_still_claimed_when_a_run_is_held(collector, home, monkeypatch):
    monkeypatch.setattr(fold, "FIRST", 0)
    telemetry.run_finished(None, kind="chat", outcome="ok")  # held, but the first answer
    telemetry.flush(5)
    names = [(e["event"], e["properties"].get("name")) for e in collector.wait(2)]
    assert ("milestone", "first_answer") in names
    assert [n for n in names if n[0] == "run_finished"] == []


def test_notice_skipped_when_lock_is_busy(home, monkeypatch):
    monkeypatch.setattr(switch, "_under_pytest", lambda: False)
    import fcntl

    folder = state.FileState().folder
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "telemetry.lock", "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        started = time.monotonic()
        assert telemetry.cli_notice() is None
        assert time.monotonic() - started < 0.5
    assert telemetry.cli_notice() == telemetry.NOTICE


# ---- error location, system details, caller -------------------------------------------

def _raise_in(module: str, func: str):
    code = compile(f"def {func}():\n    raise ValueError('secret detail')\n", f"<{module}>", "exec")
    scope = {"__name__": module}
    exec(code, scope)  # noqa: S102 - a frame that claims a module name
    return scope[func]


def test_error_location_is_the_deepest_hubzoid_frame():
    inner = _raise_in("hubzoid.workflows.runtime", "start")
    outer = _raise_in("some_dependency", "call")
    try:
        inner()
    except ValueError as exc:
        where, line = schema.error_location(exc)
    assert where == "hubzoid.workflows.runtime:start" and line == 2
    try:
        outer()
    except ValueError as exc:
        assert schema.error_location(exc) == (None, None)
    assert schema.error_location(RuntimeError("never raised")) == (None, None)
    for name in ("_hubzoid_wf_acme_month_end:run", "hubzoid_restricted_acme:run", "hubzoid.x:<lambda>",
                 "acme.hubzoid:run"):
        assert schema.clean("run_finished", {"error_where": name}) == {}
    assert schema.clean("run_finished", {"seconds": 3.14159, "error_line": 12}) == {"seconds": 3.1,
                                                                                    "error_line": 12}


def test_exit_cause_follows_the_chain():
    import typer

    from hubzoid.cli import _exit_cause

    def exit_from(raise_from):
        try:
            try:
                raise ConnectionError("x")
            except ConnectionError as exc:
                if raise_from == "none":
                    raise typer.Exit(1) from None
                if raise_from == "cause":
                    raise typer.Exit(1) from exc
                raise typer.Exit(1)
        except typer.Exit as ex:
            try:
                raise SystemExit(1) from ex if raise_from == "cause" else None
            except SystemExit as final:
                return final

    assert isinstance(_exit_cause(exit_from("cause")), ConnectionError)
    assert _exit_cause(exit_from("none")) is None
    assert _exit_cause(SystemExit(1)) is None


def test_caller_order():
    from hubzoid.telemetry import system

    assert system.caller({"CLAUDECODE": "1", "CODEX_THREAD_ID": "t"}) == "codex"
    assert system.caller({"CLAUDECODE": "1", "TERM_PROGRAM": "vscode"}) == "claude_code"
    assert system.caller({"CURSOR_TRACE_ID": "x", "TERM_PROGRAM": "vscode"}) == "cursor"
    assert system.caller({"TERM_PROGRAM": "vscode"}) == "vscode"


def test_system_details_from_fixed_lists(monkeypatch):
    from hubzoid.telemetry import system

    monkeypatch.setattr(system, "_cached", None)
    monkeypatch.setenv("RAILWAY_ENVIRONMENT", "production")
    got = system.details()
    assert got["hosting"] == "railway" and isinstance(got["container"], bool)
    props = schema.clean("cli_command", {**got, "hosting": "my-company-cloud", "distro": "acme-linux"})
    assert props["hosting"] == "other" and props["distro"] == "other"
    monkeypatch.setattr(system, "_cached", None)


def test_failed_check_ids_are_code_names_only():
    sent = schema.clean("cli_command", {"command": "doctor", "error_type": "checks_failed",
                                        "failed_checks": ["hub.agents_md", "model.credentials",
                                                          "eval.acme-refunds", "eval.acme", "probe.client_acme",
                                                          "acme.check", "model.client_acme", "Not An Id",
                                                          "/home/me/hub", "hub.agents_md"]})
    assert sent["failed_checks"] == ["hub.agents_md", "model.credentials", "eval.case", "probe.check", "other"]
    assert sent["error_type"] == "checks_failed"
    assert schema.clean("cli_command", {"failed_checks": "hub.agents_md"}) == {}


def test_every_doctor_check_id_is_allowed():
    """A check added to doctor without its id here would be sent as "other"."""
    source = (ROOT / "hubzoid" / "doctor.py").read_text()
    ids = set(re.findall(r'Check\("([a-z_.]+)"', source)) | set(re.findall(r'"((?:db|secrets)\.[a-z_]+)"', source))
    assert ids and ids <= schema.DOCTOR_CHECKS, ids - schema.DOCTOR_CHECKS


# ---- regressions: December telemetry review ---------------------------------------

def test_github_actions_is_ci(monkeypatch):
    monkeypatch.setattr(switch, "_under_pytest", lambda: False)
    assert switch.status({"GITHUB_ACTIONS": "true"}).reason == "GITHUB_ACTIONS is set"
    assert switch.env({"GITHUB_ACTIONS": "true"}).get("GITHUB_ACTIONS") == "true"  # read from a hub's .env too
    assert telemetry.common(None, {"GITHUB_ACTIONS": "true"}, False)["ci"] is True


@pytest.mark.parametrize("env, container, hosted, want", [
    ({"RAILWAY_PROJECT_ID": "x", "CI": "1"}, True, True, "railway"),
    ({"GITLAB_CI": "true", "CI": "true"}, False, False, "ci"),
    ({}, True, False, "docker"),
    ({"HUBZOID_DATA_DIR": "/data"}, False, True, "other"),
    ({}, False, False, "local"),
])
def test_hosting_always_set(monkeypatch, env, container, hosted, want):
    from hubzoid.telemetry import system

    for key in [k for _n, ks in system._HOSTING for k in ks] + ["CI", "GITHUB_ACTIONS", "HUBZOID_DATA_DIR",
                                                               "HUBZOID_AUTH"]:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(system, "_container", lambda: container)
    monkeypatch.setattr(system, "_cached", None)
    assert system._hosting() == want
    assert schema.clean("cli_command", {"hosting": want})["hosting"] == want
    monkeypatch.setattr(system, "_cached", None)


def test_run_without_a_model_uses_the_hubs(monkeypatch, tmp_path):
    """Workflow runs name no model: the hub's own (its settings, not only
    MODEL in the environment) gives provider and family."""
    monkeypatch.delenv("MODEL", raising=False)
    monkeypatch.setattr(telemetry, "hub_model", lambda hub_dir: "openrouter/anthropic/claude-sonnet-4.5")
    got = telemetry._resolve("run_finished", {"kind": "workflow", "_model": None}, tmp_path)
    assert (got["provider"], got["model"], got["runtime"]) == ("openrouter", "claude-sonnet-4", "litellm")


def test_installed_sent_until_a_post_is_accepted(collector, home):
    """The first command's post failed (or the process exited mid-post):
    the next command still carries `installed`, and only once."""
    collector.status = 500
    telemetry.cli_command("version")
    telemetry.flush(5)
    collector.wait(2)
    assert "installed" not in json.dumps(state.FileState().read())
    collector.status = 200
    for _ in range(2):
        sender.reset()
        telemetry._claimed.clear()
        telemetry.cli_command("doctor")
        telemetry.flush(5)
    events = collector.wait(6)
    installed = [e for e in events if e["event"] == "milestone"]
    assert len(installed) == 2  # one refused, one accepted, none after
    assert installed[0]["uuid"] == installed[1]["uuid"]  # the destination keeps one copy
    assert state.FileState().seen("installed")


def test_a_failed_milestone_goes_with_the_next_event(collector, home):
    """Not only `installed`: a milestone whose post failed goes again with the
    next event, in this process and after a restart, until it is accepted."""
    collector.status = 500
    telemetry.milestone("first_correction_saved")
    telemetry.flush(5)
    telemetry.cli_command("doctor")  # same process, still down
    telemetry.flush(5)
    assert not state.FileState().seen("first_correction_saved")
    collector.status = 200
    sender.reset()
    telemetry._claimed.clear()  # a new process
    for _ in range(2):
        telemetry.cli_command("doctor")
        telemetry.flush(5)
    names = [e["properties"]["name"] for e in collector.wait(9) if e["event"] == "milestone"]
    assert names.count("first_correction_saved") == 3  # refused twice, accepted once, none after
    assert state.FileState().seen("first_correction_saved")


def test_an_answer_after_a_failed_delivery_is_reported(collector, home):
    """The MCP / `hubzoid test` shortcut skips later answers only while the
    first one is on its way or accepted."""
    collector.status = 500
    telemetry.answered(None)
    telemetry.flush(5)
    collector.status = 200
    telemetry.answered(None)
    telemetry.flush(5)
    names = [e["properties"]["name"] for e in collector.wait(4) if e["event"] == "milestone"]
    assert names.count("first_answer") == 2 and state.FileState().seen("first_answer")


@pytest.mark.parametrize("status, ok", [(200, True), (202, True), (302, False), (307, False), (500, False)])
def test_only_a_2xx_is_accepted(home, status, ok):
    """Redirects are not followed, so a 3xx never reached the collector."""
    c = Collector(status=status)
    try:
        assert sender.Sender()._post(c.url, "phc_test", []) is ok
    finally:
        c.close()


def test_an_eval_whose_judge_timed_out_still_answered():
    raw = {"kind": "eval", "cases": 1, "cases_errored": 1, "cases_answered": 1}
    assert "first_answer" in telemetry._follow_ups("run_finished", raw, None)
    assert "first_answer" not in telemetry._follow_ups("run_finished", {**raw, "cases_answered": 0}, None)


def test_first_answer_from_eval_mcp_and_test(collector, home, tmp_path):
    telemetry.run_finished(None, kind="eval", trigger="cli", outcome="error", cases=2, cases_failed=2,
                           cases_errored=2)  # every case broke: no answer
    telemetry.flush(5)
    assert "first_answer" not in json.dumps(collector.wait(2))
    telemetry.run_finished(None, kind="eval", trigger="cli", outcome="error", cases=2, cases_failed=1,
                           cases_errored=0)  # answered; the checks failed one
    telemetry.flush(5)
    names = [e["properties"].get("name") for e in collector.wait(4) if e["event"] == "milestone"]
    assert names.count("first_answer") == 1
    telemetry.answered(None)  # MCP tool or `hubzoid test`: claimed already, nothing more
    telemetry.flush(5)
    time.sleep(0.2)
    names = [e["properties"].get("name") for e in collector.events() if e["event"] == "milestone"]
    assert names.count("first_answer") == 1


def test_answered_alone_reaches_first_answer(collector, home, tmp_path):
    hub = tmp_path / "hub"
    (hub / "knowledge").mkdir(parents=True)
    (hub / "AGENTS.md").write_text("# hub\n")
    (hub / "knowledge" / "pricing.md").write_text("ours")
    telemetry._answered.clear()
    telemetry.answered(hub)
    telemetry.answered(hub)  # once per process
    telemetry.flush(5)
    names = [e["properties"]["name"] for e in collector.wait(3) if e["event"] == "milestone"]
    assert names == ["installed", "first_answer", "first_answer_own_material"]


def test_plain_exit_carries_a_code_and_where():
    """A command that prints its problem and exits 1 with no error behind it."""
    import typer

    from hubzoid.cli import _exit_info

    fail = _raise_in("hubzoid.cli", "eval_run")
    try:
        try:
            fail()
        except ValueError:
            raise typer.Exit(1) from None
    except typer.Exit as exc:
        try:
            raise SystemExit(1)
        except SystemExit as final:
            final.__context__ = exc
            got = _exit_info(final, 1)
    assert got["error_type"] == "exit_1"
    assert got["error_where"].startswith("hubzoid.") and "secret" not in json.dumps(got)
    assert _exit_info(SystemExit("text"), "text")["error_type"] == "exit_other"
    assert schema.clean("cli_command", {"error_type": "exit_1"})["error_type"] == "exit_1"


def test_doctor_failure_names_its_checks(cli_env, tmp_path):
    root = str(Path(__file__).resolve().parents[1])
    env = {**cli_env, "HUBZOID_TELEMETRY": "log", "PYTHONPATH": root}
    got = _cli(["doctor", str(tmp_path)], env, cwd=tmp_path)
    assert got.returncode == 2
    assert "hub.agents_md" in got.stdout or "hub.dir" in got.stdout  # the output names the check
    line = [x for x in got.stderr.splitlines() if x.startswith("[hubzoid telemetry]")][-1]
    props = json.loads(line.split("] ", 1)[1])["properties"]
    assert props["error_type"] == "not_a_hub" and props["failed_checks"]
    assert props["error_where"] == "hubzoid.cli:doctor"
    assert str(tmp_path) not in line


def test_status_answers_when_files_cannot_be_read(home, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from hubzoid.telemetry.cli import telemetry_app

    runner = CliRunner()
    folder = state.FileState().folder
    folder.mkdir(parents=True)
    (folder / "telemetry.json").write_text("{not json")  # corrupt
    got = runner.invoke(telemetry_app, ["status"])
    assert got.exit_code == 0 and "Install id: none yet" in got.output
    (folder / "telemetry.json").write_text('["a list"]')
    assert runner.invoke(telemetry_app, ["status"]).exit_code == 0
    # No home folder at all (a container user with no HOME and no passwd entry).
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: (_ for _ in ()).throw(RuntimeError("no home"))))
    got = runner.invoke(telemetry_app, ["status"])
    assert got.exit_code == 0 and "Usage telemetry:" in got.output, got.output
    assert runner.invoke(telemetry_app, ["off"]).exit_code == 1  # says it could not save, no traceback
    monkeypatch.undo()
    # This folder deleted, and the install id unreadable.
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    monkeypatch.setattr(state.FileState, "install_id",
                        lambda self, create: (_ for _ in ()).throw(PermissionError("denied")))
    got = runner.invoke(telemetry_app, ["status"])
    assert got.exit_code == 0 and "could not be read (PermissionError)" in got.output, got.output


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores folder permissions")
@pytest.mark.skipif(sys.platform == "win32", reason="chmod does not make a folder read-only on Windows")
def test_unwritable_config_folder_is_not_writable(home):
    folder = state.FileState().folder
    folder.parent.mkdir(parents=True)
    folder.parent.chmod(0o500)
    try:
        assert state.FileState().writable() is False
        assert state.FileState().set_disabled(True) is False
    finally:
        folder.parent.chmod(0o700)
