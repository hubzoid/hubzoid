"""Tests for the edge router (issue #1: artifact downloads via the public port).

Unit tests cover the routing predicate + header filtering. The integration
test stands up real loopback servers — a mock bridge, a mock Open WebUI (with
an SSE endpoint and a websocket echo), and the real edge in front — and proves
that /artifacts reaches the bridge, everything else reaches OWUI, SSE streams
through, and websockets relay.
"""
from __future__ import annotations

import asyncio
import socket
import threading
import time

import httpx
import pytest
import uvicorn
import websockets
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

from hubzoid import edge


# ---------------------------------------------------------------------------
# Unit: routing table + header filters
# ---------------------------------------------------------------------------
_ARTIFACTS = (edge.EdgeRoute(prefix="/artifacts", upstream="http://bridge"),)


@pytest.mark.parametrize("path,to_bridge", [
    ("/artifacts", True),
    ("/artifacts/chat-1/report.json", True),
    ("/artifactshack", False),       # prefix must be a full segment
    ("/v1/chat/completions", False),
    ("/uploads/chat-1/x", False),
    ("/healthz", False),
    ("/", False),
    ("/some/owui/page", False),
])
def test_single_hub_only_artifacts_to_bridge(path, to_bridge):
    upstream, fwd = edge._forward_target(path, _ARTIFACTS, "http://owui")
    assert upstream == ("http://bridge" if to_bridge else "http://owui")
    # No strip in the single-hub case: the path passes through unchanged.
    assert fwd == path


def test_gateway_strip_prefix_rewrites_artifact_path():
    routes = (
        edge.EdgeRoute(prefix="/b/sales/artifacts", upstream="http://bridge-sales", strip_prefix="/b/sales"),
        edge.EdgeRoute(prefix="/b/support/artifacts", upstream="http://bridge-support", strip_prefix="/b/support"),
    )
    up, fwd = edge._forward_target("/b/sales/artifacts/chat-9/report.json", routes, "http://owui")
    assert up == "http://bridge-sales"
    assert fwd == "/artifacts/chat-9/report.json"        # bridge sees its native path
    # Other hub's prefix lands on its own bridge.
    up2, fwd2 = edge._forward_target("/b/support/artifacts/c/x", routes, "http://owui")
    assert up2 == "http://bridge-support"
    assert fwd2 == "/artifacts/c/x"
    # The UI (no artifact prefix) goes to OWUI untouched.
    assert edge._forward_target("/chat", routes, "http://owui") == ("http://owui", "/chat")


def test_response_headers_strip_hop_by_hop_and_length():
    resp = httpx.Response(
        200,
        headers={
            "content-type": "application/json",
            "content-length": "10",
            "transfer-encoding": "chunked",
            "connection": "keep-alive",
            "x-custom": "keep-me",
        },
    )
    out = edge._response_headers(resp)
    assert out.get("content-type") == "application/json"
    assert out.get("x-custom") == "keep-me"
    assert "content-length" not in out
    assert "transfer-encoding" not in out
    assert "connection" not in out


def test_response_headers_exclude_set_cookie():
    # set-cookie is excluded from the dict so the handler can re-emit each one
    # individually; a dict collapses duplicates and would lose all but one.
    resp = httpx.Response(
        200,
        headers=[
            (b"content-type", b"text/html"),
            (b"set-cookie", b"token=JWT; Path=/"),
            (b"set-cookie", b"oauth_session_id=sess; Path=/"),
        ],
    )
    out = edge._response_headers(resp)
    assert out.get("content-type") == "text/html"
    assert not any(k.lower() == "set-cookie" for k in out)


def _http_request(headers: list[tuple[bytes, bytes]]) -> Request:
    return Request({
        "type": "http",
        "method": "GET",
        "path": "/oauth/google/login",
        "query_string": b"",
        "headers": headers,
    })


