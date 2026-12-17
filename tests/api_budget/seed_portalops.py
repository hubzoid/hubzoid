"""Runs, schedules, reports, work items and the other Console operations pages:
N of each, so their per-item reads show up as growth.

Made straight in the stores (a run is a DBOS ``workflow_status`` row, a
schedule a ``hz_personal_schedules`` row): nothing starts a workflow."""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

from sqlalchemy import text

from . import ADMIN

PROFILE = ("version: 1\nimage:\n  base: hubzoid-default\nresources: {cpus: 1, memory_mib: 512, pids: 128}\n"
           "network:\n  setup: {mode: deny_all}\nlifecycle: {idle_stop_seconds: 60, max_lifetime_seconds: 600}\n")
SANDBOX_DEPLOYMENT = ("version: 1\nsandbox:\n  enabled: true\n  default_provider: local\n  providers:\n"
                      "    local:\n      kind: docker\n")


def seed(hub: Path, n: int, ctx: dict) -> dict:
    from hubzoid import access, db
    from hubzoid.artifacts import series as series_lib

    admin = ctx["admin"]
    key = hub.name.lower()
    gs = access.store_for(hub)
    gs.upsert_identity(email=ADMIN, owui_id=admin.id, display="Admin")   # as signing in does
    for perm in ("workflows_view", "workflows_manage", "schedule_reports", "share_public_links"):
        gs.grant(ADMIN, key, perm, actor="seed")
    eng = db.operational_engine(hub)
    v: dict = {}
    v.update(_reports(hub, key, n, admin, ctx))
    v.update(_schedules(hub, key, n, admin, eng))
    _runs(hub, key, n, admin, v["schedule_id"])
    v.update(_work(hub, key, n, eng))
    v.update(_apps(hub, key, n, eng))
    v.update(_connect(hub, key, n, admin))
    _usage(key, n, eng)
    _webhooks(hub, key, n)
    v.update(_evals(hub, n))
    _connectors(hub, n)
    on_hub = f"hub={key}"
    work = "/portal/api/hubs/{hub}/"
    # Per route, so these names never stand for another group's records.
    return {"routes": {
        "/portal/artifacts/": {"artifact_id": v["artifact_id"]},
        "/portal/p/": {"artifact_id": v["artifact_id"]},
        "/portal/latest/": {"key": v["key"], "ref": series_lib.owner_ref(ADMIN)},
        "/portal/series/": {"series_id": v["series_id"]},
        "/portal/r/": {"token": v["token"]},
        "/portal/api/schedules/": {"schedule_id": v["schedule_id"], "?": on_hub},
        "/portal/api/my/schedules/": {"schedule_id": v["schedule_id"], "?": on_hub},
        "/portal/api/evals/runs/": {"stamp": v["stamp"], "?": on_hub},
        work + "work-items/": {"item_id": v["item_id"], "doc_id": v["doc_id"]},
        work + "operations/": {"op_id": v["op_id"]},
        work + "sandboxes/": {"sandbox_id": v["sandbox_id"]},
        work + "apps/": {"instance_id": v["instance_id"]},
        "/portal/api/apps/sandbox": {"?": "parent=http://localhost:3080"},
        "/portal/api/apps/sandbox/frame.html": {"?": "origin=http://localhost:3080"},
        "/portal/connect/": {"jid": v["jid"]},
    }}


def seed_with_client(client, hub: Path, n: int, ctx: dict) -> dict:
    """A public link's view cookie, so /portal/p/<id>/... serve the file."""
    token = ctx.get("portalops_link")
    if token:
        r = client.post("/portal/p/open", json={"token": token}, headers={"Origin": "http://testserver"})
        r.raise_for_status()
    return {}


