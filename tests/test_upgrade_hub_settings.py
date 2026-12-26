"""`hubzoid upgrade` works from the hub's own settings, not only this shell's.

A hub often sets its data folder (HUBZOID_DATA_DIR) and its deployment key
(HUBZOID_SECRET_KEY) only in its .env. Then:

* a running hub must still stop the upgrade, wherever its lock is;
* connector secrets and typed keys are decrypted with the hub's key, and a
  value that can't be decrypted stops the upgrade before anything is written
  or marked done (op_0080 would otherwise drop it).
"""
from __future__ import annotations

import fcntl
import os
import time

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, inspect, text
from typer.testing import CliRunner

from hubzoid import cli, migrations, secretbox
from tests._alembic import migrate_to

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the supervisor lock is flock")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for key in ("DATABASE_URL", "HUBZOID_OPERATIONAL_DB", "HUBZOID_DEPLOYMENT_FILE", "HUBZOID_DATA_DIR",
                "HUBZOID_DEPLOYMENT", "HUBZOID_SECRET_KEY", "HUBZOID_REQUIRE_SECRET_KEY", "AWS_SECRET_NAME"):
        monkeypatch.delenv(key, raising=False)
    secretbox.reset_cache()
    yield
    secretbox.reset_cache()


def _hub(tmp_path, env_lines: list[str]):
    hub = tmp_path / "ops"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("---\nname: Ops\n---\nbody")
    (hub / ".env").write_text("".join(f"{line}\n" for line in env_lines))
    return hub


def _store(path, *, connector_secret: str | None = None, typed: str | None = None, env=None, hub=None):
    """A 2.0 development database with a Settings connector and a typed key,
    encrypted with the key `env` names."""
    path.parent.mkdir(parents=True, exist_ok=True)
    eng = create_engine(f"sqlite:///{path}")
    migrate_to(eng, "op_0071")
    now = time.time()
    with eng.begin() as c:
        if connector_secret is not None:
            c.execute(text(
                "INSERT INTO hz_connectors (id, name, url, auth_type, enabled, created_at, updated_at, "
                "created_by, client_id, scopes, client_secret_enc, shared_secret_enc, tool_allowlist, "
                "shared_header) VALUES ('mail', 'Mail', 'https://mail.example.com/mcp', 'oauth', 1, :t, :t, "
                "'admin', 'cid-1', 'read', :cs, NULL, NULL, NULL)"),
                {"t": now, "cs": secretbox.encrypt(hub, connector_secret, env)})
        if typed is not None:
            c.execute(text(
                "INSERT INTO hz_secrets (scope, target, name, restricted, value_enc, destination, revision, "
                "created_by, created_at, updated_by, updated_at) VALUES ('hub', 'ops', 'OPENAI_API_KEY', 0, "
                ":v, NULL, 1, 'admin', :t, 'admin', :t)"),
                {"v": secretbox.encrypt(hub, typed, env), "t": now})
    return eng


def _hold_lock(state):
    state.mkdir(parents=True, exist_ok=True)
    fh = open(state / "supervisor.lock", "a+")
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fh


# -- a running hub stops the upgrade --------------------------------------------------

def test_a_running_hub_with_its_data_folder_only_in_env_stops_the_upgrade(tmp_path):
    data = tmp_path / "data"
    hub = _hub(tmp_path, [f"HUBZOID_DATA_DIR={data}", f"HUBZOID_SECRET_KEY={Fernet.generate_key().decode()}"])
    (hub / "hubzoid.yaml").write_text("version: 1\nhubs:\n  - .\n")
    eng = _store(data / ".hubzoid" / "hub.db")
    held = _hold_lock(data / ".hubzoid")           # what `hubzoid run` holds while the hub runs
    try:
        result = CliRunner().invoke(cli.app, ["upgrade", str(hub)])
    finally:
        held.close()
    assert result.exit_code == 2, result.output
    assert "is running" in " ".join(result.output.split())
    assert migrations.current(eng, "operational") == "op_0071"     # untouched
    assert not (hub / ".hubzoid").exists()                         # and no state of its own made

    done = CliRunner().invoke(cli.app, ["upgrade", str(hub)])      # stopped: it goes ahead
    assert done.exit_code == 0, done.output
    assert migrations.current(eng, "operational") == migrations.head("operational")


def test_a_hub_of_a_deployment_run_on_its_own_stops_the_upgrade(tmp_path):
    root = tmp_path / "deploy"
    root.mkdir()
    hub = root / "sales"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("---\nname: Sales\n---\nbody")
    data = tmp_path / "sales-data"
    (hub / ".env").write_text(f"HUBZOID_DATA_DIR={data}\n")
    (root / "hubzoid.yaml").write_text("version: 1\nhubs:\n  - sales\n")
    held = _hold_lock(data / ".hubzoid")           # `hubzoid run sales`
    try:
        result = CliRunner().invoke(cli.app, ["upgrade", str(root)])
    finally:
        held.close()
    assert result.exit_code == 2, result.output
    assert "is running" in " ".join(result.output.split())


