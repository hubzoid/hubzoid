"""Measure every GET endpoint of ``server.build_app()`` on a seeded hub.

Used by ``tests/test_api_read_once.py`` (does any endpoint's work grow with the
size of the hub?) and by hand, for timings:

    python -m tests.api_budget --n 5  --out small.json
    python -m tests.api_budget --n 60 --out large.json --runs 3
    python -m tests.api_budget --compare small.json large.json
    python -m tests.api_budget --trace /portal/api/access --n 30   # SQL by call site

An organization administrator signs in with a real session. ``seed_core``
makes N people, N workflows and N conversations; each ``seed_*.py`` module in
this folder adds its own area's records (``seed(hub, n, ctx) -> params``, and
optionally ``seed_with_client(client, hub, n, ctx) -> params`` to create
through the API). The returned params fill the path parameters of the routes
(``{cid}``, ``{item_id}``...): name a real record, so the endpoint does its
real work instead of answering 404.

Each route gets one warm-up call (caches, engines), then ``runs`` measured
calls. A result holds the status, the median time, and the SQL statements and
file opens of the last call.
"""
from __future__ import annotations

import builtins
import importlib
import io
import json
import logging
import pkgutil
import re
import statistics
import tempfile
import time
from pathlib import Path

ADMIN = "admin@example.org"
SMALL, LARGE = 3, 30
STREAMS = ("/stream", "/events", "/ws", "/run")

WORKFLOW = '''from hubzoid import workflow


@workflow(as_tool=True, schedulable=True)
def report_{i}():
    """Report {i}."""
    return "ok"
'''


class Meter:
    """Counts SQL statements and file opens while on."""

    def __init__(self):
        self.sql = self.opens = 0
        self.on = False
        self._undo = []

    def __enter__(self):
        import sqlalchemy as sa

        import hubzoid

        if (Path(hubzoid.__file__).parent / "read_once.py").is_file():
            from hubzoid.read_once import current
        else:  # a release before read_once: count every thread
            def current():
                return True

        def count(*a, **kw):
            # Only the request's own statements: a background thread (the
            # scheduler, telemetry, a lifespan task) has no request scope.
            if self.on and current() is not None:
                self.sql += 1

        sa.event.listen(sa.engine.Engine, "before_cursor_execute", count)
        self._undo.append(lambda: sa.event.remove(sa.engine.Engine, "before_cursor_execute", count))
        real_open, real_io_open = builtins.open, io.open

        def opened(real):
            def o(*a, **kw):
                if self.on:
                    self.opens += 1
                return real(*a, **kw)
            return o

        builtins.open, io.open = opened(real_open), opened(real_io_open)

        def restore():
            builtins.open, io.open = real_open, real_io_open
        self._undo.append(restore)
        return self

    def __exit__(self, *exc):
        for undo in reversed(self._undo):
            undo()

    def start(self):
        self.sql = self.opens = 0
        self.on = True

    def stop(self):
        self.on = False
        return self.sql, self.opens


def seed_core(hub: Path, n: int, ctx: dict) -> dict:
    from hubzoid import access, migrations
    from hubzoid.auth import users
    from hubzoid.chat import store as cstore
    from hubzoid.db import operational_engine

    migrations.upgrade(operational_engine(hub), "operational")
    gs = access.store_for(hub)
    gs.grant(ADMIN, "*", "manage_access", actor="seed")
    gs.grant(ADMIN, hub.name, "use_hub", actor="seed")
    for i in range(n):
        email = f"p{i}@example.org"
        users.create(hub, email=email, name=f"Person {i}")
        gs.grant(email, hub.name, "use_hub", actor="seed")
        gs.grant(email, hub.name, "workflows_view", actor="seed")
    for i in range(n):
        d = hub / "workflows" / f"wf{i}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "main.py").write_text(WORKFLOW.format(i=i))
    st = cstore.for_hub(hub)
    admin = ctx["admin"]
    cid = None
    for _ in range(n):
        cid = cstore.new_id("c")
        st.create_conversation(conv_id=cid, owner_id=admin.id, owner_email=ADMIN, hub=hub.name,
                               agent=hub.name, title="Seeded")
    return {"hub": hub.name, "hub_id": hub.name, "subject": ADMIN, "domain": "example.org",
            "cid": cid, "conv_id": cid, "chat_id": cid, "workflow": "report_0", "key": "report_0",
            "name": "report_0"}


