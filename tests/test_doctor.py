"""`hubzoid doctor`: stable check ids, JSON for scripts, read only."""
from __future__ import annotations

import json
import time

import pytest
from typer.testing import CliRunner

from hubzoid import cli, datadir
from hubzoid import doctor as doc

# Every id doctor can report. Ids are only ever added: a rename breaks scripts.
STABLE_IDS = {
    "hub.dir", "hub.agents_md", "hub.env", "runtime.build", "schedule.tasks",
    "workflows.definitions", "access.restricted", "identity.resolver", "deps.versions", "deps.sqlite",
    "db.operational", "db.hub", "db.read", "auth.bridge_keys", "auth.chat_signin",
    "exposure.bind", "model.credentials", "backup.age", "scheduler.health",
    "config.layers", "secrets.deployment", "secrets.hub", "secrets.restricted",
    "secrets.names", "auth.google_merge",
    "ui.mode", "ui.openwebui_extra", "ui.openwebui_data", "exposure.local_mode", "deployment.key",
    "tools.legacy_management_flag", "access.who", "mcp.access_group", "tools.schemas", "files.s3", "learning.store",
    "connectors.files", "agents.mode", "telemetry.usage", "model.answers",
}


@pytest.fixture
def hub(tmp_path, monkeypatch):
    h = tmp_path / "hub"
    h.mkdir()
    (h / "AGENTS.md").write_text("---\nname: hub\ndescription: d\nmodel: openrouter/anthropic/claude-haiku-4.5\n---\nbody")
    for k in ("HUBZOID_OPERATIONAL_DB", "HUBZOID_DBOS_DB", "DATABASE_URL", "HUBZOID_DEPLOYMENT",
              "MODEL", "WEBUI_AUTH", "WEBUI_SECRET_KEY", "HUBZOID_HOST", "BRIDGE_API_KEYS",
              "HUBZOID_UI", "HUBZOID_AUTH", "HUBZOID_SECRET_KEY", "HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK",
              "HUBZOID_ADMIN_EMAIL", "WEBUI_ADMIN_EMAIL", "HUBZOID_PUBLIC_URL", "WEBUI_URL",
              "HUBZOID_ALLOWED_ORIGINS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-test")
    from hubzoid import access, migrations

    access._stores.clear()
    migrations._done.clear()
    return h


def _by_id(checks):
    return {c.id: c for c in checks}


def test_ids_are_stable_and_doctor_creates_nothing(hub):
    checks = doc.run(hub)
    assert {c.id for c in checks} <= STABLE_IDS
    assert {c.status for c in checks} <= {"ok", "info", "warn", "fail"}
    c = _by_id(checks)
    assert c["db.operational"].status == "info" and "Not created yet" in c["db.operational"].summary
    assert not (hub / ".hubzoid" / "hub.db").exists()  # read only
    assert not (hub / ".hubzoid" / "secret.key").exists()
    assert c["model.credentials"].status == "ok"