def test_request_headers_preserve_host():
    # Bug 1: the inbound Host must survive so OWUI builds the OAuth redirect_uri
    # from the public host, not the loopback upstream. Hop-by-hop still stripped.
    req = _http_request([
        (b"host", b"hub.example.com"),
        (b"connection", b"keep-alive"),
        (b"cookie", b"a=1"),
    ])
    out = dict(edge._request_headers(req))
    assert out[b"host"] == b"hub.example.com"
    assert out[b"cookie"] == b"a=1"
    assert b"connection" not in out


def test_request_headers_assert_scheme_when_absent():
    req = _http_request([(b"host", b"hub.example.com")])
    out = dict(edge._request_headers(req, "https"))
    assert out[b"x-forwarded-proto"] == b"https"


def test_request_headers_inbound_scheme_wins():
    # A fronting TLS proxy's X-Forwarded-Proto is authoritative and not duplicated.
    req = _http_request([
        (b"host", b"hub.example.com"),
        (b"x-forwarded-proto", b"https"),
    ])
    xfp = [v for k, v in edge._request_headers(req, "https")
           if k == b"x-forwarded-proto"]
    assert xfp == [b"https"]


def test_a_named_front_door_header_gives_the_scheme(monkeypatch):
    # CloudFront (HTTPS) in front of a load balancer (HTTP): the load balancer
    # says http, CloudFront's own header says what the person used.
    req = _http_request([
        (b"host", b"hub.example.com"),
        (b"x-forwarded-proto", b"http"),
        (b"cloudfront-forwarded-proto", b"https"),
    ])
    xfp = [v for k, v in edge._request_headers(req, "https") if k == b"x-forwarded-proto"]
    assert xfp == [b"http"]                      # unset: the inbound header wins, as before
    monkeypatch.setenv("HUBZOID_FORWARDED_PROTO_HEADER", "CloudFront-Forwarded-Proto")
    xfp = [v for k, v in edge._request_headers(req, "https") if k == b"x-forwarded-proto"]
    assert xfp == [b"https"]
    req = _http_request([(b"host", b"hub.example.com"), (b"x-forwarded-proto", b"http")])
    xfp = [v for k, v in edge._request_headers(req, "https") if k == b"x-forwarded-proto"]
    assert xfp == [b"http"]                      # named but absent: unchanged


def test_request_headers_no_scheme_left_untouched():
    # Localhost run declares no public scheme: nothing is asserted (stays http).
    req = _http_request([(b"host", b"localhost:3080")])
    out = dict(edge._request_headers(req, ""))
    assert b"x-forwarded-proto" not in out


# ---------------------------------------------------------------------------
# Integration: real servers behind the edge
# ---------------------------------------------------------------------------
def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Server:
    def __init__(self, app, port):
        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def start(self):
        self._thread.start()
        for _ in range(200):
            if self._server.started:
                return
            time.sleep(0.02)
        raise RuntimeError("server did not start in time")

    def stop(self):
        self._server.should_exit = True
        self._thread.join(timeout=5)


def _bridge_app() -> Starlette:
    async def any_path(request):
        return PlainTextResponse(f"BRIDGE:{request.url.path}")

    async def identity(request):
        seen = sorted(k for k in request.headers if k.startswith(("x-hubzoid-", "x-openwebui-")))
        return PlainTextResponse("IDENTITY:" + ",".join(seen))

    return Starlette(routes=[Route("/artifacts/identity", identity),
                             Route("/{path:path}", any_path)])


def _owui_app() -> Starlette:
    async def any_path(request):
        return PlainTextResponse(f"OWUI:{request.url.path}")

    async def sse(request):
        async def gen():
            for i in range(3):
                yield f"data: {i}\n\n".encode()
                await asyncio.sleep(0.01)
        return StreamingResponse(gen(), media_type="text/event-stream")

    async def ws_echo(ws):
        await ws.accept()
        try:
            while True:
                msg = await ws.receive_text()
                await ws.send_text("echo:" + msg)
        except WebSocketDisconnect:
            pass

    async def setcookies(request):
        # The OAuth login callback emits several Set-Cookie headers at once.
        resp = PlainTextResponse("ok")
        resp.set_cookie("token", "JWT")
        resp.set_cookie("oauth_session_id", "sess")
        resp.set_cookie("oauth_id_token", "idt")
        return resp

    async def whoami(request):
        # Echo what the upstream actually received, so the edge's Host/scheme
        # forwarding can be asserted end-to-end.
        return PlainTextResponse(
            f"host={request.headers.get('host')} "
            f"proto={request.headers.get('x-forwarded-proto')}"
        )

    return Starlette(routes=[
        Route("/sse", sse),
        Route("/setcookies", setcookies),
        Route("/whoami", whoami),
        WebSocketRoute("/ws", ws_echo),
        Route("/{path:path}", any_path),
    ])


