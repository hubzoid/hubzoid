"""The 1.x channel settings (WHATSAPP_*, TELEGRAM_*, WEBHOOK_INBOUND_*,
SLACK_*) may live in a hub's secret instead of its `.env`: the hub's own
process reads them layered, and the edge forwards /webhooks/<hub> to a hub
that names its inbound address, without ever reading that hub's secret."""
from __future__ import annotations

from functools import partial
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from hubzoid import cli, gateway, settings
from tests._fake_secrets import clean_process_env, install

# Shapes only: nothing here is a real credential.
WHATSAPP = {"WHATSAPP_VERIFY_TOKEN": "verify-test", "WHATSAPP_APP_SECRET": "app-test",  # gitleaks:allow
            "WHATSAPP_TOKEN": "token-test", "WHATSAPP_PHONE_NUMBER_ID": "100"}
UPSTREAMS = ("HUBZOID_BRIDGE_UPSTREAM=http://support.hubzoid.local:8000\n"
             "HUBZOID_INBOUND_UPSTREAM=http://support.hubzoid.local:8100\n")


@pytest.fixture(autouse=True)
def _clean():
    with clean_process_env(AWS_REGION="eu-west-1"):
        yield


def _hub(tmp_path, env: str) -> Path:
    hub = tmp_path / "support"
    (hub / "channels").mkdir(parents=True)
    (hub / "AGENTS.md").write_text("---\nname: support\n---\nHelp.\n")
    (hub / ".env").write_text(env)
    (hub / "channels" / "whatsapp.yaml").write_text(
        "version: 1\nid: whatsapp\nprovider: whatsapp_inbound\nenabled: true\n")
    return hub


def _webhook_routes(hub) -> list[dict]:
    # As the gateway plans: files only, never a hub's secret.
    gp = gateway.plan([hub], load=partial(settings.load, secrets=False), is_free=lambda p: True)
    return [r for r in gp.edge_routes() if r["prefix"] == "/webhooks/support"]


def test_the_edge_forwards_webhooks_to_a_named_inbound_address_without_the_keys(tmp_path, monkeypatch):
    fake = install(monkeypatch, {"prod/support": WHATSAPP})
    hub = _hub(tmp_path, "HUBZOID_HUB_SECRET_NAME=prod/support\n" + UPSTREAMS)
    routes = _webhook_routes(hub)
    assert [r["upstream"] for r in routes] == ["http://support.hubzoid.local:8100"]
    assert fake.calls == []   # the edge never asked for the hub's secret


def test_a_hub_with_no_inbound_address_and_no_keys_in_its_env_gets_no_webhook_route(tmp_path, monkeypatch):
    install(monkeypatch, {"prod/support": WHATSAPP})
    hub = _hub(tmp_path, "HUBZOID_HUB_SECRET_NAME=prod/support\n")
    assert _webhook_routes(hub) == []


def test_keys_in_the_env_file_alone_still_work(tmp_path, monkeypatch):
    install(monkeypatch, {})
    hub = _hub(tmp_path, "".join(f"{k}={v}\n" for k, v in WHATSAPP.items()))
    assert len(_webhook_routes(hub)) == 1                 # the gateway's own plan, files only
    specs = cli._channel_specs(hub, {})
    assert [s.env["HUBZOID_INBOUND_SURFACES"] for s in specs] == ["whatsapp"]


def test_the_hub_reads_its_channel_keys_from_its_secret(tmp_path, monkeypatch):
    install(monkeypatch, {"prod/support": WHATSAPP})
    # A line left blank in .env (copied from an example) must not hide the secret's value.
    hub = _hub(tmp_path, "HUBZOID_HUB_SECRET_NAME=prod/support\nWHATSAPP_TOKEN=\n")
    settings.load(hub)   # as `hubzoid run <hub> --behind` does before it starts anything
    started = []
    monkeypatch.setattr(cli, "_migrate_first", lambda url: None)
    monkeypatch.setattr(cli, "_install_shutdown_handlers", lambda: None)
    monkeypatch.setattr(cli, "_restore_shutdown_handlers", lambda previous: None)
    monkeypatch.setattr(cli, "_wait_for_bridge", lambda *a, **k: True)
    monkeypatch.setattr(cli, "_wait_any", lambda procs, **k: None)
    monkeypatch.setattr(cli, "_stop_processes", lambda procs, **k: None)
    monkeypatch.setattr(cli.subprocess, "Popen",
                        lambda cmd, env=None, **k: started.append((list(cmd), dict(env or {}))) or MagicMock())
    with cli.console.capture() as said:
        cli._run_hub_service(hub, ["bridge"], {}, br_port=8000, bridge_host="127.0.0.1")
    inbound = [env for cmd, env in started if "inbound" in cmd]
    assert [env["HUBZOID_INBOUND_SURFACES"] for env in inbound] == ["whatsapp"]
    # No inbound address in .env, so the edge has no route here: the start says so.
    assert "HUBZOID_INBOUND_UPSTREAM" in " ".join(said.get().split())
