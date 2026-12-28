"""The edge's workflow health monitor never reads a hub's secret: its engine
alerts go to what the edge can read itself (its own environment, the hub's
`.env`), and one hub's failure does not stop the check of the others."""
from __future__ import annotations

import asyncio

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import text

from hubzoid import access
from hubzoid.workflows import alerts, events, monitor
from tests._fake_secrets import clean_process_env, install

DENIED = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "GetSecretValue")


class _Store:
    def runtime_health(self, _):
        return {"enabled": True}   # the engine should run, and no owner row says it does


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """A hub whose secrets the edge may not read."""
    hub = tmp_path / "support"
    (hub / "restricted").mkdir(parents=True)
    (hub / ".env").write_text("HUBZOID_HUB_SECRET_NAME=prod/support\n")
    (hub / "restricted" / ".env").write_text("HUBZOID_RESTRICTED_SECRET_NAME=prod/support-restricted\n")
    monkeypatch.setattr(access, "store_for", lambda _: _Store())
    with clean_process_env(AWS_REGION="eu-west-1"):
        yield hub


def _alerts(hub):
    with events._engine(hub).connect() as conn:
        return conn.execute(text("SELECT id,kind,state FROM hz_workflow_alerts ORDER BY created")).all()


def test_engine_alerts_use_the_edges_own_destination_and_no_hub_secret(hub, monkeypatch):
    import httpx

    fake = install(monkeypatch, {"prod/support": DENIED, "prod/support-restricted": DENIED})
    monkeypatch.setenv("HUBZOID_ALERT_URL", "https://alerts.invalid/edge")
    posted = []

    class _Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def post(self, url, **_):
            posted.append(url)
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    assert not monitor.inspect(hub)
    rows = _alerts(hub)
    assert [row.kind for row in rows] == ["engine_stale"]
    asyncio.run(alerts.deliver(hub, rows[0].id))
    assert posted == ["https://alerts.invalid/edge"] and _alerts(hub)[0].state == "sent"
    assert fake.calls == []   # no secret was asked for, so nothing to refuse


def test_no_destination_the_edge_can_read_is_one_line_not_an_error(hub, monkeypatch, caplog):
    fake = install(monkeypatch, {"prod/support": DENIED, "prod/support-restricted": DENIED})
    with caplog.at_level("WARNING", logger=alerts.log.name):
        assert not monitor.inspect(hub)
        assert not monitor.inspect(hub)   # the same outage: nothing more is said
    assert _alerts(hub) == [] and fake.calls == []
    assert [r.getMessage() for r in caplog.records if "no alert was sent" in r.getMessage()] == [
        "The workflow engine of support stopped and no alert was sent: the edge has no alert destination "
        "it can read. Set HUBZOID_ALERT_URL in the edge's environment or the hub's .env (the edge never "
        "reads a hub's secret)."]


def test_a_hub_that_turned_alerts_off_hears_nothing(hub, monkeypatch, caplog):
    install(monkeypatch, {})
    (hub / "workflows").mkdir()
    (hub / "workflows" / "settings.yaml").write_text("alerts:\n  to: []\n")
    with caplog.at_level("WARNING", logger=alerts.log.name):
        assert not monitor.inspect(hub)
    assert _alerts(hub) == [] and not caplog.records


def test_a_hubs_own_alerts_still_read_its_secret_but_not_the_restricted_one(hub, monkeypatch):
    fake = install(monkeypatch, {"prod/support": {"HUBZOID_ALERT_URL": "https://alerts.invalid/hub"},
                                 "prod/support-restricted": DENIED})
    assert alerts.destinations(hub, "check") == [{"webhook": "HUBZOID_ALERT_URL"}]
    assert alerts.destinations(hub, edge=True) == []
    assert fake.names() == ["prod/support"]


def test_one_hubs_failure_does_not_stop_the_check_of_the_others(tmp_path, monkeypatch):
    broken, fine = tmp_path / "broken", tmp_path / "fine"

    def observe(hub_dir):
        if hub_dir == broken:
            raise RuntimeError("planned")
        return True

    monkeypatch.setattr(monitor, "observe", observe)
    monkeypatch.setattr(monitor.Alerts, "transition", lambda self, hub_dir, healthy: None)
    monkeypatch.setattr(monitor.Alerts, "owns", lambda self, hub_dir: True)
    monkeypatch.setattr(alerts, "recover_deliveries", lambda _: None)
    monkeypatch.setattr(monitor, "_due_health_alerts", lambda _: [])
    status: dict = {}

    async def one_pass():
        task = asyncio.create_task(monitor.poll([broken, fine], status))
        for _ in range(500):
            if len(status) == 2:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(one_pass())
    assert status == {str(broken): False, str(fine): True}


def test_reading_a_key_for_the_edge_never_opens_the_restricted_file(tmp_path, monkeypatch):
    """The edge may not be able to read a hub's restricted folder at all."""
    from hubzoid import config_secrets

    hub = tmp_path / "hub"
    (hub / "restricted").mkdir(parents=True)
    (hub / ".env").write_text("HUBZOID_ALERT_URL=https://alerts.example.org/hook\n")
    (hub / "restricted" / ".env").write_text("HUBZOID_RESTRICTED_SECRET_NAME=prod/hub/restricted\n")
    opened = []
    real = config_secrets._read_file
    monkeypatch.setattr(config_secrets, "_read_file", lambda p: (opened.append(p), real(p))[1])
    value, _layer = config_secrets.resolve_key(hub, "HUBZOID_ALERT_URL", env={}, secrets=False)
    assert value == "https://alerts.example.org/hook"
    assert all("restricted" not in p.parts for p in opened), opened
