"""A hub's status, reload, log and eval runs over HTTP (``hubzoid.hubs.ops_routes``):
what ``hubzoid status|reload|logs|eval run`` do, for a caller with no shell."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from hubzoid import supervisor as sup_lib
from hubzoid.access import store_for
from hubzoid.hubs import ops_routes
from tests import connectors_fakes as f

APP = "http://127.0.0.1:3599"
SAME = {"origin": APP}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    f.clean_env(monkeypatch)
    monkeypatch.delenv(ops_routes.ENV_STATE, raising=False)
    monkeypatch.delenv("HUBZOID_OTEL_ENDPOINT", raising=False)


@pytest.fixture
def hub(tmp_path):
    h = f.make_hub(tmp_path, "desk")
    (h / "evals").mkdir()
    (h / "evals" / "pong.md").write_text("---\ncontains: [pong]\n---\nsay pong\n")
    return h


def client(hub):
    from fastapi import FastAPI

    app = FastAPI()
    ops_routes.mount(app, hub)
    return f.client_for(app, APP)


class FakeSupervisor:
    """The control socket's answers, recorded."""

    def __init__(self, monkeypatch, tmp_path: Path, unit: dict | None = None, lines=None):
        self.calls: list[dict] = []
        self.unit = unit or {"hub": "desk", "slug": "desk", "state": "ready", "pid": 4242, "since": 1.0,
                             "restarts": 0, "last_exit": None, "error": None, "retry_in": None,
                             "reload_needed": ["AGENTS.md"]}
        self.lines = lines or []
        self.called = threading.Event()
        state = tmp_path / "state"
        state.mkdir()
        sup_lib.control_file(state).write_text(json.dumps({"socket": str(state / "x.sock")}))
        monkeypatch.setenv(ops_routes.ENV_STATE, str(state))
        monkeypatch.setattr(sup_lib, "request", self.request)

    def request(self, state_dir, payload, *, timeout=600.0):  # noqa: ARG002
        self.calls.append(payload)
        self.called.set()
        if payload["op"] == "status":
            return {"ok": True, "units": [self.unit, {"hub": "other", "state": "ready"}]}
        if payload["op"] == "logs":
            return {"ok": True, "lines": self.lines}
        return {"ok": True, "results": [{"hub": "desk", "ok": True, "state": "ready"}]}


def test_the_supervisor_tells_every_process_where_its_state_is():
    assert sup_lib.ENV_STATE == ops_routes.ENV_STATE


def test_status_without_a_supervisor_says_so(hub):
    body = client(hub).get("/api/hubs/desk/status").json()
    assert body["supervised"] is False and body["state"] == "ready" and body["hub"] == "desk"


def test_status_reads_this_hub_from_the_supervisor(hub, monkeypatch, tmp_path):
    FakeSupervisor(monkeypatch, tmp_path)
    tc = client(hub)
    body = tc.get("/api/hubs/desk/status").json()
    assert body["supervised"] and body["pid"] == 4242 and body["reload_needed"] == ["AGENTS.md"]
    assert tc.get("/api/hubs/other/status").json()["detail"]["code"] == "hub_not_found"


def test_reload_checks_the_folder_then_hands_the_restart_to_the_supervisor(hub, monkeypatch, tmp_path):
    tc = client(hub)
    r = tc.post("/api/hubs/desk/reload", json={}, headers=SAME)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_supervised"
    sup = FakeSupervisor(monkeypatch, tmp_path)
    monkeypatch.setattr(ops_routes, "check_folder", lambda hub_dir: ["AGENTS.md: broken front matter"])
    r = tc.post("/api/hubs/desk/reload", json={}, headers=SAME)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "hub_has_problems"
    assert r.json()["detail"]["problems"] == ["AGENTS.md: broken front matter"] and not sup.calls
    monkeypatch.setattr(ops_routes, "check_folder", lambda hub_dir: [])
    r = tc.post("/api/hubs/desk/reload", json={"grace": 5}, headers=SAME)
    assert r.status_code == 202 and r.json() == {"hub": "desk", "state": "reloading",
                                                 "status": "/api/hubs/desk/status"}
    assert sup.called.wait(5)
    assert sup.calls == [{"op": "reload", "hubs": ["desk"], "grace": 5}]
    again = tc.post("/api/hubs/desk/reload", json={}, headers=SAME)
    assert again.status_code == 409 and again.json()["detail"]["code"] == "reload_running"
    rows = store_for(hub).read_access_audit(action="hub_reload")
    assert [r for r in rows if r["action"] == "hub_reload"]


@pytest.mark.parametrize("grace", [-1, 601, "soon", True])
def test_reload_refuses_a_grace_out_of_range(hub, monkeypatch, tmp_path, grace):
    FakeSupervisor(monkeypatch, tmp_path)
    r = client(hub).post("/api/hubs/desk/reload", json={"grace": grace}, headers=SAME)
    assert r.status_code == 422


def test_a_cross_site_reload_is_refused(hub, monkeypatch, tmp_path):
    FakeSupervisor(monkeypatch, tmp_path)
    f.accounts(monkeypatch, hub, {"alice@example.com": ("u-a", "admin")})
    store_for(hub).bootstrap(["alice@example.com"])
    r = client(hub).post("/api/hubs/desk/reload", json={},
                         headers={"origin": "https://evil.example", "x-test-user": "alice@example.com"})
    assert r.status_code == 403 and r.json()["detail"]["code"] == "cross_origin"