@pytest.fixture(scope="module")
def edge_url():
    bport, oport, eport = _free_port(), _free_port(), _free_port()
    bridge = _Server(_bridge_app(), bport)
    owui = _Server(_owui_app(), oport)
    app = edge.build_edge_app(
        default_base=f"http://127.0.0.1:{oport}",
        routes=[edge.EdgeRoute(prefix="/artifacts", upstream=f"http://127.0.0.1:{bport}")],
    )
    front = _Server(app, eport)
    bridge.start()
    owui.start()
    front.start()
    try:
        yield f"http://127.0.0.1:{eport}", f"ws://127.0.0.1:{eport}"
    finally:
        front.stop()
        owui.stop()
        bridge.stop()


def test_artifacts_route_to_bridge(edge_url):
    base, _ = edge_url
    r = httpx.get(base + "/artifacts/chat-1/report.json", timeout=10)
    assert r.status_code == 200
    assert r.text == "BRIDGE:/artifacts/chat-1/report.json"


def test_other_paths_go_to_the_default_upstream_but_never_the_bridge_api(edge_url):
    base, _ = edge_url
    for path in ("/", "/chat"):
        r = httpx.get(base + path, timeout=10)
        assert r.status_code == 200
        assert r.text == f"OWUI:{path}", path
    # The chat API needs a personal key (401 without one); the rest of the
    # bridge's own API is never reachable from the public port.
    assert httpx.get(base + "/v1/models", timeout=10).status_code == 401
    assert httpx.get(base + "/uploads/x", timeout=10).status_code == 404


def test_sse_streams_through(edge_url):
    base, _ = edge_url
    with httpx.stream("GET", base + "/sse", timeout=10) as r:
        body = "".join(chunk for chunk in r.iter_text())
    assert body == "data: 0\n\ndata: 1\n\ndata: 2\n\n"

def test_multiple_set_cookies_all_forwarded(edge_url):
    # Bug 2: an OAuth-style multi-cookie response must reach the browser intact.
    base, _ = edge_url
    r = httpx.get(base + "/setcookies", timeout=10)
    names = sorted(c.split("=", 1)[0] for c in r.headers.get_list("set-cookie"))
    assert names == ["oauth_id_token", "oauth_session_id", "token"]


def test_upstream_sees_public_host_and_scheme(edge_url):
    # Bug 1: the edge forwards the client's Host (not the loopback upstream) and
    # passes through a fronting proxy's X-Forwarded-Proto, so OWUI derives the
    # right OAuth redirect_uri.
    base, _ = edge_url
    r = httpx.get(
        base + "/whoami",
        headers={"Host": "hub.example.com", "X-Forwarded-Proto": "https"},
        timeout=10,
    )
    assert "host=hub.example.com" in r.text
    assert "proto=https" in r.text

def _raw_get(base: str, path: str, headers: dict | None = None) -> tuple[int, str]:
    """GET without client-side path normalization (httpx collapses `..`)."""
    import http.client
    from urllib.parse import urlsplit

    u = urlsplit(base)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    try:
        conn.request("GET", path, headers=headers or {})
        r = conn.getresponse()
        return r.status, r.read().decode()
    finally:
        conn.close()


@pytest.mark.parametrize("path", [
    "/artifacts/../v1/chat/completions",
    "/artifacts/%2e%2e/v1/chat/completions",
    "/artifacts/./x",
    "/api/v1/../v1/groups/create",
])
def test_dot_segments_cannot_escape_a_route(edge_url, path):
    base, _ = edge_url
    status, body = _raw_get(base, path)
    assert status == 400 and "BRIDGE" not in body and "OWUI" not in body