def seeders():
    here = Path(__file__).parent
    for info in sorted(pkgutil.iter_modules([str(here)]), key=lambda m: m.name):
        if info.name.startswith("seed_"):
            yield info.name, importlib.import_module(f"{__name__}.{info.name}")


def fill(path: str, params: dict) -> str:
    """The route with its path parameters filled. A seed can give one route
    prefix its own values where routes share a name (``{cid}`` is a
    conversation, a hub change, a parity candidate or a channel), and a query
    string: ``params["routes"] = {"/api/parity/": {"cid": 7, "?": "base=1"}}``.
    The longest matching prefix wins."""
    own: dict = {}
    for prefix in sorted((params.get("routes") or {}), key=len):
        if path.startswith(prefix):
            own = {**own, **params["routes"][prefix]}
    values = {**params, **own}
    url = re.sub(r"{([^}]+)}", lambda m: str(values.get(m.group(1).split(":")[0], "x")), path)
    return url + ("?" + own["?"] if own.get("?") else "")


def measure(n: int, *, only: str = "", runs: int = 1, monkeypatch=None, tmp: Path | None = None,
            errors: list | None = None, env: dict | None = None) -> dict:
    """{route path: result} for every GET route on a hub seeded with ``n``."""
    from _pytest.monkeypatch import MonkeyPatch
    from fastapi.testclient import TestClient

    from tests.chat_helpers import make_hub

    own = monkeypatch is None
    mp = MonkeyPatch() if own else monkeypatch
    errors = [] if errors is None else errors
    try:
        root = Path(tmp or tempfile.mkdtemp())
        root.mkdir(parents=True, exist_ok=True)
        hub = make_hub(root, mp, **(env or {}))
        mp.setenv("HUBZOID_AUTH", "true")
        mp.setenv("HUBZOID_TELEMETRY", "off")  # its sender thread's statements would count
        try:  # counts, not time: a slow test machine must not make a request read again
            import hubzoid.read_once as _ro
        except ImportError:  # a release before read_once
            _ro = None
        if hasattr(_ro, "MAX_AGE"):
            mp.setattr(_ro, "MAX_AGE", 3600.0)
        from hubzoid.auth import AuthUser, sessions, users

        acct = users.create(hub, email=ADMIN, name="Admin", role="admin")
        admin = AuthUser(id=acct["id"], email=ADMIN, name="Admin", role="admin", method="password")
        token = sessions.create_session(hub, admin, method="password")
        ctx = {"admin": admin, "token": token, "monkeypatch": mp}
        params = seed_core(hub, n, ctx)
        mods = list(seeders())
        params["routes"] = {}

        def merge(more: dict) -> None:
            params["routes"].update(more.pop("routes", None) or {})
            params.update(more)

        for name, mod in mods:
            try:
                merge(mod.seed(hub, n, ctx) or {})
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{name}.seed: {exc!r}")
        from hubzoid.server import build_app

        app = build_app()
        # A seed that read the chat settings before the app registered its
        # features' sections (search, sharing, feedback) kept a document
        # without them: start from a fresh read.
        from hubzoid.chat import config as chat_config

        chat_config._services.clear()
        out: dict = {}
        pattern = re.compile(only) if only else None
        headers = {"Origin": "http://testserver"}
        with TestClient(app, raise_server_exceptions=False) as client, Meter() as meter:
            client.cookies.set(sessions.SESSION_COOKIE, token)
            for name, mod in mods:
                if hasattr(mod, "seed_with_client"):
                    try:
                        merge(mod.seed_with_client(client, hub, n, ctx) or {})
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"{name}.seed_with_client: {exc!r}")
            for route in app.routes:
                if "GET" not in (getattr(route, "methods", None) or ()):
                    continue
                path = route.path
                if pattern and not pattern.search(path):
                    continue
                if any(path.endswith(s) or f"{s}/" in path for s in STREAMS) and "export" not in path:
                    out[path] = {"skipped": "stream"}
                    continue
                url = fill(path, params)
                try:
                    if client.get(url, headers=headers).status_code == 422 and "?" not in url:
                        url += f"?hub={params['hub']}"
                        client.get(url, headers=headers)
                    times = []
                    for _ in range(max(1, runs)):
                        meter.start()
                        t = time.perf_counter()
                        resp = client.get(url, headers=headers)
                        times.append((time.perf_counter() - t) * 1000)
                        sql, opens = meter.stop()
                    out[path] = {"url": url, "status": resp.status_code,
                                 "ms": round(statistics.median(times), 1), "sql": sql, "opens": opens}
                except Exception as exc:  # noqa: BLE001
                    meter.stop()
                    out[path] = {"url": url, "error": repr(exc)[:300]}
        return out
    finally:
        if own:
            mp.undo()


