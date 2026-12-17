"""Read once per request, the default for every API endpoint (hubzoid#207).

``hubzoid.read_once`` itself, and the guard that keeps it the default: every
GET endpoint of ``server.build_app()``, new ones included, is called on a hub
with 3 and with 30 people, workflows and conversations (and each area's own
records, tests/api_budget/seed_*.py). An endpoint whose SQL statements or file
reads grow with the size of the hub reads something once per item: read it
once for the request instead (``@per_request``, ``@per_file`` or one query
for all the items).
"""
from __future__ import annotations

import time

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from hubzoid import read_once


# ---- the helper ----------------------------------------------------------------

def _app(read, engine):
    app = FastAPI()
    app.add_middleware(read_once.ReadOnce)

    @app.get("/twice")
    def twice():
        return {"a": read("k"), "b": read("k")}

    @app.get("/write-between")
    def write_between():
        first = read("k")
        with engine.begin() as conn:
            conn.execute(sa.text("UPDATE t SET v = v + 1"))
        return {"a": first, "b": read("k")}

    @app.get("/stream")
    def stream():
        def body():
            for _ in range(2):
                yield f"{read('k')}\n"
        return StreamingResponse(body())

    return app


@pytest.fixture
def counted():
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool,
                              connect_args={"check_same_thread": False})
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE t (v INTEGER)"))
        conn.execute(sa.text("INSERT INTO t VALUES (1)"))
    calls = []

    @read_once.per_request
    def read(key):
        calls.append(key)
        with engine.connect() as conn:
            return conn.execute(sa.text("SELECT v FROM t")).scalar()

    return read, engine, calls


def test_a_read_runs_once_per_request_and_again_in_the_next(counted):
    read, engine, calls = counted
    with TestClient(_app(read, engine)) as client:
        assert client.get("/twice").json() == {"a": 1, "b": 1}
        assert len(calls) == 1
        client.get("/twice")
        assert len(calls) == 2


def test_a_write_in_the_request_makes_the_next_read_fresh(counted):
    read, engine, calls = counted
    with TestClient(_app(read, engine)) as client:
        assert client.get("/write-between").json() == {"a": 1, "b": 2}


def test_a_streamed_body_and_code_outside_a_request_read_every_time(counted):
    read, engine, calls = counted
    with TestClient(_app(read, engine)) as client:
        client.get("/stream")
        assert len(calls) == 2
    read("k")
    read("k")
    assert len(calls) == 4


def test_unhashable_arguments_and_errors_are_not_remembered():
    seen = []

    @read_once.per_request
    def f(x):
        seen.append(x)
        if x == "boom":
            raise ValueError(x)
        return [x]

    @read_once.per_request(copy=True)
    def g(x):
        return [x]

    with read_once.scope():
        f(["a"])
        f(["a"])
        for _ in range(2):
            with pytest.raises(ValueError):
                f("boom")
        mine = g("a")
        mine.append("changed")
        assert g("a") == ["a"]
    assert seen == [["a"], ["a"], "boom", "boom"]


def test_a_long_request_reads_again_after_max_age(monkeypatch):
    """A chat answer that is not streamed runs the whole agent inside one
    request: a block or a grant made meanwhile must reach its later checks."""
    state = {"blocked": False}
    seen = []
    clock = [100.0]
    monkeypatch.setattr(read_once.time, "monotonic", lambda: clock[0])

    @read_once.per_request
    def blocked(who):
        seen.append(who)
        return state["blocked"]

    with read_once.scope():
        assert blocked("meera") is False
        state["blocked"] = True           # another request blocks her
        clock[0] += read_once.MAX_AGE / 2
        assert blocked("meera") is False  # one page's reads still reused
        clock[0] += read_once.MAX_AGE
        assert blocked("meera") is True
    assert seen == ["meera", "meera"]


def test_the_slow_request_log_hides_a_sign_in_link(monkeypatch, caplog):
    monkeypatch.setenv("HUBZOID_SLOW_REQUEST_MS", "0")
    app = FastAPI()
    app.add_middleware(read_once.ReadOnce)

    @app.post("/api/auth/link/{token}")
    def link(token: str):
        return {}

    with caplog.at_level("WARNING", logger="hubzoid.read_once"), TestClient(app) as client:
        client.post("/api/auth/link/SECRET-ONE-TIME-TOKEN")
    logged = " ".join(r.getMessage() for r in caplog.records)
    assert "slow request: POST /api/auth/link/" in logged
    assert "SECRET-ONE-TIME-TOKEN" not in logged


def test_a_file_is_parsed_again_only_when_it_changes(tmp_path):
    parsed = []

    @read_once.per_file
    def parse(path):
        parsed.append(path)
        return path.read_text()

    p = tmp_path / "a.txt"
    p.write_text("one")
    assert parse(p) == parse(p) == "one" and len(parsed) == 1
    time.sleep(0.01)
    p.write_text("two!")
    assert parse(p) == "two!" and len(parsed) == 2
    p.unlink()
    with pytest.raises(FileNotFoundError):
        parse(p)


# ---- the guard: every GET endpoint -------------------------------------------------

SQL_SLACK = 2
FILE_SLACK = 2    # a background thread's file read can land in a measurement

# Endpoints whose work grows with the hub on purpose, and why. Keep it short.
GROWS = {
    "/api/chat/feedback/export": "reads every rating, 100 to a query",
    "/api/hubs/{hub_id}/feedback/export": "reads every rating, 100 to a query",
    "/portal/api/runs": "more runs than one page reads the next page (a fixed few statements)",
}


@pytest.mark.slow
def test_no_endpoint_reads_more_on_a_bigger_hub(tmp_path, monkeypatch):
    from tests import api_budget

    errors: list = []
    small = api_budget.measure(api_budget.SMALL, tmp=tmp_path / "small", monkeypatch=monkeypatch,
                               errors=errors)
    monkeypatch.undo()
    large = api_budget.measure(api_budget.LARGE, tmp=tmp_path / "large", errors=errors)
    assert not errors, errors
    answered = [p for p, r in large.items() if r.get("status", 500) < 400 and small.get(p, {}).get("status", 500) < 400]
    # The seeds must keep reaching the endpoints: a seed that stops working
    # would quietly make this test check nothing.
    assert len(answered) >= 150, len(answered)
    grew = []
    for path in answered:
        a, b = small[path], large[path]
        if path in GROWS:
            continue
        if b["sql"] > a["sql"] + SQL_SLACK or b["opens"] > a["opens"] + FILE_SLACK:
            grew.append(f"{path}: {a['sql']} -> {b['sql']} statements, {a['opens']} -> {b['opens']} file reads")
    assert not grew, ("These endpoints read once per item; read once per request instead "
                      "(hubzoid/read_once.py):\n" + "\n".join(grew))