def test_client_identity_headers_are_dropped(edge_url):
    base, _ = edge_url
    r = httpx.get(base + "/artifacts/identity", timeout=10, headers={
        "X-Hubzoid-User": "admin@example.org", "X-Hubzoid-Groups": "finance",
        "X-OpenWebUI-User-Email": "admin@example.org", "X-Hubzoid-Surface": "owui",
    })
    assert r.status_code == 200 and r.text == "IDENTITY:"


def _failover_app(monkeypatch, bridge_answers):
    """Edge over OWUI + two bridges; `bridge_answers[host]` returns a response or
    raises. Records which hosts were asked, in order."""
    import json as _json

    real_client = httpx.AsyncClient
    asked = []

    def upstream(request):
        host = request.url.host
        if host == "owui":
            return httpx.Response(200, stream=httpx.ByteStream(_json.dumps(
                {"data": [{"id": "sales"}, {"id": "support"}]}).encode()),
                headers={"content-type": "application/json"})
        asked.append((host, request.method, request.url.path, request.content))
        answer = bridge_answers[host]
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, stream=httpx.ByteStream(_json.dumps(body).encode()),
                              headers={"content-type": "application/json"})

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(upstream)))
    route = edge.EdgeRoute("/portal", "http://bridge1", fallbacks=("http://bridge2",))
    return edge.build_edge_app(default_base="http://owui", routes=[route]), asked

def test_portal_request_moves_to_the_next_bridge_with_its_body(monkeypatch):
    from starlette.testclient import TestClient

    app, asked = _failover_app(monkeypatch, {"bridge1": httpx.ConnectError("refused"),
                                             "bridge2": (200, {"ok": True})})
    with TestClient(app) as client:
        r = client.post("/portal/api/access/apply", content=b'{"changes": []}')
    assert r.status_code == 200
    assert asked[-1] == ("bridge2", "POST", "/portal/api/access/apply", b'{"changes": []}')


def test_factory_reads_route_fallbacks(monkeypatch):
    import json as _json

    monkeypatch.setenv("HUBZOID_EDGE_DEFAULT", "http://owui")
    monkeypatch.setenv("HUBZOID_EDGE_ROUTES", _json.dumps([
        {"prefix": "/portal", "upstream": "http://a", "fallbacks": ["http://b", "http://c"]}]))
    seen = {}
    monkeypatch.setattr(edge, "build_edge_app", lambda **kw: seen.update(kw))
    edge._factory()
    assert seen["routes"][0].upstreams() == ("http://a", "http://b", "http://c")


def test_edge_client_never_carries_one_visitors_cookie_to_another(monkeypatch):
    """The edge shares one upstream client across visitors. A sign-in response's
    Set-Cookie must reach that browser only, never a later request without a
    cookie (which would hand an anonymous visitor the signed-in session)."""
    from starlette.testclient import TestClient

    real_client = httpx.AsyncClient
    seen = []

    def upstream(request):
        seen.append(request.headers.get("cookie"))
        headers = [("set-cookie", "token=owner-jwt; Path=/; HttpOnly")] if request.url.path.endswith("/signin") else []
        return httpx.Response(200, stream=httpx.ByteStream(b"{}"), headers=headers)

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(upstream)))
    app = edge.build_edge_app(default_base="http://owui",
                              routes=[edge.EdgeRoute("/portal", "http://bridge")])
    with TestClient(app) as browser:   # one edge lifetime, as in production
        signin = browser.post("/api/v1/auths/signin")
        assert "owner-jwt" in signin.headers.get("set-cookie", "")   # the owner's browser gets it
        browser.cookies.clear()                                      # now an anonymous visitor
        browser.get("/api/v1/auths/")
        browser.get("/api/models")
    assert len(seen) >= 3 and all(cookie is None for cookie in seen[1:])


