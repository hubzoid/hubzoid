"""Two edges of one deployment at once, for the minutes of a deploy: how the
second one decides to run before it changes anything, what it keeps to itself,
when it takes requests, and which edge records engine alerts.

The real overlap (two edges, PostgreSQL, browsers) is a separate run; the
PostgreSQL alert locks are in test_postgres_edge_alerts.py."""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import text
from starlette.testclient import TestClient
from typer.testing import CliRunner

from hubzoid import access, cli, deploylock, deployment, edge, secretbox
from hubzoid import supervisor as sup_lib
from hubzoid.workflows import alerts, events, monitor

pytestmark = pytest.mark.skipif(os.name == "nt", reason="no deployment lock on Windows")

PG = "postgresql://hz:secret@db.invalid:5432/hubzoid"
KEY = "x" * 43 + "="   # a Fernet key: urlsafe base64 of 32 bytes
_ENV = ("HUBZOID_UI", "HUBZOID_AUTH", "WEBUI_AUTH", "HUBZOID_SECRET_KEY", "HUBZOID_DEPLOYMENT",
        "HUBZOID_OPERATIONAL_DB", "DATABASE_URL", "HUBZOID_DBOS_DB", "HUBZOID_GATEWAY_BRANDING",
        "HUBZOID_PUBLIC_URL", "WEBUI_URL", "HUBZOID_ALLOWED_ORIGINS", "PORT", "HUBZOID_HOST",
        "AWS_SECRET_NAME", "HUBZOID_ADMIN_EMAIL", "TMPDIR")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in _ENV:
        monkeypatch.delenv(k, raising=False)
    # Each test's own folder for the edges' machine-local files (short: it
    # holds the control sockets).
    machine = tempfile.mkdtemp(prefix="hz", dir="/tmp")
    monkeypatch.setenv("TMPDIR", machine)
    access._stores.clear()
    secretbox.reset_cache()
    yield
    access._stores.clear()
    secretbox.reset_cache()
    shutil.rmtree(machine, ignore_errors=True)