def test_unsafe_settings_fail(hub, monkeypatch):
    c = _by_id(doc.run(hub))
    assert c["auth.bridge_keys"].status == "info"  # unset: `hubzoid run` makes a random key

    monkeypatch.setenv("BRIDGE_API_KEYS", "dev,other-key-long-enough")
    assert _by_id(doc.run(hub))["auth.bridge_keys"].status == "fail"
    monkeypatch.setenv("BRIDGE_API_KEYS", "short")
    assert _by_id(doc.run(hub))["auth.bridge_keys"].status == "warn"
    monkeypatch.setenv("BRIDGE_API_KEYS", "a-properly-long-random-key")
    assert _by_id(doc.run(hub))["auth.bridge_keys"].status == "ok"

    # The web app: an exposed port without sign-in is the local-mode guard.
    monkeypatch.setenv("HUBZOID_HOST", "0.0.0.0")
    c = _by_id(doc.run(hub))
    assert c["exposure.bind"].status == "warn" and c["exposure.local_mode"].status == "fail"
    assert c["auth.chat_signin"].status == "info"
    monkeypatch.setenv("HUBZOID_AUTH", "true")
    c = _by_id(doc.run(hub))
    assert "exposure.local_mode" not in c and c["auth.chat_signin"].status == "warn"  # no first admin
    # Open WebUI's sign-in name never turns sign-in on; doctor names it as a blocker.
    monkeypatch.delenv("HUBZOID_AUTH")
    monkeypatch.setenv("WEBUI_AUTH", "true")
    c = _by_id(doc.run(hub))
    assert c["exposure.local_mode"].status == "fail"
    assert c["ui.retired_setting"].status == "fail" and "HUBZOID_AUTH" in c["ui.retired_setting"].summary
    monkeypatch.delenv("WEBUI_AUTH")

    monkeypatch.delenv("OPENROUTER_API_KEY")
    c = _by_id(doc.run(hub))["model.credentials"]
    assert c.status == "fail" and "OPENROUTER_API_KEY" in c.summary


def test_model_credentials_ask_the_logins_not_folders(hub, monkeypatch, tmp_path):
    from hubzoid import factory_claude, factory_codex, runtime
    from hubzoid.logins import Login

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude").mkdir()                       # a leftover folder is not a login
    monkeypatch.setenv("MODEL", "claude-local")
    for key in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    assert doc._model(hub).status == "fail"
    monkeypatch.setattr(factory_claude, "claude_login", lambda: Login("claude-local", True, "subscription", "team"))
    check = doc._model(hub)
    assert check.status == "ok" and "Team plan" in check.summary
    monkeypatch.setattr(factory_claude, "claude_login", lambda: None)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "dummy")  # gitleaks:allow
    assert doc._model(hub).status == "ok"                # an env token still counts

    class CodexRuntime:
        name = "codex-local"

    monkeypatch.setattr(runtime, "build", lambda hub_dir: CodexRuntime())
    monkeypatch.setattr(factory_codex, "codex_login",
                        lambda: Login("codex-local", True, problem="not_file_backed", fix="codex login --file"))
    check = _by_id(doc._hub_checks(hub))["runtime.codex_login"]
    assert check.status == "fail" and "not in a file the runtime can use" in check.summary
    assert "codex login --file" in check.summary


def test_doctor_asks_the_model_once_its_key_is_there(hub, monkeypatch):
    """A key that is set but refused passes model.credentials and fails
    model.answers, in the provider's own words, with the fix."""
    from hubzoid import runtime

    asked = []

    def reply(hub_dir, **kw):
        asked.append(kw.get("timeout"))
        return answer

    monkeypatch.setattr(runtime, "reply_check", reply)
    answer = (False, "Invalid API key · Fix external API key")
    c = _by_id(doc.run(hub, model_call=True))
    assert c["model.credentials"].status == "ok"
    check = c["model.answers"]
    assert check.status == "fail" and "did not answer a test question: Invalid API key" in check.summary
    assert "openrouter/anthropic/claude-haiku-4.5" in check.summary and ".env" in check.fix
    assert asked == [doc.ANSWER_SECONDS]

    answer = (True, "")
    assert _by_id(doc.run(hub, model_call=True))["model.answers"].status == "ok"
    assert "model.answers" not in _by_id(doc.run(hub))           # only when asked for
    monkeypatch.delenv("OPENROUTER_API_KEY")                       # no key: nothing to ask with
    asked.clear()
    assert "model.answers" not in _by_id(doc.run(hub, model_call=True)) and asked == []


