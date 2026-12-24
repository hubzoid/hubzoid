"""`hubzoid deploy init|verify` (HUB-37): provider files for a hosted hub, and
a check of a deployment from outside. The public health check says nothing
about the hub."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from hubzoid import cli
from hubzoid.deploy import scaffold, verify

ROOT = Path(__file__).resolve().parents[1]


def _hub(tmp_path: Path) -> Path:
    hub = tmp_path / "desk"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("---\nname: desk\ndescription: d\n---\nHelp.\n")
    return hub


def test_a_folder_name_that_cannot_name_the_image_folder_is_refused(tmp_path):
    hub = tmp_path / "Desk Hub"
    hub.mkdir()
    (hub / "AGENTS.md").write_text("---\nname: desk\ndescription: d\n---\nHelp.\n")
    with pytest.raises(scaffold.ScaffoldError, match="Rename the folder"):
        scaffold.write(hub, "railway")
    assert not (hub / "Dockerfile").exists()


@pytest.mark.parametrize("provider", ["railway", "maritime"])
def test_init_writes_the_provider_files_and_never_replaces_without_force(tmp_path, provider):
    hub = _hub(tmp_path)
    written = scaffold.write(hub, provider, image="ghcr.io/hubzoid/hubzoid:9.9.9")
    assert {w.path: w.action for w in written} == {
        "Dockerfile": "created", ".dockerignore": "created",
        f"deploy/{provider}/README.md": "created", f"deploy/{provider}/env.example": "created"}
    dockerfile = (hub / "Dockerfile").read_text()
    assert ("FROM ghcr.io/hubzoid/hubzoid:9.9.9\nCOPY . /hubs/desk\nWORKDIR /hubs/desk\n"
            "ENV HUBZOID_DATA_DIR=/data\n") in dockerfile   # keeps the hub's name
    assert "\nUSER hubzoid\nHEALTHCHECK " in dockerfile and dockerfile.endswith('CMD ["run", "/hubs/desk"]\n')
    ignored = (hub / ".dockerignore").read_text().splitlines()
    assert {"**/.env", "**/.hubzoid", "**/.openwebui-data", "**/secret.key", "**/*.db", "output/", ".git/"} <= set(ignored)
    assert "HUBZOID_AUTH=true" in (hub / "deploy" / provider / "env.example").read_text()
    assert {w.action for w in scaffold.write(hub, provider, image="ghcr.io/hubzoid/hubzoid:9.9.9")} == {"unchanged"}
    (hub / "Dockerfile").write_text("FROM mine\n")
    with pytest.raises(scaffold.ScaffoldError, match="Dockerfile"):
        scaffold.write(hub, provider)
    assert (hub / "Dockerfile").read_text() == "FROM mine\n"                       # nothing written
    assert "replaced" in {w.action for w in scaffold.write(hub, provider, force=True)}


def test_init_refuses_a_folder_that_is_not_a_hub_and_an_unknown_provider(tmp_path):
    with pytest.raises(scaffold.ScaffoldError, match="not a hub"):
        scaffold.write(tmp_path, "railway")
    with pytest.raises(scaffold.ScaffoldError, match="Unknown provider"):
        scaffold.write(_hub(tmp_path), "heroku")
    r = CliRunner().invoke(cli.app, ["deploy", "init", "heroku", str(tmp_path / "desk"), "--json"])
    assert r.exit_code == 2 and json.loads(r.output)["detail"]["code"] == "invalid_request"


@pytest.mark.parametrize("provider", ["railway", "maritime"])
def test_the_docs_pages_are_the_templates(provider):
    page = (ROOT / "docs" / "deploy" / f"{provider}.md").read_text()
    rendered = scaffold.render(provider, image="ghcr.io/hubzoid/hubzoid:<version>")[f"deploy/{provider}/README.md"]
    assert page.split("-->\n\n", 1)[1] == rendered      # edit the template, then regenerate the page
    assert "Not yet verified" in rendered


def test_the_aws_template_left_the_package_and_says_where_it_is(tmp_path):
    with pytest.raises(scaffold.ScaffoldError, match="hubzoid==2.2.1 deploy init aws"):
        scaffold.write(_hub(tmp_path), "aws")
    assert not list(tmp_path.rglob("stack.yaml"))
    r = CliRunner().invoke(cli.app, ["deploy", "init", "aws", str(tmp_path / "desk"), "--json"])
    assert r.exit_code == 2 and "docs/deploy/aws.md" in json.loads(r.output)["detail"]["message"]
    assert "uvx hubzoid==2.2.1 deploy init aws" in (ROOT / "docs" / "deploy" / "aws.md").read_text()


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------
def _client(answers: dict) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        status, body = answers.get(request.url.path, (404, {"detail": "not found"}))
        return httpx.Response(status, json=body)

    return httpx.Client(transport=httpx.MockTransport(handler))


GOOD = {"/healthz": (200, {"status": "ok"}),
        "/api/auth/session": (200, {"mode": "accounts", "authenticated": False,
                                    "public_origin": "https://hub.example.com"}),
        "/api/conversations": (401, {"detail": "unauthenticated"})}


def _verify(answers, url="https://hub.example.com", **kw):
    return {r.id: r for r in verify.run(url, client=_client(answers), attempts=1, **kw)}


def test_verify_passes_a_ready_deployment():
    results = _verify(GOOD)
    assert [r.id for r in results.values()] == ["https", "health", "sign_in", "data", "public_url"]
    assert all(r.status == "ok" for r in results.values())


@pytest.mark.parametrize("change,check", [
    ({"/healthz": (200, {"status": "ok", "hub": "desk", "model": "claude-local"})}, "health"),
    ({"/api/auth/session": (200, {"mode": "local", "public_origin": "https://hub.example.com"})}, "sign_in"),
    ({"/api/conversations": (200, {"items": []})}, "data"),
    ({"/api/conversations": (404, {"detail": "not found"})}, "data"),           # never confirmed: not ready
    ({"/api/auth/session": (200, {"mode": "accounts", "public_origin": "https://old.example.com"})}, "public_url"),
    ({"/api/auth/session": (200, {"mode": "accounts", "public_origin": None})}, "public_url"),
])
def test_verify_names_what_is_not_ready(change, check):
    results = _verify({**GOOD, **change})
    assert results[check].status == "fail" and results[check].fix


def test_verify_plain_http_and_an_unreachable_address():
    assert _verify(GOOD, "http://hub.example.com")["https"].status == "fail"
    assert _verify(GOOD, "http://hub.example.com", allow_http=True)["https"].status == "warn"

    def down(request):
        raise httpx.ConnectError("refused")

    results = {r.id: r for r in verify.run("https://hub.example.com", attempts=1,
                                           client=httpx.Client(transport=httpx.MockTransport(down)))}
    assert results["health"].status == "fail" and "No answer" in results["health"].summary
    with pytest.raises(ValueError, match="address only"):
        verify.origin("https://user:pw@hub.example.com/app")


def test_the_public_health_check_says_nothing_about_the_hub(monkeypatch):
    from starlette.testclient import TestClient

    from hubzoid import edge

    real_client, up = httpx.AsyncClient, {"ok": True}

    def bridge(request):
        if not up["ok"]:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, json={"status": "ok", "hub": "desk", "agent": "Desk", "model": "claude-local"})

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(bridge)))
    route = edge.EdgeRoute("/b/sales", "http://bridge", strip_prefix="/b/sales")
    with TestClient(edge.build_edge_app(default_base="http://bridge", routes=[route])) as client:
        for path in ("/healthz", "/b/sales/healthz"):                 # a gateway hub's too
            r = client.get(path)
            assert r.status_code == 200 and r.json() == {"status": "ok"}, path
        up["ok"] = False
        # The root check is the edge's own: it answers while no bridge does.
        # A hub's own check says that hub is down.
        r = client.get("/healthz")
        assert r.status_code == 200 and r.json() == {"status": "ok"}
        r = client.get("/b/sales/healthz")
        assert r.status_code == 503 and r.json() == {"status": "unavailable"}


def test_the_session_names_the_public_address(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from tests.chat_helpers import build_app, make_hub

    make_hub(tmp_path, monkeypatch, HUBZOID_PUBLIC_URL="https://hub.example.com/b/sales")   # a gateway's bridge
    with TestClient(build_app()) as client:
        assert client.get("/api/auth/session").json()["public_origin"] == "https://hub.example.com"


def test_the_edges_readyz_is_its_own_and_a_hubs_asks_that_hub(tmp_path, monkeypatch):
    """The load balancer in front of the one edge asks /readyz. A hub that is
    down or answers 503 (an older bridge mid-upgrade) must not take the edge out
    of rotation: the edge answers for itself and asks no hub. /b/<slug>/readyz
    and /b/<slug>/healthz ask that hub's bridge, never the first hub's. The
    routes are the gateway's own, a local hub and one run as its own service."""
    from starlette.testclient import TestClient

    from hubzoid import edge, gateway

    real_client, asked = httpx.AsyncClient, []
    answers = {"desk": 200, "sales": 503}

    def bridge(request):
        host = request.url.host if request.url.host != "127.0.0.1" else "desk"
        asked.append((host, request.url.path))
        if answers[host] is None:
            raise httpx.ConnectError("refused")
        return httpx.Response(answers[host], json={"status": "ok" if answers[host] == 200 else "not_ready"})

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(bridge)))
    (tmp_path / "desk").mkdir()
    (tmp_path / "sales").mkdir()
    plan = gateway.GatewayPlan(backends=(
        gateway.GatewayBackend(tmp_path / "desk", "desk", 8001, "k", "desk"),
        gateway.GatewayBackend(tmp_path / "sales", "sales", 0, "k", "sales", upstream="http://sales:8000")))
    routes = edge._routes_from(plan.edge_routes())
    app = edge.build_edge_app(default_base="http://127.0.0.1:8001", routes=routes,
                              default_fallbacks=("http://sales:8000",))
    with TestClient(app) as client:
        answers["desk"] = None                                     # the first hub is down too
        r = client.get("/readyz")
        assert r.status_code == 200 and r.json() == {"status": "ok"}
        assert client.head("/readyz").status_code == 200
        assert asked == []
        answers["desk"] = 200
        r = client.get("/b/sales/readyz")                         # that hub, not the first one
        assert r.status_code == 503 and r.json() == {"status": "unavailable"}
        assert asked == [("sales", "/readyz")]
        assert client.get("/b/desk/readyz").status_code == 200
        assert asked[-1] == ("desk", "/readyz")
        assert client.get("/b/sales/healthz").status_code == 503
        assert asked[-1] == ("sales", "/healthz")
        assert client.get("/b/nobody/readyz").status_code == 404  # a slug the edge does not serve
        assert client.get("/healthz").status_code == 200           # the first hub answers


