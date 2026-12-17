"""Workflow access over HTTP (hubzoid.workflows.access_routes): someone who
manages access reads the policy and the people who use the hub, validates,
diffs and applies a document (compare-and-set); anyone signed in lists the
workflows with their own actions and asks about themselves, and is refused
the rest. Uses the hub and policy of tests/test_workflow_access.py."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from hubzoid import access
from tests.chat_helpers import as_people, build_app, who
from tests.test_workflow_access import POLICY, hub  # noqa: F401


@pytest.fixture
def client(hub, monkeypatch):  # noqa: F811
    gs = access.store_for(hub)
    gs.grant("ana@example.org", "*", "manage_access", actor="test")
    gs.grant("ben@example.org", hub.name, "use_hub", actor="test")
    as_people(monkeypatch)
    with TestClient(build_app()) as c:
        yield c


def test_a_manager_reads_validates_diffs_and_applies(client):
    ana = who("ana")
    got = client.get("/api/workflow-access", headers=ana).json()
    assert got["revision"] == 0 and got["grants"] == [] and "run" in got["actions"]
    people = [p["subject"] for p in client.get("/api/workflow-access/subjects", headers=ana).json()["items"]]
    assert "ben@example.org" in people and people[-1] == "everyone"
    assert client.post("/api/workflow-access/validate", headers=ana, json={"yaml": POLICY}).json() == \
        {"valid": True, "grants": 5}
    bad = client.post("/api/workflow-access/validate", headers=ana, json={"yaml": "version: 9"}).json()
    assert bad["valid"] is False and bad["error"]["code"] == "invalid_policy"
    diff = client.post("/api/workflow-access/diff", headers=ana, json={"yaml": POLICY}).json()
    assert len(diff["added"]) == 5 and diff["removed"] == []
    r = client.post("/api/workflow-access/diff", headers=ana, json={"yaml": POLICY.replace("weekly_report", "nope", 1)})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "unknown_workflow"
    put = client.put("/api/workflow-access", headers=ana, json={"yaml": POLICY, "expected_revision": 0})
    assert put.status_code == 200 and put.json()["revision"] == 1
    stale = client.put("/api/workflow-access", headers=ana, json={"yaml": POLICY, "expected_revision": 0})
    assert stale.status_code == 409 and stale.json()["detail"]["current_revision"] == 1


def test_anyone_signed_in_sees_their_own_actions_and_nothing_else(client):
    ana, ben = who("ana"), who("ben")
    client.put("/api/workflow-access", headers=ana, json={"yaml": POLICY, "expected_revision": 0})
    items = {r["key"]: r for r in client.get("/api/workflow-access/resources", headers=ben).json()["items"]}
    assert set(items["weekly_report"]["allowed_actions"]) == {"view_definition", "edit"}
    mine = client.post("/api/workflow-access/explain", headers=ben,
                       json={"workflow": "weekly_report", "action": "run"}).json()
    assert mine["subject"] == "ben@example.org" and mine["allowed"] is False
    other = client.post("/api/workflow-access/explain", headers=ben,
                        json={"subject": "ana@example.org", "workflow": "weekly_report", "action": "run"})
    assert other.status_code == 403 and other.json()["detail"]["code"] == "permission_denied"
    for method, path in (("get", "/api/workflow-access"), ("get", "/api/workflow-access/subjects"),
                         ("post", "/api/workflow-access/validate"), ("post", "/api/workflow-access/diff"),
                         ("put", "/api/workflow-access")):
        r = getattr(client, method)(path, headers=ben, **({} if method == "get" else {"json": {"yaml": POLICY}}))
        assert r.status_code == 403 and "manages access" in r.json()["detail"]["message"], path


def test_the_workflow_list_reads_the_files_and_grants_once(client, monkeypatch):
    """#207: the permissions page timed out on a hub with many workflows and
    people, because every workflow × action re-read every workflow file and
    every grant. One request now reads each once."""
    from hubzoid.access import evaluator
    from hubzoid.workflows import access as wf

    ana, ben = who("ana"), who("ben")
    client.put("/api/workflow-access", headers=ana, json={"yaml": POLICY, "expected_revision": 0})
    counts = {"resources": 0, "explicit": 0, "base": 0}

    def counted(name, fn):
        def wrapper(*a, **kw):
            counts[name] += 1
            return fn(*a, **kw)
        return wrapper

    monkeypatch.setattr(wf, "resources", counted("resources", wf.resources))
    monkeypatch.setattr(wf, "explicit", counted("explicit", wf.explicit))
    monkeypatch.setattr(evaluator, "authorize", counted("base", evaluator.authorize))
    items = client.get("/api/workflow-access/resources", headers=ben).json()["items"]
    assert len(items) > 1
    assert counts == {"resources": 1, "explicit": 1, "base": 1}


def test_the_listed_actions_match_one_check_at_a_time(client, hub):  # noqa: F811
    from hubzoid.workflows import access as wf

    ana = who("ana")
    client.put("/api/workflow-access", headers=ana, json={"yaml": POLICY, "expected_revision": 0})
    for email in ("ben@example.org", "ana@example.org", "nobody@example.org", ""):
        for row in wf.resources_with_actions(hub, email):
            assert row["allowed_actions"] == [a for a in wf.ACTIONS
                                              if wf.authorize(hub, email, row["key"], a).allowed]


class _Counter:
    """Counts SQL statements and workflow-file parses while it is open."""

    def __init__(self):
        self.queries = self.parses = 0

    def _count(self, *a, **kw):
        self.queries += 1

    def __enter__(self):
        import sqlalchemy as sa

        from hubzoid.workflows import observe

        self._real = real = observe.definitions

        def parse(*a, **kw):
            self.parses += 1
            return real(*a, **kw)

        observe.definitions = parse
        sa.event.listen(sa.engine.Engine, "before_cursor_execute", self._count)
        return self

    def __exit__(self, *exc):
        import sqlalchemy as sa

        from hubzoid.workflows import observe

        observe.definitions = self._real
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", self._count)


def _people(hub, n):
    gs = access.store_for(hub)
    for i in range(n):
        gs.grant(f"p{i}@example.org", hub.name, "use_hub", actor="test")
        gs.grant(f"p{i}@example.org", hub.name, "workflows_view", actor="test")


@pytest.mark.parametrize("path, who_", [("/api/workflow-access", "ana"), ("/api/workflow-access/resources", "ben")])
def test_both_permission_endpoints_cost_the_same_for_3_or_30_people(client, hub, path, who_):  # noqa: F811
    """#207: the workflow files are parsed once per request, and the number of
    database queries does not grow with the number of people."""
    headers = who(who_)
    client.put("/api/workflow-access", headers=who("ana"), json={"yaml": POLICY, "expected_revision": 0})
    _people(hub, 3)
    client.get(path, headers=headers)   # warm caches (settings, engines)
    with _Counter() as few:
        assert client.get(path, headers=headers).status_code == 200
    _people(hub, 30)
    client.get(path, headers=headers)
    with _Counter() as many:
        body = client.get(path, headers=headers).json()
    # The manager check and the list share one read per request.
    assert few.parses == many.parses == 1
    assert many.queries <= few.queries + 2, (few.queries, many.queries)
    if path == "/api/workflow-access":
        assert {g["subject"] for g in body["effective"]} >= {f"p{i}@example.org" for i in range(30)}


def test_effective_lists_what_the_one_by_one_check_finds(client, hub):  # noqa: F811
    from hubzoid.workflows import access as wf

    client.put("/api/workflow-access", headers=who("ana"), json={"yaml": POLICY, "expected_revision": 0})
    _people(hub, 4)
    gs = access.store_for(hub)
    gs.grant("p1@example.org", hub.name, "workflows_manage", actor="test")
    gs.grant("p2@example.org", hub.name, "schedule_reports", actor="test")
    gs.suspend("p3@example.org", actor="test")
    rows = wf.effective(hub)
    read_through = sorted((r["subject"], r["workflow"], r["action"], r["source"]) for r in rows
                          if r["source"] != "workflow access")
    people = sorted({s for s, _h, _p in gs.list_grants(hub.name) if "@" in s})
    one_by_one = sorted((p, w, a, s) for p in people for w, a, s in wf._legacy(hub, p))
    assert read_through == one_by_one and read_through


def test_workflow_files_are_parsed_again_only_when_they_change(tmp_path, monkeypatch):
    """A listing (catalog, capabilities, access) parses each workflow file once,
    until it changes; names repeated across files are still refused, and each
    caller gets rows it may change."""
    import ast

    from hubzoid.workflows import observe

    hub = tmp_path / "hub"
    for name, body in (("a", "report"), ("b", "report"), ("c", "other")):
        (hub / "workflows" / name).mkdir(parents=True)
        (hub / "workflows" / name / "main.py").write_text(
            f"from hubzoid import workflow\n\n\n@workflow(as_tool=True, surfaces=['web'])\ndef {body}():\n"
            f"    '''{name}.'''\n")
    parses = []
    real = ast.parse
    monkeypatch.setattr(observe.ast, "parse", lambda src, *a, **k: parses.append(1) or real(src, *a, **k))
    first = observe.definitions(hub)
    first[0]["surfaces"].append("chat")
    first[0]["state"] = "changed by a caller"
    again = observe.definitions(hub)
    assert len(parses) == 3 and again == observe.definitions(hub) and len(parses) == 3
    assert [r["error"] for r in again] == [None, "ValueError: duplicate workflow name within hub", None]
    assert again[0]["surfaces"] == ["web"] and "state" not in again[0]
    (hub / "workflows" / "c" / "main.py").write_text("def broken(:\n")
    assert observe.definitions(hub)[2]["error"].startswith("SyntaxError") and len(parses) == 4