def _held(path: Path, mode: int):
    """Another process's hold on a lock file (an open file of its own)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+")
    fcntl.flock(fh, mode | fcntl.LOCK_NB)
    return fh


# ---------------------------------------------------------------------------
# the lock
# ---------------------------------------------------------------------------
def test_alone_when_free_and_beside_a_shared_holder(tmp_path):
    hold = deploylock.take(tmp_path, may_overlap=True)
    assert hold.mode == deploylock.ALONE and not hold.shared
    hold.share()
    hold.release_publish()
    second = deploylock.take(tmp_path, may_overlap=True)
    assert second.overlapping
    second.release_publish()
    # `hubzoid upgrade` (exclusive) waits for both.
    with pytest.raises(OSError):
        _held(tmp_path / "supervisor.lock", fcntl.LOCK_EX)
    hold.close()
    assert second.alone_now() and second.mode == deploylock.ALONE
    second.close()


def test_an_older_exclusive_holder_refuses_both_ways(tmp_path):
    older = _held(tmp_path / "supervisor.lock", fcntl.LOCK_EX)
    with pytest.raises(deploylock.Refused, match="older Hubzoid"):
        deploylock.take(tmp_path, may_overlap=True)
    with pytest.raises(deploylock.Refused, match="already running"):
        deploylock.take(tmp_path, may_overlap=False)
    older.close()
    # Nothing of theirs was left held: the next start is alone.
    deploylock.take(tmp_path, may_overlap=False).close()


def test_outside_overlap_a_shared_holder_still_refuses(tmp_path):
    running = _held(tmp_path / "supervisor.lock", fcntl.LOCK_SH)
    with pytest.raises(deploylock.Refused, match="already running"):
        deploylock.take(tmp_path, may_overlap=False)
    running.close()


def test_start_ups_wait_for_each_other(tmp_path):
    starting = _held(tmp_path / "publish.lock", fcntl.LOCK_EX)
    with pytest.raises(deploylock.Refused, match="starting this deployment"):
        deploylock.take(tmp_path, may_overlap=True, wait=0.3)
    # An overlapping edge never decides it is alone while another starts.
    running = deploylock.Hold(tmp_path, deploylock.OVERLAPPING, open(tmp_path / "supervisor.lock", "a+"))
    fcntl.flock(running.fh, fcntl.LOCK_SH)
    assert not running.alone_now()
    starting.close()
    assert running.alone_now()
    running.close()


@pytest.mark.parametrize("all_external,url,key,why", [
    (True, PG, "k", None),
    (False, PG, "k", "runs agents itself"),
    (True, "sqlite:///x.db", "k", "not PostgreSQL"),
    (True, PG, "", "HUBZOID_SECRET_KEY"),
])
def test_when_two_edges_may_run(all_external, url, key, why):
    got = deploylock.overlap_allowed(all_external=all_external, operational_url=url,
                                     env={"HUBZOID_SECRET_KEY": key})
    assert (got is None) if why is None else (why in got)


# ---------------------------------------------------------------------------
# the manifest
# ---------------------------------------------------------------------------
def _manifest(**over):
    fields = dict(hubs=[dict(key="sales", name="Sales", path="/srv/hubs/sales", model_id="sales",
                             slug="sales", dbos_url=PG)],
                  operational_url=PG, public_url="https://hub.example.org", ui_mode="hubzoid",
                  auth=True, allowed_origins=["https://hub.example.org"], name="Acme")
    fields.update(over)
    return deployment.build(**fields)


def test_the_same_deployment_has_no_changes_and_unknown_keys_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(deployment.datadir, "state", lambda hub, env=None: tmp_path / "state" / Path(hub).name)
    path = tmp_path / "deployment.json"
    deployment.write(path, _manifest())
    data = json.loads(path.read_text())
    data["from_a_newer_release"] = {"x": 1}
    path.write_text(json.dumps(data))
    assert deployment.changes(path, _manifest()) == []
    deployment.write(path, _manifest(name="Acme 2"))
    after = json.loads(path.read_text())
    assert after["from_a_newer_release"] == {"x": 1} and after["name"] == "Acme 2"
    assert not list(tmp_path.glob(".deployment.json.*"))   # no temporary file left


def test_changes_name_what_a_deploy_changes(tmp_path):
    path = tmp_path / "deployment.json"
    path.write_text(json.dumps(_manifest()))
    more = _manifest(hubs=[*_manifest()["hubs"], dict(key="ops", name="Ops", path="/srv/hubs/ops",
                                                       model_id="ops", slug="ops", dbos_url=PG)])
    assert deployment.changes(path, more) == ["agents added: ops"]
    renamed = _manifest(hubs=[{**_manifest()["hubs"][0], "model_id": "sales-2"}])
    assert deployment.changes(path, renamed) == ["agent sales changed (model_id)"]
    assert deployment.changes(path, _manifest(auth=False)) == ["auth changed"]
    assert deployment.changes(tmp_path / "none.json", _manifest()) == ["there is no deployment manifest yet"]


# ---------------------------------------------------------------------------
# `hubzoid run` beside another edge
# ---------------------------------------------------------------------------
def _hub(root: Path, name: str) -> Path:
    hub = root / name
    hub.mkdir(parents=True)
    (hub / "AGENTS.md").write_text(f"---\nname: {name}\ndescription: The {name} agent\n---\nbody")
    (hub / ".env").write_text(f"MODEL=claude-local\nHUBZOID_BRIDGE_UPSTREAM=http://{name}.hubzoid.local:8000\n")
    return hub


class _Run:
    """`hubzoid run` of an all-external deployment on PostgreSQL, with no
    process started and no database reached: what it migrates is recorded."""

    def __init__(self, monkeypatch, tmp_path, *, database=PG, secret=KEY):
        self.popen, self.migrated, self.during = [], [], []
        self.gw = tmp_path / "gw"
        monkeypatch.setenv("DATABASE_URL", database)
        if secret:
            monkeypatch.setenv("HUBZOID_SECRET_KEY", secret)
        monkeypatch.setenv("HUBZOID_AUTH", "true")

        def fake_popen(cmd, env=None, **kw):
            self.popen.append({"cmd": cmd, "env": dict(env or {})})
            proc = MagicMock()
            proc.poll.return_value = None
            proc.pid = 4242
            return proc

        monkeypatch.setattr(cli.subprocess, "Popen", fake_popen)
        monkeypatch.setattr(cli, "_wait_for", lambda *a, **k: True)
        monkeypatch.setattr(cli, "_ensure_port_available", lambda *a: None)
        monkeypatch.setattr(cli, "_migrate_first", lambda url: self.migrated.append(url))
        monkeypatch.setattr(cli, "_wait_any", lambda procs, supervisor=None: self.during.append(
            self._look(supervisor)))
        monkeypatch.setattr(cli, "_stop_groups", lambda procs, **k: list(procs))
        monkeypatch.setattr(cli.signal, "signal", lambda *a, **k: None)

    def _look(self, sup):
        """What another process sees while this edge runs."""
        lock = self.gw / "supervisor.lock"
        seen = {"table": json.loads(sup.table_path.read_text()), "table_path": sup.table_path,
                "local": sup.local}
        for name, mode in (("shared", fcntl.LOCK_SH), ("exclusive", fcntl.LOCK_EX)):
            try:
                _held(lock, mode).close()
                seen[name] = True
            except OSError:
                seen[name] = False
        return seen

    def invoke(self, *hubs):
        return CliRunner().invoke(cli.app, ["gateway", *map(str, hubs), "--port", "3610", "--data-dir",
                                            str(self.gw), "--public-url", "https://hub.example.org"],
                                  catch_exceptions=False)

    def edge(self):
        return next(c for c in self.popen if "hubzoid.edge:_factory" in c["cmd"])


def test_alone_it_writes_shares_its_lock_and_keeps_its_files(tmp_path, monkeypatch):
    sales, support = _hub(tmp_path, "sales"), _hub(tmp_path, "support")
    run = _Run(monkeypatch, tmp_path)
    result = run.invoke(sales, support)
    assert result.exit_code == 0, result.output
    assert run.migrated == [PG]
    assert json.loads((run.gw / "deployment.json").read_text())["hubs"][1]["key"] == "support"
    seen = run.during[0]
    assert seen["shared"] and not seen["exclusive"]       # the next deploy's edge may start beside it
    assert seen["local"] is not None and seen["table_path"].parent == seen["local"]
    assert seen["table"]["admitted"] is True               # alone: takes requests as soon as it serves
    assert not (run.gw / "routes.json").exists() and not (run.gw / "control.json").exists()
    assert not (run.gw / "bridge.key").exists()            # every agent runs as its own service
    env = run.edge()["env"]
    assert env["HUBZOID_EDGE_TABLE"] == str(seen["table_path"])
    assert run.edge()["cmd"][-4:] == ["--workers", "1", "--timeout-graceful-shutdown", "10"]


def test_beside_another_edge_it_changes_nothing_shared(tmp_path, monkeypatch):
    sales, support = _hub(tmp_path, "sales"), _hub(tmp_path, "support")
    run = _Run(monkeypatch, tmp_path)
    assert run.invoke(sales, support).exit_code == 0
    manifest = run.gw / "deployment.json"
    before = manifest.read_bytes(), manifest.stat().st_mtime_ns
    other = _held(run.gw / "supervisor.lock", fcntl.LOCK_SH)        # the edge already running
    try:
        result = run.invoke(sales, support)
    finally:
        other.close()
    assert result.exit_code == 0, result.output
    assert "another edge runs this deployment" in result.output
    assert (manifest.read_bytes(), manifest.stat().st_mtime_ns) == before
    assert run.migrated == [PG, PG]    # a compatible migration, while the other edge serves
    first, second = run.during
    assert first["local"] != second["local"]


def test_a_deploy_that_changes_the_agents_is_refused_beside_another_edge(tmp_path, monkeypatch):
    sales, support = _hub(tmp_path, "sales"), _hub(tmp_path, "support")
    run = _Run(monkeypatch, tmp_path)
    assert run.invoke(sales, support).exit_code == 0
    manifest = (run.gw / "deployment.json").read_bytes()
    other = _held(run.gw / "supervisor.lock", fcntl.LOCK_SH)
    try:
        result = run.invoke(sales)
    finally:
        other.close()
    assert result.exit_code == 2
    assert "agents removed: support" in result.output and "Stop that edge first" in result.output
    assert run.migrated == [PG] and (run.gw / "deployment.json").read_bytes() == manifest
    assert len(run.during) == 1 and not any("hubzoid.edge:_factory" in c["cmd"] for c in run.popen[1:])


@pytest.mark.parametrize("database,secret,why", [
    (PG, KEY, None),
    ("sqlite:///{gw}/op.db", KEY, "not PostgreSQL"),
    (PG, "", "HUBZOID_SECRET_KEY"),
])
def test_an_older_edge_holding_the_deployment_stops_this_one_first(tmp_path, monkeypatch, database, secret, why):
    """Before this release the edge held the lock exclusively, and took it only
    after migrating and rewriting the manifest."""
    sales = _hub(tmp_path, "sales")
    gw = tmp_path / "gw"
    run = _Run(monkeypatch, tmp_path, database=database.format(gw=gw), secret=secret)
    gw.mkdir()
    (gw / "deployment.json").write_text('{"version": 1, "hubs": []}\n')
    older = _held(gw / "supervisor.lock", fcntl.LOCK_EX)
    try:
        result = run.invoke(sales)
    finally:
        older.close()
    assert result.exit_code == 2
    assert ("older Hubzoid" if why is None else "already running") in result.output
    if why:
        assert why in result.output
    assert run.migrated == [] and run.popen == []
    assert (gw / "deployment.json").read_text() == '{"version": 1, "hubs": []}\n'
    assert not (gw / "bridge.key").exists() and not (gw / "listener.json").exists()


def test_control_commands_find_this_machines_edge(tmp_path, monkeypatch):
    state = tmp_path / "state"
    sup = sup_lib.Supervisor([], state_dir=state, local=sup_lib.local_dir(state))
    sup._serve_control()
    try:
        assert sup_lib.running_here(state) and not sup_lib.control_file(state).exists()
        assert sup_lib.request(state, {"op": "status"}, timeout=5)["generation"] == sup.generation
    finally:
        sup.shutdown()
    assert not sup_lib.running_here(state)
    with pytest.raises(ConnectionError, match="No running deployment"):
        sup_lib.request(state, {"op": "status"}, timeout=5)


def test_a_stopping_edge_leaves_the_other_edges_pointer(tmp_path):
    state = tmp_path / "state"
    old = sup_lib.Supervisor([], state_dir=state, local=sup_lib.local_dir(state))
    new = sup_lib.Supervisor([], state_dir=state, local=sup_lib.local_dir(state))
    old._serve_control()
    new._serve_control()
    old.shutdown()
    try:
        assert sup_lib.request(state, {"op": "status"}, timeout=5)["generation"] == new.generation
    finally:
        new.shutdown()


# ---------------------------------------------------------------------------
# admission: when an overlapping edge takes requests
# ---------------------------------------------------------------------------
class _FakeHold:
    def __init__(self, overlapping=True, alone=False):
        self.overlapping, self.fh, self.alone = overlapping, None, alone

    def alone_now(self):
        return self.alone


def _sup(tmp_path, units, probe):
    sup = sup_lib.Supervisor(units, state_dir=tmp_path, table={"default": "http://a", "routes": []},
                             probe=probe, say=lambda _: None, local=tmp_path / "local")
    return sup


def _external(name):
    return sup_lib.Unit(name=name, slug=name, specs=[], kind="external", health_url=f"http://{name}/healthz",
                        identity={"expected_hub": name}, bridge_url=f"http://{name}")


def _table(sup):
    return json.loads(sup.table_path.read_text())


def test_an_overlapping_edge_waits_for_every_agent_to_answer_as_itself(tmp_path):
    a, b = _external("a"), _external("b")
    answers = {"a": True, "b": "port answers as 'c', not 'b'"}
    sup = _sup(tmp_path, [a, b], probe=lambda u: answers[u.name])
    sup.adopt(_FakeHold())
    sup.start_all([a, b])
    t = _table(sup)
    assert t["admitted"] is False and t["states"] == {"a": "ready", "b": "mismatch"}
    answers["b"] = True
    b.retry_at = 0
    sup._retry(b)
    assert _table(sup)["admitted"] is True
    # Admitted for good: an agent going down later answers "restarting", the
    # edge stays in rotation.
    answers["a"] = False
    a.misses = sup_lib.EXTERNAL_MISSES
    sup._check_external(a)
    assert _table(sup)["admitted"] is True and _table(sup)["states"]["a"] == "restarting"


def test_an_overlapping_edge_takes_requests_once_the_other_edge_has_gone(tmp_path):
    a = _external("a")
    sup = _sup(tmp_path, [a], probe=lambda u: False)
    hold = _FakeHold()
    sup.adopt(hold)
    a.state = "restarting"            # an agent down, as the old edge stops
    sup._write_table()
    assert _table(sup)["admitted"] is False
    sup._check_alone()
    assert _table(sup)["admitted"] is False
    hold.alone, sup._alone_check = True, 0.0
    sup._check_alone()
    assert _table(sup)["admitted"] is True


def test_an_edge_alone_takes_requests_at_once(tmp_path):
    a = _external("a")
    sup = _sup(tmp_path, [a], probe=lambda u: False)
    sup.adopt(_FakeHold(overlapping=False))
    sup._write_table()
    assert _table(sup)["admitted"] is True


# ---------------------------------------------------------------------------
# the edge's own checks, and an agent that answers as another
# ---------------------------------------------------------------------------
def test_readyz_waits_for_admission_and_healthz_is_the_process(tmp_path, monkeypatch):
    def upstream(request):
        raise httpx.ConnectError("no bridge")

    table = {"default": "http://a", "default_fallbacks": [], "routes": [], "states": {}, "admitted": False}
    path = tmp_path / "routes.json"
    path.write_text(json.dumps(table))
    real = httpx.AsyncClient
    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kw: real(**kw, transport=httpx.MockTransport(upstream)))
    app = edge.build_edge_app(default_base="http://a", table_file=str(path))
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200          # no bridge answers: still alive
        r = client.get("/readyz")
        assert (r.status_code, r.json()) == (503, {"status": "waiting"})
        table["admitted"] = True
        path.write_text(json.dumps(table))
        time.sleep(1.1)                                           # the table is read again each second
        assert client.get("/readyz").status_code == 200


def test_responses_ended_by_a_restart_are_not_logged_as_crashes(monkeypatch, caplog):
    """When the edge's 10 s stop runs out, uvicorn ends the conversation
    streams still open and says so once: no traceback for each. When an agent
    stops in the middle of a response, one warning line. A real failure keeps
    its traceback."""
    import logging

    monkeypatch.setenv("HUBZOID_EDGE_DEFAULT", "http://bridge")
    monkeypatch.setattr(edge, "build_edge_app", lambda **kw: None)
    log = logging.getLogger("uvicorn.error")
    monkeypatch.setattr(log, "filters", [])
    edge._factory()
    cut = httpx.RemoteProtocolError("peer closed connection without sending complete message body "
                                    "(incomplete chunked read)")
    with caplog.at_level(logging.WARNING, logger="uvicorn.error"):
        log.error("Cancel %s running task(s), timeout graceful shutdown exceeded", 120)
        log.error("Exception in ASGI application\n",
                  exc_info=asyncio.CancelledError("Task cancelled, timeout graceful shutdown exceeded"))
        log.error("Exception in ASGI application\n", exc_info=cut)
        log.error("Exception in ASGI application\n", exc_info=RuntimeError("a real failure"))
    seen = [(r.levelname, r.getMessage().splitlines()[0], r.exc_info and type(r.exc_info[1]).__name__)
            for r in caplog.records]
    assert seen == [
        ("ERROR", "Cancel 120 running task(s), timeout graceful shutdown exceeded", None),
        ("WARNING", "edge: an agent closed a response before its end (RemoteProtocolError)", None),
        ("ERROR", "Exception in ASGI application", "RuntimeError"),
    ]


def test_nothing_reaches_an_agent_that_answers_as_another(tmp_path, monkeypatch):
    seen = []

    def upstream(request):
        seen.append(request.url.host)
        return httpx.Response(200, stream=httpx.ByteStream(request.url.host.encode()))

    routes = [{"prefix": "/b/a/api", "upstream": "http://a", "strip_prefix": "/b/a", "hub": "a"},
              {"prefix": "/b/b/api", "upstream": "http://b", "strip_prefix": "/b/b", "hub": "b"}]
    table = {"default": "http://a", "default_fallbacks": ["http://b"], "routes": routes,
             "states": {"a": "mismatch", "b": "ready"}, "admitted": True}
    path = tmp_path / "routes.json"
    path.write_text(json.dumps(table))
    real = httpx.AsyncClient
    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kw: real(**kw, transport=httpx.MockTransport(upstream)))
    app = edge.build_edge_app(default_base="http://a", default_fallbacks=["http://b"], table_file=str(path))
    with TestClient(app) as client:
        r = client.get("/b/a/api/x")
        assert r.status_code == 503 and "not available" in r.json()["error"]["message"]
        assert client.get("/b/a/readyz").status_code == 503
        assert client.get("/b/b/api/x").text == "b"
        assert client.get("/api/models").text == "b"    # the deployment's own calls skip it too
    assert "a" not in seen


# ---------------------------------------------------------------------------
# alerts: one transaction for the marker and its alerts
# ---------------------------------------------------------------------------
class _Store:
    enabled = True

    def runtime_health(self, _):
        return {"enabled": self.enabled}


@pytest.fixture
def hub(tmp_path, monkeypatch):
    for key in ("DATABASE_URL", "HUBZOID_DBOS_DB", "HUBZOID_OPERATIONAL_DB", "HUBZOID_DEPLOYMENT"):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "workflows").mkdir()
    (tmp_path / "workflows" / "settings.yaml").write_text("alerts:\n  to:\n    - webhook: TEST_ALERT_URL\n")
    monkeypatch.setattr(access, "store_for", lambda _: _Store())
    return tmp_path


def _kinds(hub):
    with events._engine(hub).connect() as conn:
        return [r[0] for r in conn.execute(text("SELECT kind FROM hz_workflow_alerts ORDER BY created, kind"))]


def _marker(hub, value=None, *, delete=False):
    with events._engine(hub).begin() as conn:
        conn.execute(text("DELETE FROM hz_workflow_kv WHERE workflow=:w AND k=:k"),
                     {"w": monitor.OBSERVER, "k": monitor.MARKER})
        if not delete:
            conn.execute(text("INSERT INTO hz_workflow_kv (hub, workflow, owner, k, v) VALUES (:h,:w,'',:k,:v)"),
                         {"h": hub.name, "w": monitor.OBSERVER, "k": monitor.MARKER, "v": value})


@pytest.mark.parametrize("left", ["none", "json null", "sql null"])
def test_markers_as_an_older_edge_left_them_start_a_new_outage(hub, left):
    events._engine(hub)   # tables
    if left == "json null":
        _marker(hub, "null")
    elif left == "sql null":
        _marker(hub, None)
    for _ in range(2):    # two full cycles
        with events._engine(hub).connect() as conn:
            assert monitor.transition(conn, hub, False) == "engine_stale"
            assert monitor.transition(conn, hub, False) is None
            assert monitor.transition(conn, hub, True) == "engine_recovered"
            assert monitor.transition(conn, hub, True) is None
    assert sorted(_kinds(hub)) == ["engine_recovered"] * 2 + ["engine_stale"] * 2


def test_an_active_outage_left_by_an_older_edge_recovers_once(hub):
    events._engine(hub)
    alerts.record(hub, hub.name, "engine_stale", "1700", {})
    _marker(hub, json.dumps("1700"))
    with events._engine(hub).connect() as conn:
        assert monitor.transition(conn, hub, False) is None
        assert monitor.transition(conn, hub, True) == "engine_recovered"
    assert sorted(_kinds(hub)) == ["engine_recovered", "engine_stale"]


def test_a_marker_moved_by_another_edge_records_nothing(hub, monkeypatch):
    events._engine(hub)
    real = monitor.alerts.record
    with events._engine(hub).connect() as conn:
        def changed_meanwhile(*a, **k):
            raise AssertionError("must not record")

        # Another writer records the outage between this one's read and write.
        original_execute = conn.execute

        def execute(statement, *args, **kwargs):
            out = original_execute(statement, *args, **kwargs)
            if str(statement).startswith("SELECT v FROM hz_workflow_kv"):
                with events._engine(hub).begin() as other:
                    other.execute(text("INSERT INTO hz_workflow_kv (hub, workflow, owner, k, v) "
                                       "VALUES (:h,:w,'',:k,:v)"),
                                  {"h": hub.name, "w": monitor.OBSERVER, "k": monitor.MARKER, "v": '"99"'})
            return out

        monkeypatch.setattr(conn, "execute", execute)
        monkeypatch.setattr(monitor.alerts, "record", changed_meanwhile)
        assert monitor.transition(conn, hub, False) is None
    monkeypatch.setattr(monitor.alerts, "record", real)
    assert _kinds(hub) == []


def test_a_crash_between_marker_and_alerts_leaves_neither(hub, monkeypatch):
    events._engine(hub)

    def crash(*a, **k):
        raise RuntimeError("killed")

    monkeypatch.setattr(monitor.alerts, "record", crash)
    with events._engine(hub).connect() as conn:
        with pytest.raises(RuntimeError):
            monitor.transition(conn, hub, False)
    monkeypatch.undo()
    with events._engine(hub).connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM hz_workflow_kv WHERE k='outage'")).scalar() == 0
    # The next pass records the outage, once.
    monkeypatch.setattr(access, "store_for", lambda _: _Store())
    assert monitor.inspect(hub) is False
    assert _kinds(hub) == ["engine_stale"]


def test_a_failed_send_does_not_make_the_hub_unhealthy(hub, monkeypatch):
    monkeypatch.setenv("TEST_ALERT_URL", "https://alerts.invalid/hook")
    _Store.enabled = False
    try:
        status: dict = {}

        async def failing(hub_dir, aid, **k):
            raise RuntimeError("destination down")

        monkeypatch.setattr(monitor.alerts, "deliver", failing)
        monkeypatch.setattr(monitor, "_due_health_alerts", lambda _: ["alert:x"])

        async def one_pass():
            task = asyncio.create_task(monitor.poll([hub], status, interval=0.05))
            for _ in range(200):
                await asyncio.sleep(0.01)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        asyncio.run(one_pass())
        assert status == {str(hub): True}
    finally:
        _Store.enabled = True


def test_inspect_records_once_per_outage(hub):
    assert monitor.inspect(hub) is False      # enabled with no live owner: stale
    assert monitor.inspect(hub) is False
    assert _kinds(hub) == ["engine_stale"]
    with events._engine(hub).begin() as conn:
        conn.execute(text("INSERT INTO hz_workflow_owner (hub,boot,generation,expires,ready) VALUES (:h,'b',1,:e,:r)"),
                     {"h": hub.name, "e": time.time() + 90, "r": '{"v": 1}'})
    assert monitor.inspect(hub) is True
    assert sorted(_kinds(hub)) == ["engine_recovered", "engine_stale"]