def _reports(hub: Path, key: str, n: int, admin, ctx: dict) -> dict:
    """N team and N personal report series (each with a copy), N plain
    artifacts, a company link and a public link."""
    from hubzoid import artifacts as arts
    from hubzoid.artifacts import series as series_lib

    src = hub / ".hubzoid" / "seed-report.html"
    src.parent.mkdir(parents=True, exist_ok=True)
    team = mine = plain = None
    for i in range(n):
        src.write_text(f"<h1>Report {i}</h1>")
        team = arts.publish(hub, hub=key, owner=ADMIN, owner_account=admin.id, source=src,
                            title=f"Team {i}", workflow=f"report_{i}", run_id=f"run-t{i}",
                            audience="hub", key=f"rep{i}", series={"scope": "team"})
        mine = arts.publish(hub, hub=key, owner=ADMIN, owner_account=admin.id, source=src,
                            title=f"Mine {i}", workflow=f"report_{i}", run_id=f"run-p{i}",
                            key=f"rep{i}", series={"scope": "personal"})
        plain = arts.publish(hub, hub=key, owner=ADMIN, owner_account=admin.id, source=src,
                             title=f"Plain {i}", audience="people",
                             share_with=[f"p{j}@example.org" for j in range(min(n, 5))])
    token = series_lib.domain_on(hub, series_lib.get(hub, team["series_id"]), ADMIN)
    link = arts.create_link(hub, arts.get(hub, plain["id"]), ADMIN)
    ctx["portalops_link"] = link["url"].rsplit("#", 1)[1]
    return {"artifact_id": plain["id"], "series_id": mine["series_id"], "token": token, "key": f"rep{n - 1}"}


def _schedules(hub: Path, key: str, n: int, admin, eng) -> dict:
    """N schedules of the admin's and one of each person's."""
    from hubzoid.workflows import personal

    cols = personal._COLS  # noqa: SLF001 — seeding the table directly
    now = time.time()
    owners = [(ADMIN, admin.id)] * n + [(f"p{i}@example.org", None) for i in range(n)]
    with eng.begin() as c:
        for i, (owner, account) in enumerate(owners):
            c.execute(text(
                f"INSERT INTO hz_personal_schedules ({cols}) VALUES (:id, :hub, :wf, :owner, :acct, :name, "
                "'{}', 'daily at 09:00', 'UTC', 'active', NULL, NULL, :next, NULL, NULL, 'succeeded', "
                ":t, NULL, 0, :t, :t, NULL)"),
                {"id": f"psseed{i:04d}", "hub": key, "wf": f"report_{i % n}", "owner": owner, "acct": account,
                 "name": f"Schedule {i}", "next": now + 3600, "t": now - i})
    return {"schedule_id": "psseed0000"}


def _runs(hub: Path, key: str, n: int, admin, schedule_id: str) -> dict:
    """N plain runs, N runs of one schedule and N of the admin's own "Run for
    me" runs, in the hub's DBOS system database."""
    import sqlalchemy as sa
    from dbos import DBOSClient
    from dbos._serialization import DefaultSerializer

    from hubzoid import db
    from hubzoid.workflows.personal import tool_run_prefix
    from hubzoid.workflows.runtime import _app_name

    app = _app_name(hub.name)
    client = DBOSClient(system_database_url=db.dbos_url(hub), application_name=app,
                        retry_connection_errors=False)
    ser = DefaultSerializer()
    sd = client._sys_db  # noqa: SLF001 — seeding, as tests/test_runs_cross_agent.py does
    try:
        sd.run_migrations()
        t = int(time.time() * 1000)
        env = {"trigger": "tool", "scope": "personal", "acts_as": ADMIN, "acts_as_account": admin.id}
        rows = []
        for i in range(n):
            rows += [
                (f"run-{i}", f"report_{i}", None),
                (f"ps-{schedule_id}-{i}", f"report_{i}", None),
                (tool_run_prefix(f"report_{i}", ADMIN, admin.id) + str(i), f"report_{i}",
                 ser.serialize({"args": (None, None, env), "kwargs": {}})),
            ]
        with sd.engine.begin() as conn:
            for j, (wid, name, inputs) in enumerate(rows):
                conn.execute(sa.text(
                    "INSERT INTO workflow_status (workflow_uuid, status, name, application_name, created_at, "
                    "updated_at, completed_at, started_at_epoch_ms, inputs, output, recovery_attempts) "
                    "VALUES (:id, 'SUCCESS', :name, :app, :t, :t, :t, :t, :inputs, :out, 0)"),
                    {"id": wid, "name": name, "app": app, "t": t - j, "inputs": inputs,
                     "out": ser.serialize({"answer": "ok"})})
    finally:
        client.destroy()