@pytest.mark.real_logins          # the real reply_check, not conftest's stand-in
def test_the_test_question_never_creates_or_upgrades_the_hubs_database(hub, monkeypatch):
    """Doctor stays read-only: the test question holds no budget and writes no
    usage row, the two steps of a model call that open the hub's database."""
    from hubzoid import budgets, runtime, usage

    monkeypatch.setenv("MODEL", "hubzoid-test/doctor")
    monkeypatch.setenv("HUBZOID_TEST_RUNTIME", "1")
    opened, asked = [], []
    real = runtime.complete_once
    monkeypatch.setattr(runtime, "complete_once", lambda *a, **k: asked.append(k.get("record")) or real(*a, **k))
    monkeypatch.setattr(budgets, "call", lambda *a, **k: opened.append("budget") or pytest.fail("budget"))
    monkeypatch.setattr(usage, "record", lambda *a, **k: opened.append("usage"))
    check = doc._model_answers(hub)
    assert check.status == "ok" and asked == [False] and opened == []


@pytest.mark.real_logins
def test_one_codex_login_answers_every_row_of_a_run(hub, monkeypatch):
    from hubzoid import factory_codex
    from hubzoid.logins import Login

    monkeypatch.setenv("MODEL", "codex-local")
    asked = []
    monkeypatch.setattr(factory_codex, "codex_login", lambda: asked.append(1) or Login(
        "codex-local", False, version="0.190.0", problem="login_unknown", fix="hubzoid doctor",
        detail="Codex 0.190.0 gave no clear answer to `codex login status`."))
    checks = _by_id(doc.run(hub))
    assert len(asked) == 1
    rows = [c for c in checks.values() if c.id in ("runtime.codex_login", "model.credentials")]
    assert rows and all(c.status == "warn" for c in rows)        # as the admin report: not known to be broken


@pytest.mark.parametrize("case, says", [
    ("remote", "AgentCore runner"),
    ("backup", "backup Claude sign-ins"),
])
def test_the_test_question_is_skipped_where_it_would_test_the_wrong_thing(hub, monkeypatch, case, says):
    from hubzoid import runtime

    monkeypatch.setattr(runtime, "reply_check", lambda hub_dir, **kw: pytest.fail("asked"))
    if case == "remote":
        monkeypatch.setattr(runtime, "remote_enabled", lambda hub_dir: True)
    else:
        monkeypatch.setenv("MODEL", "claude-local")
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_SECONDARY", "x")  # gitleaks:allow
    check = doc._model_answers(hub)
    assert check.status == "info" and says in check.summary


def test_json_stays_clean_when_the_test_call_prints(hub, monkeypatch):
    """LiteLLM can print a provider's error on stdout; `--json` still parses."""
    from hubzoid import runtime

    def noisy(hub_dir, **kw):
        print("Give Feedback / Get Help: https://github.com/BerriAI/litellm/issues/new")
        return False, "refused"

    monkeypatch.setattr(runtime, "reply_check", noisy)
    r = CliRunner().invoke(cli.app, ["doctor", str(hub), "--json", "--model-call"])
    checks = {c["id"]: c for c in json.loads(r.stdout)["checks"]}
    assert checks["model.answers"]["status"] == "fail"


@pytest.mark.parametrize("method, fix", [("subscription", "claude auth login"), ("api_key", "ANTHROPIC_API_KEY")])
def test_a_claude_that_does_not_answer_names_its_login_or_key(hub, monkeypatch, method, fix):
    from hubzoid import factory_claude, runtime
    from hubzoid.logins import Login

    monkeypatch.setenv("MODEL", "claude-local")
    monkeypatch.setattr(factory_claude, "claude_login", lambda: Login("claude-local", True, method))
    monkeypatch.setattr(runtime, "reply_check", lambda hub_dir, **kw: (False, "OAuth token has expired"))
    check = doc._model_answers(hub)
    assert check.status == "fail" and "OAuth token has expired" in check.summary and fix in check.fix