def test_a_stopped_hubs_check_answers_503_without_asking(tmp_path, monkeypatch):
    import json as _json

    from starlette.testclient import TestClient

    from hubzoid import edge

    real_client, asked = httpx.AsyncClient, []

    def bridge(request):
        asked.append(request.url.path)
        return httpx.Response(200, json={"status": "ok"})

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(bridge)))
    table = tmp_path / "routes.json"
    table.write_text(_json.dumps({"default": "http://desk", "routes": [
        {"prefix": "/b/sales/api", "upstream": "http://sales", "strip_prefix": "/b/sales", "hub": "sales"}],
        "states": {"sales": "stopped"}}))
    app = edge.build_edge_app(default_base="http://desk", routes=[], table_file=str(table))
    with TestClient(app) as client:
        assert client.get("/b/sales/readyz").status_code == 503
        assert asked == []


def test_a_hubs_check_follows_the_route_its_requests_take(monkeypatch):
    """Two routes may strip the same /b/<slug> (a slug two folders share). The
    check asks the bridge the hub's own requests reach, the first route's, not
    any bridge under that prefix."""
    from starlette.testclient import TestClient

    from hubzoid import edge

    real_client = httpx.AsyncClient

    def bridge(request):
        return httpx.Response(503 if request.url.host == "first" else 200, json={})

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(bridge)))
    routes = [edge.EdgeRoute("/b/sales/api", "http://first", strip_prefix="/b/sales", hub="sales"),
              edge.EdgeRoute("/b/sales/artifacts", "http://second", strip_prefix="/b/sales", hub="sales")]
    with TestClient(edge.build_edge_app(default_base="http://desk", routes=routes)) as client:
        assert client.get("/b/sales/readyz").status_code == 503


def test_the_root_checks_are_the_edges_own_even_with_an_explicit_route(monkeypatch):
    from starlette.testclient import TestClient

    from hubzoid import edge

    real_client = httpx.AsyncClient

    def bridge(request):
        return httpx.Response(503 if request.url.host == "dedicated" else 200, json={})

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(bridge)))
    routes = [edge.EdgeRoute("/healthz", "http://dedicated")]
    with TestClient(edge.build_edge_app(default_base="http://desk", routes=routes)) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200