def _work(hub: Path, key: str, n: int, eng) -> dict:
    """N work items of the admin's, N operations, and on one item N station
    calls (half in a sandbox) and N handoffs; N sandboxes, N sandbox
    profiles and N budget reservations."""
    from hubzoid import budgets, secretbox
    from hubzoid.sandbox import config as sb_config
    from hubzoid.work_items import store as wi_store

    wi_store.engine(hub)
    (hub / sb_config.DEPLOYMENT_FILE).write_text(SANDBOX_DEPLOYMENT)
    (hub / sb_config.PROFILE_DIR).mkdir(exist_ok=True)
    for i in range(n):
        (hub / sb_config.PROFILE_DIR / f"box{i}.yaml").write_text(PROFILE)
    (hub / "budgets.yaml").write_text("version: 1\n")
    now = time.time()
    item_id = op_id = doc_id = sandbox_id = None
    with eng.begin() as c:
        for i in range(n):
            item_id = f"wi{i:04d}{uuid.uuid4().hex[:8]}"
            wi_store.insert_item(c, id=item_id, hub=key, logical_key=f"seed:{i}", generation=1,
                                 workflow="report_0", route="answer", route_json={}, state="running", requester=ADMIN,
                                 input_digest="sha256:" + "0" * 64,
                                 origin_json={"source": "api", "surface": "console"}, execution=1,
                                 input_json={"input": {"i": i}}, cancel_requested=0)
            op_id = f"op{i:04d}{uuid.uuid4().hex[:8]}"
            c.execute(text(
                "INSERT INTO hz_operations (id, hub, logical_key, item_id, generation, stage, name, action, "
                "mode, recovery, target_json, args_digest, payload_enc, state, requester, workflow, revision, "
                "created, updated) VALUES (:id, :h, :k, :item, 1, 'plan', 'send', 'send', 'approve', 'manual', "
                "'{}', :d, :p, 'awaiting_approval', :r, 'report_0', 1, :t, :t)"),
                {"id": op_id, "h": key, "k": f"op:{i}", "item": item_id, "d": "sha256:" + "0" * 64,
                 "r": ADMIN, "t": now + i, "p": secretbox.encrypt_json(hub, {"to": f"p{i}@example.org"})})
        for i in range(n):
            call_id = str(uuid.uuid4())
            boxed = i % 2 == 0
            c.execute(text(
                "INSERT INTO hz_station_calls (id, hub, item_id, generation, stage, revision_no, agent, "
                "definition_digest, definition_json, message_digest, message, status, attempts_json, "
                "revision, created, updated) VALUES (:id, :h, :i, 1, :s, 1, 'coder', 'd', :dj, 'm', 'go', "
                "'succeeded', '[]', 1, :t, :t)"),
                {"id": call_id, "h": key, "i": item_id, "s": f"stage{i}", "t": now + i,
                 "dj": json.dumps({"engine": "claude-local", "sandbox": "box0" if boxed else None})})
            doc_id = str(uuid.uuid4())
            c.execute(text(
                "INSERT INTO hz_handoffs (id, hub, item_id, generation, call_id, producer_key, kind, title, "
                "markdown, sha256, characters, created_by, created) VALUES (:id, :h, :i, 1, :c, :p, "
                "'analysis', :title, '# notes', 'sha256:x', 7, :by, :t)"),
                {"id": doc_id, "h": key, "i": item_id, "c": call_id, "p": uuid.uuid4().hex,
                 "title": f"Notes {i}", "by": ADMIN, "t": now + i})
            sandbox_id = f"sb{i:04d}{uuid.uuid4().hex[:8]}"
            c.execute(text(
                "INSERT INTO hz_sandboxes (id, hub, deployment, owner_kind, owner_id, item_id, profile_id, "
                "profile_digest, profile_json, provider_binding, provider_kind, state, created_by, created, "
                "lifetime_deadline, revision, updated) VALUES (:id, :h, 'seed', :ok, :oid, :item, 'box0', 'd', "
                "'{}', 'local', 'docker', 'stopped', :by, :t, :t, 1, :t)"),
                {"id": sandbox_id, "h": key, "ok": "station_call" if boxed else "work_item",
                 "oid": call_id if boxed else item_id, "item": item_id, "by": ADMIN, "t": now + i})
            c.execute(text(
                "INSERT INTO hz_budget_reservations (id, hub, run_id, item_id, model, cost_usd, output_tokens, "
                "month, state, created) VALUES (:id, :h, :r, :i, 'm', 0.01, 10, :m, 'open', :t)"),
                {"id": uuid.uuid4().hex, "h": hub.name, "r": f"run-{i}", "i": item_id, "t": now,
                 "m": budgets._month_key()})
    return {"item_id": item_id, "op_id": op_id, "doc_id": doc_id, "sandbox_id": sandbox_id}