def test_the_doctor_command_asks_the_model_unless_told_not_to(hub, monkeypatch):
    """A person running doctor gets the test question; a script or monitor
    (--json) asks it only with --model-call, so polling costs nothing."""
    from hubzoid import runtime

    calls = []
    monkeypatch.setattr(runtime, "reply_check", lambda hub_dir, **kw: calls.append(1) or (False, "refused"))
    r = CliRunner().invoke(cli.app, ["doctor", str(hub)])
    assert r.exit_code == 1 and "did not answer a test question: refused" in r.output and calls == [1]
    r = CliRunner().invoke(cli.app, ["doctor", str(hub), "--no-model-call"])
    assert "model.answers" not in r.output and calls == [1]
    r = CliRunner().invoke(cli.app, ["doctor", str(hub), "--json"])
    assert "model.answers" not in r.output and calls == [1]
    r = CliRunner().invoke(cli.app, ["doctor", str(hub), "--json", "--model-call"])
    checks = {c["id"]: c for c in json.loads(r.output)["checks"]}
    assert checks["model.answers"]["status"] == "fail" and calls == [1, 1]


def test_a_codex_hubzoid_refuses_or_could_not_check_names_why(hub, monkeypatch):
    from hubzoid import factory_codex, runtime
    from hubzoid.codex_check import _refused_text, _unchecked_text
    from hubzoid.logins import Login

    class CodexRuntime:
        name = "codex-local"

    monkeypatch.setattr(runtime, "build", lambda hub_dir: CodexRuntime())
    fix = "npm install -g @openai/codex@0.180.0"
    refused = _refused_text("0.190.0", ["web_search"]) + f" Install a version Hubzoid has tested ({fix})."
    monkeypatch.setattr(factory_codex, "codex_login", lambda: Login(
        "codex-local", True, version="0.190.0", problem="codex_refused", fix=fix, detail=refused))
    check = _by_id(doc._hub_checks(hub))["runtime.codex_login"]
    assert check.status == "fail" and "offers the model tools of its own (web_search)" in check.summary
    assert check.summary.count(fix) == 1

    unchecked = _unchecked_text("0.190.0", "the check did not finish in time")
    monkeypatch.setattr(factory_codex, "codex_login", lambda: Login(
        "codex-local", True, version="0.190.0", problem="codex_unchecked", fix="hubzoid doctor", detail=unchecked))
    check = _by_id(doc._hub_checks(hub))["runtime.codex_login"]
    assert check.status == "warn" and "couldn't check Codex 0.190.0" in check.summary


def test_schema_backup_and_schedule_checks(hub, tmp_path):
    from hubzoid import backup as bk
    from hubzoid.access import store_for

    (hub / "schedule").mkdir()
    (hub / "schedule" / "daily.md").write_text('---\nschedule: "0 3 * * *"\nrun: "true"\n---\n\nx\n')
    gs = store_for(hub)  # creates and upgrades the operational store
    c = _by_id(doc.run(hub))
    assert c["db.operational"].status == "ok"
    assert c["backup.age"].status == "warn"
    assert c["scheduler.health"].status == "ok"

    gs.set_workflow_paused("hub", "md:daily", True, actor="test")
    assert _by_id(doc.run(hub))["scheduler.health"].detail["paused"] == ["md:daily"]

    bk.backup(hub, tmp_path / "b.tar.gz", wait=0)
    c = _by_id(doc.run(hub))["backup.age"]
    assert c.status == "ok" and c.detail["path"] == str(tmp_path / "b.tar.gz")

    gs.set_metadata("backup:last", {"at": time.time() - 30 * 86400, "path": "old"})
    assert _by_id(doc.run(hub))["backup.age"].status == "warn"


def test_unknown_schema_revision_fails(hub):
    """A newer Hubzoid's schema that it did not say this version can use."""
    from sqlalchemy import text

    from hubzoid.access import store_for

    gs = store_for(hub)
    with gs._engine.begin() as c:
        c.execute(text("UPDATE hz_alembic_operational SET version_num='op_9999'"))
        c.execute(text("DELETE FROM hz_alembic_operational_compat"))
    c = _by_id(doc.run(hub))["db.operational"]
    assert c.status == "fail" and "newer" in c.summary