def _peer_request(peer: str, headers: list[tuple[bytes, bytes]]) -> Request:
    return Request({"type": "http", "method": "POST", "path": "/api/auth/login", "query_string": b"",
                    "headers": headers, "client": (peer, 5000)})


@pytest.mark.parametrize("peer,sent,trusted,seen", [
    ("8.8.4.4", b"127.0.0.1", "", "8.8.4.4"),                  # a forged address is replaced
    ("8.8.4.4", b"1.2.3.4, 5.6.7.8", "", "8.8.4.4"),
    ("10.0.0.5", b"34.120.0.7", "", "34.120.0.7"),                  # a private-network proxy appends
    ("10.0.0.5", b"9.9.9.9, 34.120.0.7, 10.0.0.4", "", "34.120.0.7"),
    ("104.16.0.1", b"34.120.0.7", "104.16.0.0/13", "34.120.0.7"),  # a listed CDN
    ("104.16.0.1", b"34.120.0.7", "", "104.16.0.1"),                  # an unlisted one is the client
    ("104.16.0.1", b"34.120.0.7", "*", "34.120.0.7"),
    ("10.0.0.4", b"9.9.9.9", "104.16.0.0/13", "10.0.0.4"),            # a list narrows: a LAN client is a client
])
def test_the_edge_decides_the_client_address(monkeypatch, peer, sent, trusted, seen):
    monkeypatch.setenv("HUBZOID_TRUSTED_PROXIES", trusted)
    req = _peer_request(peer, [(b"x-forwarded-for", sent), (b"x-real-ip", b"1.1.1.1"),
                               (b"forwarded", b"for=1.1.1.1")])
    out = edge._request_headers(req)
    assert [v for k, v in out if k == b"x-forwarded-for"] == [seen.encode()]
    assert not any(k in (b"x-real-ip", b"forwarded") for k, _ in out)


def test_a_dropped_read_is_retried_for_get_and_502_otherwise(monkeypatch):
    from starlette.testclient import TestClient

    real_client = httpx.AsyncClient
    calls = []

    def upstream(request):
        calls.append(request.method)
        if len(calls) == 1 or request.method == "POST":
            raise httpx.ReadError("connection reset")
        return httpx.Response(200, stream=httpx.ByteStream(b"chunk"))

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(upstream)))
    app = edge.build_edge_app(default_base="http://bridge1")
    with TestClient(app, raise_server_exceptions=False) as client:
        got = client.get("/portal/assets/SchedulesScreen.js")
        assert (got.status_code, got.content, calls) == (200, b"chunk", ["GET", "GET"])
        sent = client.post("/api/chat", content=b"{}")
        assert sent.status_code == 502 and calls[-1] == "POST" and calls.count("POST") == 1  # never sent twice


def test_a_large_get_body_streams_once_instead_of_being_held(monkeypatch):
    # Only a body within the retry limit is held for a resend: a larger one
    # (nothing needs one on a GET) must not fill the edge's memory.
    from starlette.testclient import TestClient

    real_client = httpx.AsyncClient
    seen = []

    async def upstream(request):
        seen.append(len(await request.aread()))
        raise httpx.ReadError("connection reset")

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(upstream)))
    app = edge.build_edge_app(default_base="http://bridge1")
    big = b"x" * (edge._RETRY_BODY_LIMIT + 1)
    with TestClient(app, raise_server_exceptions=False) as client:
        got = client.request("GET", "/portal/assets/x.js", content=big)
    assert got.status_code == 502 and seen == [len(big)]  # sent whole, once, never retried


def test_a_get_behind_a_gateway_with_fallbacks_is_served_and_retried(monkeypatch):
    """A gateway's default route has fallback bridges: the body is read once
    (for a resend) and a dropped GET is retried, not a 'Stream consumed' 500."""
    from starlette.testclient import TestClient

    real_client = httpx.AsyncClient
    calls = []

    def upstream(request):
        calls.append((request.url.host, request.method))
        if len(calls) == 1:
            raise httpx.ReadError("connection reset")
        return httpx.Response(200, stream=httpx.ByteStream(b"page"))

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(upstream)))
    app = edge.build_edge_app(default_base="http://bridge1", default_fallbacks=("http://bridge2",))
    with TestClient(app, raise_server_exceptions=False) as client:
        r = client.get("/")
        assert (r.status_code, r.content) == (200, b"page")
        assert calls == [("bridge1", "GET"), ("bridge1", "GET")]
        assert client.post("/api/x", content=b"{}").status_code == 200  # a small body still goes through


