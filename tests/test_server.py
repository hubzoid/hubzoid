"""Bridge tests using FastAPI TestClient. No real LLM calls (we mock the runtime)."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

FIXTURES = Path(__file__).parent / "fixtures"
MINIMAL = FIXTURES / "minimal_hub"


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.setenv("HUBZOID_OPERATIONAL_DB", f"sqlite:///{tmp_path / 'ops.db'}")
    monkeypatch.setenv("HUBZOID_HUB_DIR", str(MINIMAL))
    monkeypatch.setenv("MODEL", "openrouter/anthropic/claude-haiku-4.5")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-used")
    monkeypatch.setenv("BRIDGE_API_KEYS", "dev,alt")
    monkeypatch.setenv("MODEL_LABEL", "testbot-label")
    yield


@pytest.fixture
def client():
    from hubzoid.server import build_app
    return TestClient(build_app())


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["agent"] == "testbot"
    assert body["model"] == "testbot-label"


def test_readyz_checks_the_database_and_schema(client, monkeypatch):
    r = client.get("/readyz")
    assert r.status_code == 200
    assert r.json()["database"] == "ok" and r.json()["schema"] == "ok"
    from hubzoid import db

    def down(*a, **k):
        raise OSError("database down")

    monkeypatch.setattr(db, "operational_engine", down)
    r = client.get("/readyz")
    assert r.status_code == 503 and r.json()["database"] == "unreachable"
    assert client.get("/healthz").status_code == 200  # liveness does not depend on the database


@pytest.mark.parametrize("state,ready", [("current", True), ("newer", True),
                                         ("behind", False), ("incompatible", False)])
def test_readyz_is_ready_on_a_newer_compatible_schema_only(client, monkeypatch, state, ready):
    """An older bridge stays in rotation on a database a newer Hubzoid migrated
    and says it keeps working with; a database that is behind is not ready."""
    from hubzoid import migrations

    monkeypatch.setattr(migrations, "state", lambda engine, store: state)
    r = client.get("/readyz")
    assert r.status_code == (200 if ready else 503)
    assert r.json()["schema"] == ("ok" if state == "current" else state)
    assert r.json()["status"] == ("ok" if ready else "not_ready")


@pytest.mark.parametrize("operational,hub,shown,ready", [
    ("current", "behind", "behind", False), ("newer", "incompatible", "incompatible", False),
    ("behind", "newer", "behind", False), ("newer", "current", "newer", True)])
def test_readyz_reports_the_worse_of_its_two_stores(client, monkeypatch, operational, hub, shown, ready):
    from hubzoid import migrations

    monkeypatch.setattr(migrations, "state", lambda engine, store: operational if store == "operational" else hub)
    r = client.get("/readyz")
    assert r.json()["schema"] == shown and r.status_code == (200 if ready else 503)


def test_models_requires_auth(client):
    assert client.get("/v1/models").status_code == 401


def test_models_returns_label(client):
    r = client.get("/v1/models", headers={"Authorization": "Bearer dev"})
    assert r.status_code == 200
    body = r.json()
    assert body["data"][0]["id"] == "testbot-label"
    assert body["data"][0]["name"] == "testbot"


def test_chat_empty_messages_400(client):
    r = client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer dev"},
        json={"messages": []},
    )
    assert r.status_code == 400


def test_chat_blocking_returns_assistant_message(client):
    """Patch the runtime's run() with an async stub that returns 'pong'."""

    async def fake_run(self, _prompt):
        return "pong"

    from tests.access_helpers import caller

    with patch("hubzoid.runtime.OpenAIAgentsRuntime.run", new=fake_run):
        r = client.post(
            "/v1/chat/completions",
            headers=caller(MINIMAL),
            json={"model": "testbot-label", "messages": [{"role": "user", "content": "ping"}]},
        )
    assert r.status_code == 200
    body = r.json()
    assert body["choices"][0]["message"]["content"] == "pong"
    assert body["choices"][0]["finish_reason"] == "stop"
