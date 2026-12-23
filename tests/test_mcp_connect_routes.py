"""GET /api/hubs/<key>/mcp: the address Settings > Assistants shows a person
for connecting an assistant to an agent over MCP, or that MCP is off."""
from __future__ import annotations

import types

import pytest

from hubzoid import mcp_connect_routes as routes
from tests import connectors_fakes as f

APP = "http://127.0.0.1:3599"
URL = "/api/hubs/factory/mcp"
ALICE = {"x-test-user": "alice@example.com"}  # organization administrator
BOB = {"x-test-user": "bob@example.com"}      # may use the agent
CARL = {"x-test-user": "carl@example.com"}    # may not


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    f.clean_env(monkeypatch)


@pytest.fixture
def hub(tmp_path, monkeypatch):
    h = f.make_hub(tmp_path, "factory")
    f.accounts(monkeypatch, h, {"alice@example.com": ("u-a", "admin"), "bob@example.com": ("u-b", "user"),
                                "carl@example.com": ("u-c", "user")})
    from hubzoid.access import store_for

    gs = store_for(h)
    gs.bootstrap(["alice@example.com"])
    gs.grant("bob@example.com", "factory", "use_hub", actor="test")
    gs.grant("alice@example.com", "factory", "use_hub", actor="test")
    return h


def client(hub, *, on=True, url="https://hub.example.com/b/factory/mcp"):
    from fastapi import FastAPI

    app = FastAPI()
    routes.mount(app, hub, settings=types.SimpleNamespace(mcp_server=on, mcp_public_url=url if on else ""))
    return f.client_for(app, APP)


def test_someone_who_may_use_the_agent_gets_its_real_address(hub):
    r = client(hub).get(URL, headers=BOB)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert r.json() == {"enabled": True, "url": "https://hub.example.com/b/factory/mcp", "name": "factory",
                        "remote": True, "manage": False,
                        "connections": "https://hub.example.com/b/factory/mcp/oauth/connections"}
    assert client(hub).get(URL, headers=ALICE).json()["manage"] is True


def test_off_shows_no_address_and_says_who_can_turn_it_on(hub):
    tc = client(hub, on=False)
    bob, alice = tc.get(URL, headers=BOB).json(), tc.get(URL, headers=ALICE).json()
    assert bob == {"enabled": False, "name": "factory", "manage": False}
    assert alice["enabled"] is False and alice["manage"] is True and "url" not in alice
    # MCP_SERVER=true without a usable address serves nothing, so nothing is shown.
    for bad in ("", "http://hub.example.com/b/factory/mcp", "https://hub.example.com/b/factory"):
        assert client(hub, url=bad).get(URL, headers=BOB).json()["enabled"] is False


def test_the_address_is_the_one_its_tokens_name(hub):
    body = client(hub, url="https://Hub.Example.COM/b/factory/mcp").get(URL, headers=BOB).json()
    assert body["url"] == "https://hub.example.com/b/factory/mcp"
    local = client(hub, url="http://127.0.0.1:3080/mcp").get(URL, headers=BOB).json()
    assert local["url"] == "http://127.0.0.1:3080/mcp" and local["remote"] is False


def test_only_people_mcp_sign_in_would_let_in(hub):
    tc = client(hub)
    assert tc.get(URL).status_code == 401
    assert tc.get(URL, headers=CARL).json()["detail"]["code"] == "not_found"
    assert tc.get(URL.replace("factory", "other"), headers=BOB).json()["detail"]["code"] == "hub_not_found"
    from hubzoid.access import store_for

    store_for(hub).suspend("bob@example.com", actor="test")  # a blocked account, as MCP refuses it
    assert tc.get(URL, headers=BOB).json()["detail"]["code"] == "not_found"


def test_an_address_on_this_computer_is_not_remote():
    assert routes.is_remote("https://hub.example.com/mcp")
    for url in ("http://127.0.0.1:3080/mcp", "https://localhost/mcp", "http://hub.example.com/mcp", "nonsense"):
        assert not routes.is_remote(url)


def test_the_server_name_is_safe_to_paste(hub):
    (hub / "AGENTS.md").write_text("---\nname: Sales Hub (EU)\n---\nHelp.\n")
    assert routes.server_name(hub) == "sales-hub-eu"
    (hub / "AGENTS.md").write_text("---\nname: agent\n---\nHelp.\n")
    assert routes.server_name(hub) == "factory"
    (hub / "AGENTS.md").write_text("---\nname: ops_bot\n---\nHelp.\n")
    assert routes.server_name(hub) == "ops-bot"


def test_hubzoid_run_prints_the_same_name(hub):
    from hubzoid import cli

    (hub / "AGENTS.md").write_text("---\nname: Sales Hub (EU)\n---\nHelp.\n")
    assert cli._mcp_client_name(hub) == routes.server_name(hub) == "sales-hub-eu"