def _apps(hub: Path, key: str, n: int, eng) -> dict:
    """N card instances the admin asked for."""
    from hubzoid.apps import cards

    instance_id = None
    with eng.begin() as c:
        for i in range(n):
            instance_id = str(uuid.uuid4())
            c.execute(text(
                "INSERT INTO hz_app_instances (id, hub, card_id, kind, server_id, tool, config_revision, "
                "resource_sha256, requester, surface, arguments_json, result_json, text, created) VALUES "
                "(:id, :h, 'orders', 'table', 's', 'order_summary', 1, 'x', :r, 'web', '{}', '{}', 'ok', :t)"),
                {"id": instance_id, "h": cards.hub_key(hub), "r": ADMIN, "t": time.time() + i})
    return {"instance_id": instance_id}


def _connect(hub: Path, key: str, n: int, admin) -> dict:
    """N connect links for the admin."""
    from hubzoid.connect_journey import store

    jid = None
    for i in range(n):
        jid = store.new_id()
        store.create(hub, jid=jid, hub=key, subject=ADMIN, surface="web", chat_id=None, handle=None,
                     app=f"app{i}", provider="none", provider_ref=None, ttl=3600, account=admin.id)
    return {"jid": jid}


def _usage(key: str, n: int, eng) -> None:
    """The admin's and N people's model calls."""
    now = time.time()
    with eng.begin() as c:
        for i in range(n):
            for who in (ADMIN, f"p{i}@example.org"):
                c.execute(text(
                    "INSERT INTO hz_usage (ts, hub, surface, kind, subject, chat_id, model, input_tokens, "
                    "output_tokens, cost_usd, status, duration_ms, origin) VALUES (:t, :h, 'web', 'chat', :s, "
                    ":c, 'm', 10, 5, 0.01, 'ok', 100, 'chat')"),
                    {"t": now - i * 60, "h": key, "s": who, "c": f"c{i}"})


def _webhooks(hub: Path, key: str, n: int) -> None:
    """N webhooks with finished deliveries (an open one would be picked up by
    the boot reconciler while measuring)."""
    from hubzoid.workflows import events

    lines = ["webhooks:"] + [f"  hook{i}:\n    verify: header" for i in range(n)]
    (hub / "workflows" / "settings.yaml").write_text("\n".join(lines) + "\n")
    now = time.time()
    with events._engine(hub).begin() as c:  # noqa: SLF001
        for i in range(n):
            for state in ("succeeded", "failed", "failed"):
                c.execute(text(
                    "INSERT INTO hz_workflow_events (id, hub, webhook, workflow, digest, payload, state, "
                    "created, updated, attempt, redrive, version, error) VALUES (:id, :h, :w, 'report_0', "
                    ":d, '', :s, :t, :t, 1, 0, 1, :e)"),
                    {"id": uuid.uuid4().hex, "h": key, "w": f"hook{i}", "d": uuid.uuid4().hex, "s": state,
                     "t": now - i, "e": "boom" if state == "failed" else None})


def _evals(hub: Path, n: int) -> dict:
    """N eval cases and N saved runs of them."""
    from hubzoid.evals import report
    from hubzoid.evals.results import CaseResult, SuiteResult

    folder = hub / "evals"
    folder.mkdir(exist_ok=True)
    for i in range(n):
        (folder / f"case{i}.md").write_text(f"---\ncontains: [pong]\n---\nsay pong {i}\n")
    path = None
    for i in range(n):
        suite = SuiteResult(hub=hub.name, cases=[CaseResult(name=f"case{j}") for j in range(n)],
                            started_at="2026-01-01T00:00:00", finished_at="2026-01-01T00:00:01", model="m")
        path = report.save(hub, suite, stamp=f"20260101_{i:06d}")
    return {"stamp": path.stem}


def _connectors(hub: Path, n: int) -> None:
    """N connectors and N MCP servers in the hub folder."""
    from hubzoid.connectors import registry

    for i in range(n):
        registry.create(hub, {"id": f"conn{i}", "name": f"Conn {i}", "url": f"https://c{i}.example.com/mcp",
                              "auth_type": "none"}, actor=ADMIN)
    servers = {f"srv{i}": {"url": f"https://s{i}.example.com/mcp", "headers": {"X": f"${{TOKEN_{i}}}"}}
               for i in range(n)}
    (hub / "connectors").mkdir(exist_ok=True)
    (hub / "connectors" / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
