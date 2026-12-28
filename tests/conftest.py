"""Shared test fixtures."""
from __future__ import annotations

import os
import shutil
import socket
import subprocess

import pytest

# LiteLLM downloads its model price list at import unless told to use the copy
# it ships. That remote list changes under us (October 2026 it stopped pricing
# openrouter/anthropic/claude-haiku-4.5), so tests read the shipped copy.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

# 2.0 asks administrators to set up two-step sign-in by default. Tests that are
# about something else sign in with a password alone; the MFA tests turn the
# policy on themselves (tests/test_auth_mfa.py).
os.environ.setdefault("HUBZOID_MFA_REQUIRED", "none")
# A wide, fixed terminal: long temp paths (CI, parallel workers) must not wrap
# the CLI's messages that tests look for.
os.environ["COLUMNS"] = "250"
# Typer styles and boxes its errors when GITHUB_ACTIONS is set, so CI saw other
# text than a laptop. Tests read the plain form everywhere.
os.environ["_TYPER_FORCE_DISABLE_TERMINAL"] = "1"

# Every bridge takes a weekly backup by default. Tests that build an app are
# about something else; tests/test_backup_verify.py runs the schedule itself.
os.environ.setdefault("HUBZOID_BACKUPS", "off")
# Hubzoid's own usage counts never leave a test run, nor a process a test
# starts. tests/test_telemetry*.py turn them on against a local collector.
os.environ["HUBZOID_TELEMETRY"] = "0"

# With sign-in off only a connection from this machine is the owner, so the
# in-process test client connects from 127.0.0.1 (a test may pass `client=`).
from functools import partialmethod  # noqa: E402

from starlette.testclient import TestClient as _TestClient  # noqa: E402

_TestClient.__init__ = partialmethod(_TestClient.__init__, client=("127.0.0.1", 50000))

# A test must never signal "every process I own": os.kill(-1) or os.killpg(0/1)
# (killpg(1) is kill(-1)). On a CI runner that kills the runner itself, and the
# job hangs with no log. A stand-in process (MagicMock pid == 1) is the usual way in.
_real_kill, _real_killpg = os.kill, getattr(os, "killpg", None)


def _guarded_kill(pid, sig):
    if type(pid) is not int or pid in (0, -1):
        raise AssertionError(f"test tried os.kill({pid!r}, {sig})")
    return _real_kill(pid, sig)


def _guarded_killpg(pgid, sig):
    if type(pgid) is not int or pgid <= 1:
        raise AssertionError(f"test tried os.killpg({pgid!r}, {sig})")
    return _real_killpg(pgid, sig)


os.kill = _guarded_kill
if _real_killpg is not None:
    os.killpg = _guarded_killpg


# Property tests (Hypothesis). `ci` is the default: few examples, derandomized
# so a pull request never fails on an unlucky draw unrelated to its change. The
# nightly workflow sets HYPOTHESIS_PROFILE=nightly for a large random search.
def _hypothesis_profiles() -> None:
    try:
        from hypothesis import HealthCheck, settings
    except ImportError:  # the dev extra is not installed
        return
    settings.register_profile(
        "ci", max_examples=50, deadline=1000, derandomize=True,
        suppress_health_check=[HealthCheck.too_slow])
    settings.register_profile(
        "nightly", max_examples=1000, deadline=None, derandomize=False, print_blob=True,
        suppress_health_check=[HealthCheck.too_slow])
    settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))


_hypothesis_profiles()


# Tests that took 5 s or more (.test_durations) are marked `heavy`. CI leaves
# them out to keep checks to minutes; run them with `pytest -m heavy`.
_HEAVY_SECONDS = 5.0


def _heavy_ids() -> set[str]:
    import json
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / ".test_durations"
    try:
        return {k for k, v in json.loads(path.read_text()).items() if v >= _HEAVY_SECONDS}
    except (OSError, ValueError):
        return set()


def pytest_collection_modifyitems(config, items):
    heavy = _heavy_ids()
    for item in items:
        if item.nodeid in heavy:
            item.add_marker(pytest.mark.heavy)