def test_two_heads_one_of_them_unknown_fails(hub):
    from sqlalchemy import text

    from hubzoid.access import store_for

    gs = store_for(hub)
    with gs._engine.begin() as c:
        c.execute(text("INSERT INTO hz_alembic_operational (version_num) VALUES ('op_9999')"))
    c = _by_id(doc.run(hub))["db.operational"]
    assert c.status == "fail"


def test_a_newer_schema_this_version_keeps_working_on_is_ok(hub):
    """Mid rolling upgrade: a newer Hubzoid migrated the database and recorded
    that this version still works on it."""
    from sqlalchemy import text

    from hubzoid.access import store_for

    gs = store_for(hub)
    with gs._engine.begin() as c:
        c.execute(text("UPDATE hz_alembic_operational SET version_num='op_9999'"))
        c.execute(text("UPDATE hz_alembic_operational_compat SET database_head='op_9999', oldest_head='op_0102'"))
    c = _by_id(doc.run(hub))["db.operational"]
    assert c.status == "ok" and "newer than this Hubzoid" in c.summary


def test_json_output_and_exit_code(hub, monkeypatch):
    monkeypatch.setenv("BRIDGE_API_KEYS", "dev")
    r = CliRunner().invoke(cli.app, ["doctor", str(hub), "--json"])
    assert r.exit_code == 1  # the bridge key is the public 'dev'
    body = json.loads(r.output)
    assert body["format"] == 1 and body["ok"] is False
    assert {"id", "status", "summary", "detail"} <= set(body["checks"][0])

    monkeypatch.setenv("BRIDGE_API_KEYS", "a-properly-long-random-key")
    r = CliRunner().invoke(cli.app, ["doctor", str(hub), "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["ok"] is True

    r = CliRunner().invoke(cli.app, ["doctor", str(hub / "missing"), "--json"])
    assert r.exit_code == 2 and json.loads(r.output)["checks"][0]["id"] == "hub.dir"


def test_old_sqlite_on_python_312_is_a_failure(hub, monkeypatch):
    """DBOS needs unixepoch('subsec') (SQLite 3.42) on Python 3.12; Debian 12's
    Python links SQLite 3.40, where the engine silently fails to start."""
    import sqlite3
    import sys

    from hubzoid.workflows import runtime

    monkeypatch.setattr(sys, "version_info", (3, 12, 3, "final", 0))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.40.1")
    c = _by_id(doc.run(hub))["deps.sqlite"]
    assert c.status == "fail" and "3.42" in c.summary
    assert not runtime._INITED
    with pytest.raises(RuntimeError, match="needs SQLite 3.42"):
        runtime.init(hub)                        # refused before DBOS is touched
    assert not runtime._INITED
    assert runtime.sqlite_problem("postgresql+psycopg://h/db") is None
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.46.1")
    assert runtime.sqlite_problem("sqlite:///x") is None


def test_deprecated_management_flag_warns(hub, monkeypatch):
    monkeypatch.delenv("HUBZOID_MANAGEMENT_TOOLS", raising=False)
    assert "tools.legacy_management_flag" not in _by_id(doc.run(hub))
    monkeypatch.setenv("HUBZOID_MANAGEMENT_TOOLS", "false")  # still a switch, not a warning
    assert "tools.legacy_management_flag" not in _by_id(doc.run(hub))
    monkeypatch.setenv("HUBZOID_MANAGEMENT_TOOLS", "true")
    check = _by_id(doc.run(hub))["tools.legacy_management_flag"]
    assert check.status == "warn" and "access_tools" in check.summary


def _write_key(state):
    state.mkdir(parents=True, exist_ok=True)
    (state / "bridge.key").write_text("hzb_" + "a" * 32)


def _key_row(hub):
    return _by_id(doc._auth(hub))["auth.bridge_keys"]


def test_doctor_accepts_the_key_hubzoid_run_made(hub):
    _write_key(datadir.state(hub))
    assert _key_row(hub).status == "ok"


def test_before_the_first_run_doctor_says_a_key_will_be_made(hub):
    row = _key_row(hub)
    assert row.status == "info" and "hubzoid run" in row.summary
    assert not (datadir.state(hub) / "bridge.key").exists()


def test_a_dev_key_still_fails_with_a_key_file(hub, monkeypatch):
    monkeypatch.setenv("BRIDGE_API_KEYS", "dev")
    _write_key(datadir.state(hub))
    assert _key_row(hub).status == "fail"


def test_doctor_finds_a_deployments_key(tmp_path, monkeypatch):
    from hubzoid import deployfile

    monkeypatch.delenv("BRIDGE_API_KEYS", raising=False)
    monkeypatch.delenv("HUBZOID_DATA_DIR", raising=False)
    (tmp_path / "ops").mkdir()
    (tmp_path / "ops" / "AGENTS.md").write_text("---\nname: ops\ndescription: d\n---\nbody")
    (tmp_path / "hubzoid.yaml").write_text("version: 1\nhubs:\n  - ops\n")
    _write_key(cli._deployment_state_dir(deployfile.load(tmp_path / "hubzoid.yaml")))
    assert _key_row(tmp_path / "ops").status == "ok"


def test_doctor_says_who_may_use_the_agent(hub, monkeypatch):
    from hubzoid.access import store_for

    gs = store_for(hub)
    check = _by_id(doc.run(hub))["access.who"]
    assert check.status == "info" and "owner" in check.summary and "hubzoid run" in check.summary
    monkeypatch.setenv("HUBZOID_AUTH", "true")
    check = _by_id(doc.run(hub))["access.who"]
    assert check.status == "warn" and "Nobody may use hub" in check.summary
    monkeypatch.delenv("HUBZOID_AUTH")
    gs.provision_owner("owner@example.org", "hub")
    check = _by_id(doc.run(hub))["access.who"]
    assert check.status == "info" and "owner@example.org" in check.summary
    gs.grant("ann@example.org", "hub", "use_hub", actor="t")
    assert _by_id(doc.run(hub))["access.who"].summary == "2 people may use hub"
    monkeypatch.setenv("MCP_ACCESS_GROUP", "sales")
    assert _by_id(doc.run(hub))["mcp.access_group"].status == "warn"


def test_connector_files_that_do_not_load_are_named(hub):
    """A connector file the loader leaves out (a hyphen in its name, a bad .yml)
    used to leave doctor green while the connector was simply missing."""
    folder = hub / "connectors"
    folder.mkdir()
    good = "name: Jira\nurl: https://jira-mcp.example.org/mcp\nsign_in: none\n"
    (folder / "jira-cloud.yaml").write_text(good)
    (folder / "helpdesk.yml").write_text("name: Desk\nurl: ftp://nope\n")
    (folder / "tickets.yaml").write_text(good)
    check = _by_id(doc._hub_checks(hub))["connectors.files"]
    assert check.status == "warn" and "2 connector file(s)" in check.summary
    joined = " ".join(check.detail)
    assert "jira-cloud.yaml" in joined and "jira_cloud.yaml" in joined and "helpdesk.yml" in joined


def test_the_network_opt_in_with_a_public_url_warns(hub, monkeypatch):
    """With HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK a tunnel visitor is the owner again: say so."""
    monkeypatch.setenv("HUBZOID_PUBLIC_URL", "https://hub.ngrok-free.app")
    assert doc._local_mode_guard(auth_on=False).status == "warn"
    monkeypatch.setenv("HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK", "true")
    check = doc._local_mode_guard(auth_on=False)
    assert check.status == "warn" and "act as the hub's owner" in check.summary


def test_the_gateway_public_url_flag_counts_for_the_start_warning(monkeypatch, capsys):
    for k in ("HUBZOID_PUBLIC_URL", "HUBZOID_ALLOWED_ORIGINS", "HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK"):
        monkeypatch.delenv(k, raising=False)
    cli._note_public_url_in_local_mode(False, "https://hub.example")
    assert "https://hub.example" in " ".join(capsys.readouterr().out.split())


def test_a_public_url_recorded_by_the_gateway_counts(hub, monkeypatch):
    """`hubzoid gateway --public-url` records the address in the deployment, not the env."""
    from hubzoid import deployment

    monkeypatch.setattr(deployment, "read", lambda hub_dir, *a, **k: {"public_url": "https://gw.example.org"})
    check = doc._local_mode_guard(auth_on=False, hub=hub)
    assert check.status == "warn" and "https://gw.example.org" in check.summary
    assert doc._local_mode_guard(auth_on=False).status == "ok"


def test_a_folder_that_is_not_a_hub_names_the_hub_and_says_why(hub, tmp_path, monkeypatch):
    """The first-run trap: doctor run where the hub is not (the folder init
    made the hub in, or a clone). One failure with the next step, exit 2,
    and a usage count that says so, instead of a list of follow-on failures."""
    monkeypatch.chdir(tmp_path)
    cli._TELEMETRY_EXTRA.clear()
    r = CliRunner().invoke(cli.app, ["doctor", "--json"])
    assert r.exit_code == 2, r.output
    body = json.loads(r.output)
    assert [c["id"] for c in body["checks"]] == ["hub.agents_md"]
    assert "`hubzoid doctor hub`" in body["checks"][0]["fix"]
    assert cli._TELEMETRY_EXTRA == {"error_type": "not_a_hub", "failed_checks": ["hub.agents_md"]}

    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.chdir(empty)
    r = CliRunner().invoke(cli.app, ["doctor"])
    assert r.exit_code == 2 and "hubzoid init my-hub" in r.output
    inside = hub / "knowledge"
    inside.mkdir()
    check = doc.not_a_hub(inside)
    assert str(hub) in check.fix                      # the hub it sits in
    cli._TELEMETRY_EXTRA.clear()


def test_an_unreadable_folder_nearby_does_not_stop_the_search(hub, tmp_path, monkeypatch):
    """Another user's folder that can be listed but not entered: skip it and
    still name the hub, instead of raising out of doctor."""
    locked = tmp_path / "locked"
    locked.mkdir()
    real_is_file = type(tmp_path).is_file

    def is_file(self):
        if self.parent == locked:
            raise PermissionError(13, "Permission denied", str(self))
        return real_is_file(self)

    monkeypatch.setattr(type(tmp_path), "is_file", is_file)
    assert doc.hubs_near(tmp_path) == [hub]


def test_failed_checks_name_the_fix_and_the_count_says_which(hub, monkeypatch):
    cli._TELEMETRY_EXTRA.clear()
    monkeypatch.setenv("MODEL", "gemini/gemini-2.5-flash")
    for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    r = CliRunner().invoke(cli.app, ["doctor", str(hub)])
    assert r.exit_code == 1
    assert "missing GEMINI_API_KEY (or GOOGLE_API_KEY)" in r.output and "Fix: Add GEMINI_API_KEY" in r.output
    assert cli._TELEMETRY_EXTRA == {"error_type": "checks_failed", "failed_checks": ["model.credentials"]}
    cli._TELEMETRY_EXTRA.clear()


def test_model_checks_for_local_and_unknown_providers(hub, monkeypatch, capsys):
    monkeypatch.delenv("OLLAMA_API_BASE", raising=False)
    monkeypatch.setenv("MODEL", "ollama_chat/llama3.1")
    assert doc._model(hub).status == "ok"             # Ollama needs no key or address
    monkeypatch.setenv("MODEL", "nosuchprovider/model")
    check = doc._model(hub)
    assert check.status == "fail" and "provider-prefixed" in check.fix
    assert capsys.readouterr().out == ""              # LiteLLM's banner never reaches `--json` stdout
    monkeypatch.setenv("MODEL", "codex-local")
    # The Codex login, the same row as runtime.codex_login, never a LiteLLM key.
    assert doc._model(hub) == doc._codex_model("codex-local")