def trace(path: str, n: int, top: int = 15) -> str:
    """The SQL statements one GET route runs on a hub seeded with ``n``,
    grouped by statement and call site, most repeated first."""
    import collections
    import traceback

    import sqlalchemy as sa

    seen: collections.Counter = collections.Counter()
    state = {"on": False}

    def count(conn, cursor, statement, *a):
        if not state["on"]:
            return
        stack = [f"{f.filename.rsplit('/hubzoid/', 1)[-1]}:{f.lineno} {f.name}"
                 for f in traceback.extract_stack() if "/hubzoid/" in f.filename and "/tests/" not in f.filename]
        seen[(re.sub(r"\s+", " ", statement)[:150], " <- ".join(reversed(stack[-7:])))] += 1

    real_start = Meter.start

    def start(self):
        seen.clear()
        state["on"] = True
        real_start(self)

    sa.event.listen(sa.engine.Engine, "before_cursor_execute", count)
    Meter.start = start
    try:
        measure(n, only="^" + re.escape(path) + "$", runs=1)
    finally:
        Meter.start = real_start
        sa.event.remove(sa.engine.Engine, "before_cursor_execute", count)
    return "\n".join(f"{v:4}x {stmt}\n        {where}" for (stmt, where), v in seen.most_common(top))


def compare(small: dict, large: dict, top: int = 60) -> str:
    rows = []
    for path, b in large.items():
        a = small.get(path, {})
        if "ms" in b and "ms" in a:
            rows.append((b["ms"], path, a, b))
    rows.sort(key=lambda r: r[0], reverse=True)
    lines = [f"{'endpoint':62} {'status':>7} {'ms':>13} {'sql':>9} {'files':>9}"]
    for _ms, path, a, b in rows[:top]:
        lines.append(f"{path[:62]:62} {a['status']:>3}/{b['status']:<3} {a['ms']:>6}/{b['ms']:<6} "
                     f"{a['sql']:>4}/{b['sql']:<4} {a['opens']:>4}/{b['opens']:<4}")
    return "\n".join(lines)


def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(prog="python -m tests.api_budget")
    ap.add_argument("--n", type=int, default=SMALL)
    ap.add_argument("--out")
    ap.add_argument("--only", default="")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--compare", nargs=2, metavar=("SMALL", "LARGE"))
    ap.add_argument("--top", type=int, default=60)
    ap.add_argument("--database-url", default="", help="measure on this database (Postgres)")
    ap.add_argument("--trace", metavar="ROUTE", help="print the SQL one route runs, by call site")
    args = ap.parse_args(argv)
    if args.trace:
        logging.disable(logging.CRITICAL)
        print(trace(args.trace, args.n, args.top))
        return
    if args.compare:
        a, b = (json.loads(Path(p).read_text())["results"] for p in args.compare)
        print(compare(a, b, args.top))
        return
    logging.disable(logging.CRITICAL)
    errors: list = []
    env = {"DATABASE_URL": args.database_url} if args.database_url else None
    res = measure(args.n, only=args.only, runs=args.runs, errors=errors, env=env)
    for e in errors:
        print("seed error:", e)
    ok = [r for r in res.values() if "ms" in r]
    print(f"{len(res)} GET routes, {len(ok)} measured, {sum(r['status'] < 400 for r in ok)} answered 2xx/3xx")
    if args.out:
        Path(args.out).write_text(json.dumps({"n": args.n, "results": res}, indent=1))