@pytest.fixture(scope="session")
def postgres_url(tmp_path_factory):
    initdb, pg_ctl = shutil.which("initdb"), shutil.which("pg_ctl")
    if not initdb or not pg_ctl:
        pytest.skip("local PostgreSQL binaries are not installed")
    root = tmp_path_factory.mktemp("hubzoid-postgres")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    subprocess.run(
        [
            initdb,
            "-D",
            str(root / "data"),
            "-U",
            "hz_test",
            "-A",
            "trust",
            "--no-locale",
            "--encoding=UTF8",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        [
            pg_ctl,
            "-D",
            str(root / "data"),
            "-l",
            str(root / "server.log"),
            "-o",
            f"-h 127.0.0.1 -p {port} -k ''",
            "-w",
            "start",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        yield f"postgresql+psycopg://hz_test@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run(
            [pg_ctl, "-D", str(root / "data"), "-m", "immediate", "-w", "stop"],
            check=True,
            capture_output=True,
            text=True,
        )


@pytest.fixture
def fresh_postgres_url(postgres_url):
    """A new, empty database on the session's server: for tests whose result
    depends on rows other tests leave behind (who the org admins are)."""
    import uuid

    from sqlalchemy import create_engine, text

    name = "hz_" + uuid.uuid4().hex[:12]
    admin = create_engine(postgres_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f"CREATE DATABASE {name}"))
    admin.dispose()
    return postgres_url.rsplit("/", 1)[0] + "/" + name


@pytest.fixture(autouse=True)
def _restore_environment():
    """Put the process environment back after each test. Code under test loads
    a hub's settings into os.environ on purpose (settings.load, `hubzoid run`
    with a deployment file), and a parallel worker runs many test files in one
    process, so one test's MODEL or DATABASE_URL reached a later test and
    changed what it saw (`budgets show` read another hub's model)."""
    saved = dict(os.environ)
    yield
    if dict(os.environ) != saved:
        for key in set(os.environ) - set(saved):
            del os.environ[key]
        for key, value in saved.items():
            if os.environ.get(key) != value:
                os.environ[key] = value


@pytest.fixture(autouse=True)
def _planned_ports_ignore_this_machine(request, monkeypatch):
    """Port planning skips ports in use on this machine. Unit tests plan the
    same ports wherever they run; a test about busy ports sets its own probe
    or is marked ``real_ports``."""
    if request.node.get_closest_marker("real_ports"):
        return
    import hubzoid.gateway as gateway

    monkeypatch.setattr(gateway, "port_free", lambda port, host="127.0.0.1": True)


@pytest.fixture(autouse=True)
def _mcp_without_sessions(monkeypatch):
    """Most MCP tests post one JSON-RPC call per request, with no session. A
    test of sessions (elicitation) removes this first."""
    monkeypatch.setenv("MCP_STATELESS", "true")


@pytest.fixture(autouse=True)
def _access_before_sign_up(request, monkeypatch):
    """Invite-only (sign-up off, the default) refuses access for an email with
    no account, in tests as in a real hub. A test whose subject is access
    given before a sign-up (the "awaiting sign-up" state, a made-up email
    standing for someone who will sign up) is marked ``signup_open``."""
    if not request.node.get_closest_marker("signup_open"):
        return
    from hubzoid.access.service import AccessService

    monkeypatch.setattr(AccessService, "_needs_invite", lambda self, subject: False)


_REAL_MODEL_MARKERS = ("e2e", "e2e_llm", "e2e_ui", "e2e_browser", "real_logins")


@pytest.fixture(autouse=True)
def _no_real_logins_or_model_calls(request, monkeypatch):
    """Unit tests never start `claude` or `codex` to read a login and never make
    the one real check call (init, the model.reply diagnostic). The probes say
    neither CLI is installed and the check says the model answered, and init
    and run do not stop for a missing Claude Code. Tests of
    those functions are marked ``real_logins`` and fake the CLIs themselves;
    e2e tests use the real ones."""
    if any(request.node.get_closest_marker(m) for m in _REAL_MODEL_MARKERS):
        return
    from hubzoid import factory_claude, factory_codex, runtime

    factory_claude.clear_login_cache()
    monkeypatch.setattr(factory_claude, "claude_login", lambda: None)
    monkeypatch.setattr(factory_codex, "codex_login", lambda: None)
    monkeypatch.setattr(runtime, "reply_check", lambda hub_dir, **kw: (True, ""))
    from hubzoid import cli

    monkeypatch.setattr(cli, "_claude_code_problem", lambda hub_dir, **kw: None)
    monkeypatch.setattr(cli, "_codex_problem", lambda hub_dir: None)
    monkeypatch.setattr(cli, "_start_model_check", lambda hub, env: None)


@pytest.fixture(autouse=True)
def _codex_check_passes(request, monkeypatch):
    """Hubzoid's Codex check (`hubzoid.codex_check`) runs a real Codex turn
    against a stand-in model. Unit tests that fake the `codex` CLI see it pass;
    tests of the check itself are marked ``real_codex_check``, and e2e tests
    run it as written."""
    if request.node.get_closest_marker("real_codex_check") or any(
            request.node.get_closest_marker(m) for m in ("e2e", "e2e_llm")):
        return
    from hubzoid import codex_check

    codex_check.forget()
    monkeypatch.setattr(codex_check, "require", lambda binary, version, **kw: None)


@pytest.fixture(autouse=True)
def _no_bundled_claude(request, monkeypatch):
    """claude-agent-sdk ships its own `claude`, which would make every "not
    installed" test find one. Only e2e tests use it."""
    if any(request.node.get_closest_marker(m) for m in _REAL_MODEL_MARKERS if m != "real_logins"):
        return
    from hubzoid import logins

    monkeypatch.setattr(logins, "bundled_claude", lambda: None)