def test_first_hub_addresses_never_fail_over_and_answer_restarting(monkeypatch):
    # With the first bridge down, a personal key on bare /v1 must not reach
    # another agent; deployment-wide pages still fail over.
    from starlette.testclient import TestClient

    real_client = httpx.AsyncClient
    seen = []

    def upstream(request):
        seen.append(request.url.host)
        if request.url.host == "bridge1":
            raise httpx.ConnectError("refused")
        return httpx.Response(200, stream=httpx.ByteStream(b"ok"))

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(upstream)))
    app = edge.build_edge_app(default_base="http://bridge1", default_fallbacks=["http://bridge2"])
    with TestClient(app, raise_server_exceptions=False) as client:
        got = client.get("/v1/models", headers={"Authorization": "Bearer hzp_x"})
        assert got.status_code == 503 and got.headers["retry-after"] == "5"
        assert "restarting" in got.json()["error"]["message"] and "bridge2" not in seen
        assert client.get("/portal/x.js").status_code == 200 and seen[-1] == "bridge2"


def test_the_supervisor_table_is_read_again_and_drains_webhooks(tmp_path, monkeypatch):
    import json as _json
    import os as _os

    from starlette.testclient import TestClient

    real_client = httpx.AsyncClient
    async def upstream(r):
        await r.aread()
        return httpx.Response(200, stream=httpx.ByteStream(r.url.host.encode()))

    monkeypatch.setattr(edge.httpx, "AsyncClient", lambda **kwargs: real_client(
        **kwargs, transport=httpx.MockTransport(upstream)))
    table = tmp_path / "routes.json"

    def write(states, upstream="http://b2"):
        table.write_text(_json.dumps({"default": "http://b1", "routes": [
            {"prefix": "/webhooks/two", "upstream": upstream, "hub": "two"},
            {"prefix": "/b/two/api", "upstream": upstream, "strip_prefix": "/b/two", "hub": "two"}],
            "states": states}))

    write({"two": "ready"})
    app = edge.build_edge_app(default_base="http://unused", table_file=str(table))
    with TestClient(app) as client:
        assert client.post("/webhooks/two/whatsapp", content=b"{}").content == b"b2"
        write({"two": "draining"}, upstream="http://b3")
        _os.utime(table, (1, 1))
        monkeypatch.setattr(edge._TableFile, "current", lambda self: edge.table_from_json(
            _json.loads(table.read_text())))
        assert client.post("/webhooks/two/whatsapp", content=b"{}").status_code == 503
        assert client.get("/b/two/api/x").content == b"b3"   # a running turn's API still works
        write({"two": "failed"})
        assert client.get("/b/two/api/x").status_code == 503


@pytest.mark.parametrize("headers, local", [
    ([], True),                                               # a browser on this machine
    ([(b"x-forwarded-for", b"203.0.113.9")], False),          # a tunnel
    ([(b"x-forwarded-proto", b"https")], False),              # a loopback TLS proxy that sends only this
    ([(b"via", b"1.1 caddy")], False),
])
def test_only_a_direct_local_request_reaches_a_bridge_without_an_address(monkeypatch, headers, local):
    """With sign-in off a bridge treats any X-Forwarded-For as "not this
    machine", so the edge sends one for every request that wasn't made
    straight on this machine, including one whose only hint is a proxy header
    the bridge can't read as evidence (the edge asserts X-Forwarded-Proto itself)."""
    monkeypatch.setenv("HUBZOID_TRUSTED_PROXIES", "")
    out = edge._request_headers(_peer_request("127.0.0.1", headers), "https")
    assert any(k == b"x-forwarded-for" for k, _ in out) is (not local)