def test_a_running_gateway_stops_the_upgrade_of_one_of_its_hubs(tmp_path):
    """The hub's state folder holds only a pointer to the gateway's manifest;
    the gateway's lock is in the manifest's folder, with the database."""
    import json

    hub = _hub(tmp_path, [f"HUBZOID_SECRET_KEY={Fernet.generate_key().decode()}"])
    gateway = tmp_path / "gateway"
    gateway.mkdir()
    eng = _store(gateway / "operational.db")
    (gateway / "deployment.json").write_text(json.dumps({
        "version": 1, "operational_url": f"sqlite:///{gateway / 'operational.db'}",
        "hubs": [{"key": "ops", "path": str(hub)}]}))
    (hub / ".hubzoid").mkdir()
    (hub / ".hubzoid" / "deployment.json").write_text(json.dumps({"manifest": str(gateway / "deployment.json")}))
    held = _hold_lock(gateway)                      # the running gateway
    try:
        result = CliRunner().invoke(cli.app, ["upgrade", str(hub)])
    finally:
        held.close()
    assert result.exit_code == 2, result.output
    assert "is running" in " ".join(result.output.split())
    assert migrations.current(eng, "operational") == "op_0071"     # untouched


# -- secrets are read with the hub's own key ---------------------------------------------

def test_connector_secrets_and_typed_keys_use_the_key_in_the_hubs_env(tmp_path):
    key = Fernet.generate_key().decode()
    hub = _hub(tmp_path, [f"HUBZOID_SECRET_KEY={key}"])
    env = {"HUBZOID_SECRET_KEY": key}
    _store(hub / ".hubzoid" / "hub.db", connector_secret="client-secret-xyz", typed="sk-typed", env=env, hub=hub)

    result = CliRunner().invoke(cli.app, ["upgrade", str(hub)])
    assert result.exit_code == 0, result.output
    written = (hub / ".env").read_text()
    assert "HZ_CONNECTOR_MAIL_CLIENT_SECRET=client-secret-xyz" in written
    assert "OPENAI_API_KEY=sk-typed" in written
    assert not (hub / ".hubzoid" / "secret.key").exists()          # no new key made beside it
    assert "client-secret-xyz" not in result.output and "sk-typed" not in result.output


def test_the_key_file_in_the_data_folder_named_only_in_env_is_used(tmp_path):
    data = tmp_path / "data"
    hub = _hub(tmp_path, [f"HUBZOID_DATA_DIR={data}"])
    env = {"HUBZOID_DATA_DIR": str(data)}
    _store(data / ".hubzoid" / "hub.db", connector_secret="client-secret-xyz", env=env, hub=hub)
    assert (data / ".hubzoid" / "secret.key").is_file()

    result = CliRunner().invoke(cli.app, ["upgrade", str(hub)])
    assert result.exit_code == 0, result.output
    assert "HZ_CONNECTOR_MAIL_CLIENT_SECRET=client-secret-xyz" in (hub / ".env").read_text()
    assert not (hub / ".hubzoid" / "secret.key").exists()


@pytest.mark.parametrize("args", [[], ["--dry-run"]])
def test_a_secret_the_key_cannot_read_stops_the_upgrade_before_anything_changes(tmp_path, args):
    hub = _hub(tmp_path, [f"HUBZOID_SECRET_KEY={Fernet.generate_key().decode()}"])   # not the one used
    other = {"HUBZOID_SECRET_KEY": Fernet.generate_key().decode()}
    eng = _store(hub / ".hubzoid" / "hub.db", connector_secret="client-secret-xyz", typed="sk-typed",
                 env=other, hub=hub)
    env_before = (hub / ".env").read_text()

    result = CliRunner().invoke(cli.app, ["upgrade", str(hub), *args])
    said = " ".join(result.output.split())
    assert result.exit_code == 1, result.output
    assert "can't decrypt 2 stored secret(s)" in said
    assert "connector mail client_secret" in said and "OPENAI_API_KEY" in said
    assert "client-secret-xyz" not in said and "sk-typed" not in said
    assert (hub / ".env").read_text() == env_before
    assert not (hub / "hubzoid.yaml").exists() and not (hub / "connectors").exists()
    with eng.connect() as c:
        assert "hz_connectors" in inspect(eng).get_table_names()
        assert c.execute(text("SELECT count(*) FROM hz_meta WHERE k = 'one_home_export'")).scalar_one() == 0


def test_no_key_anywhere_stops_the_upgrade_and_makes_no_key(tmp_path):
    hub = _hub(tmp_path, [])
    _store(hub / ".hubzoid" / "hub.db", connector_secret="client-secret-xyz",
           env={"HUBZOID_SECRET_KEY": Fernet.generate_key().decode()}, hub=hub)

    result = CliRunner().invoke(cli.app, ["upgrade", str(hub)])
    assert result.exit_code == 1, result.output
    assert "can't decrypt 1 stored secret(s)" in " ".join(result.output.split())
    assert not (hub / ".hubzoid" / "secret.key").exists()