def test_the_log_is_redacted_and_for_organization_administrators(hub, monkeypatch, tmp_path):
    secret = "sk-ant-" + "a" * 30
    FakeSupervisor(monkeypatch, tmp_path, lines=["started", f"key {secret}", "Authorization: Bearer abcdefgh12345"])
    f.accounts(monkeypatch, hub, {"alice@example.com": ("u-a", "admin"), "bob@example.com": ("u-b", "user")})
    gs = store_for(hub)
    gs.bootstrap(["alice@example.com"])
    gs.grant("bob@example.com", "desk", "manage_access", actor="test")
    tc = client(hub)
    bob, alice, carol = ({"x-test-user": e} for e in ("bob@example.com", "alice@example.com", "carol@example.com"))
    r = tc.get("/api/hubs/desk/logs", headers=bob)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "permission_denied"
    assert tc.get("/api/hubs/desk/status", headers=bob).status_code == 200  # a hub admin sees the state
    assert tc.get("/api/hubs/desk/status", headers=carol).status_code in (401, 404)
    body = tc.get("/api/hubs/desk/logs?lines=50", headers=alice).json()
    assert body["lines"][0] == "started" and secret not in json.dumps(body) and "abcdefgh12345" not in json.dumps(body)
    assert tc.get("/api/hubs/desk/logs?lines=0", headers=alice).status_code == 422


def test_the_log_needs_a_supervisor(hub):
    r = client(hub).get("/api/hubs/desk/logs")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_supervised"


@pytest.fixture
def fake_model(monkeypatch):
    gate = threading.Event()
    gate.set()

    class FakeRuntime:
        name = "fake-model"

        async def aopen(self): ...
        async def aclose(self): ...

        async def run(self, prompt):  # noqa: ARG002
            import asyncio

            while not gate.is_set():
                await asyncio.sleep(0.02)
            return "pong"

    monkeypatch.setattr("hubzoid.runtime.build", lambda *a, **k: FakeRuntime())
    return gate


def _wait(tc, url, until=lambda b: b["status"] != "running", seconds=20.0):
    end = time.time() + seconds
    while time.time() < end:
        body = tc.get(url).json()
        if until(body):
            return body
        time.sleep(0.05)
    raise AssertionError(f"still running: {body}")


def test_an_eval_run_starts_runs_once_at_a_time_and_saves_its_results(hub, fake_model):
    with client(hub) as tc:
        fake_model.clear()
        r = tc.post("/api/hubs/desk/evals/runs", json={}, headers=SAME)
        assert r.status_code == 202, r.text
        run = r.json()
        assert run["status"] == "running" and run["cases"] == ["pong"] and run["judge"] is True
        assert r.headers["location"] == f"/api/hubs/desk/evals/runs/{run['run_id']}"
        busy = tc.post("/api/hubs/desk/evals/runs", json={}, headers=SAME)
        assert busy.status_code == 409 and busy.json()["detail"]["code"] == "eval_running"
        fake_model.set()
        done = _wait(tc, f"/api/hubs/desk/evals/runs/{run['run_id']}")
        assert done["status"] == "passed", done
        assert done["passed"] == 1 and done["total"] == 1 and done["failed"] == []
        assert done["result"] == f"/portal/api/evals/runs/{done['stamp']}?hub=desk"
        from hubzoid.evals import report

        saved = json.loads((report.runs_dir(hub) / f"{done['stamp']}.json").read_text())
        assert saved["trigger"] == "api" and saved["run_as"] == run["run_as"]
        again = tc.post("/api/hubs/desk/evals/runs", json={"cases": ["pong"], "judge": False}, headers=SAME)
        assert again.status_code == 202


def test_an_eval_run_is_running_work_for_a_stop_and_none_starts_during_one(hub, fake_model, monkeypatch):
    """Codex round 5: an API eval counts as running work, so a stop or reload
    drains it before the process ends, and a draining hub starts none."""
    from fastapi import FastAPI

    from hubzoid import drain
    from hubzoid.server import _InFlight

    inflight = _InFlight()
    app = FastAPI()
    ops_routes.mount(app, hub, inflight=inflight)
    with f.client_for(app, APP) as tc:
        fake_model.clear()
        run = tc.post("/api/hubs/desk/evals/runs", json={}, headers=SAME).json()
        assert inflight.busy()
        fake_model.set()
        _wait(tc, f"/api/hubs/desk/evals/runs/{run['run_id']}")
        assert not inflight.busy()
        monkeypatch.setattr(drain, "_since", 1.0)
        r = tc.post("/api/hubs/desk/evals/runs", json={}, headers=SAME)
        assert r.status_code == 503 and r.json()["detail"]["code"] == "draining"
        assert not inflight.busy()


def test_an_eval_run_names_bad_input(hub):
    tc = client(hub)
    r = tc.post("/api/hubs/desk/evals/runs", json={"cases": ["nope"]}, headers=SAME)
    assert r.status_code == 422 and "nope" in r.json()["detail"]["message"]
    assert tc.post("/api/hubs/desk/evals/runs", json={"cases": "pong"}, headers=SAME).status_code == 422
    assert tc.post("/api/hubs/desk/evals/runs", json={"judge": "yes"}, headers=SAME).status_code == 422
    assert tc.get("/api/hubs/desk/evals/runs/nope").json()["detail"]["code"] == "not_found"


def test_an_api_eval_run_is_recorded_with_its_own_trigger():
    from hubzoid.evals.results import TRIGGERS

    assert "api" in TRIGGERS