def _held_streams_app(release: threading.Event) -> Starlette:
    """An upstream whose /events streams stay open until `release` is set, as a
    browser's conversation stream does, and whose other paths answer at once."""
    async def events(request):
        async def gen():
            yield b": open\n\n"
            while not release.is_set():
                await asyncio.sleep(0.05)
        return StreamingResponse(gen(), media_type="text/event-stream")

    async def any_path(request):
        return PlainTextResponse("ok")

    return Starlette(routes=[Route("/events", events), Route("/{path:path}", any_path)])


def _open_streams(url: str, count: int):
    """`count` streams held open through the edge. Returns the client and each
    stream's reader, which must stay referenced: a reader that is dropped
    closes its stream."""
    client = httpx.Client(timeout=10, limits=httpx.Limits(max_connections=count + 10))
    readers = []
    for _ in range(count):
        r = client.send(client.build_request("GET", url), stream=True)
        reader = r.iter_bytes()
        next(reader)                  # the first bytes arrived: the stream is open end to end
        readers.append((r, reader))
    return client, readers


def test_more_than_a_hundred_open_streams_leave_room_for_other_requests():
    """Each open conversation holds a connection from the edge to its bridge.
    httpx's default pool (100, no wait limit) let the 101st open stream hold
    every later request; the edge's own pool leaves room."""
    release = threading.Event()
    uport, eport = _free_port(), _free_port()
    upstream = _Server(_held_streams_app(release), uport)
    front = _Server(edge.build_edge_app(default_base=f"http://127.0.0.1:{uport}"), eport)
    upstream.start()
    front.start()
    client = None
    try:
        client, opened = _open_streams(f"http://127.0.0.1:{eport}/events", 120)
        assert len(upstream._server.server_state.connections) == 120
        r = httpx.get(f"http://127.0.0.1:{eport}/api/models", timeout=5)
        assert (r.status_code, r.text) == (200, "ok")
    finally:
        release.set()
        if client is not None:
            client.close()
        front.stop()
        upstream.stop()


def test_a_full_pool_answers_busy_instead_of_waiting(monkeypatch):
    monkeypatch.setattr(edge, "EDGE_MAX_CONNECTIONS", 2)
    monkeypatch.setattr(edge, "EDGE_KEEPALIVE_CONNECTIONS", 2)
    monkeypatch.setattr(edge, "EDGE_POOL_WAIT", 0.3)
    release = threading.Event()
    uport, eport = _free_port(), _free_port()
    upstream = _Server(_held_streams_app(release), uport)
    bridge = f"http://127.0.0.1:{uport}"
    sales = edge.EdgeRoute(prefix="/b/sales/api", upstream=bridge, strip_prefix="/b/sales", hub="sales",
                           fallbacks=(bridge, bridge))
    front = _Server(edge.build_edge_app(default_base=bridge, routes=(sales,)), eport)
    upstream.start()
    front.start()
    client = None
    try:
        client, opened = _open_streams(f"http://127.0.0.1:{eport}/events", 2)
        assert len(upstream._server.server_state.connections) == 2
        started = time.monotonic()
        r = httpx.get(f"http://127.0.0.1:{eport}/api/models", timeout=5)
        assert r.status_code == 503 and r.json()["error"]["type"] == "busy"
        assert r.headers["retry-after"] == "5" and time.monotonic() - started < 3
        # An agent's health check says busy too, once, instead of waiting for
        # the pool for each of its bridges in turn. The edge's own asks none.
        started = time.monotonic()
        r = httpx.get(f"http://127.0.0.1:{eport}/b/sales/healthz", timeout=20)
        assert (r.status_code, r.json(), r.headers.get("retry-after")) == (503, {"status": "busy"}, "5")
        assert time.monotonic() - started < 3
        assert httpx.get(f"http://127.0.0.1:{eport}/healthz", timeout=5).status_code == 200
    finally:
        release.set()
        if client is not None:
            client.close()
        front.stop()
        upstream.stop()
