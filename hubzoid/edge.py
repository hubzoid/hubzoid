"""Edge router — the single public front door for `hubzoid run` / `gateway`.

The default upstream is a bridge (the hub's own, or a gateway's first bridge,
with the others as fallbacks), which serves the Hubzoid web app. Routes send
`/b/<slug>/...` to that hub's bridge with the prefix stripped and
`X-Forwarded-Prefix: /b/<slug>` added. The edge streams (SSE-safe), strips
client-sent `X-Hubzoid-*` / `X-OpenWebUI-*` identity headers, refuses dot
segments, never keeps cookies between visitors and asserts the public scheme.
The bridge's internal API (`/v1`, `/uploads`, `/otel`) stays loopback-only:
the edge answers 404 for it.

An upstream receives exactly the path the edge checked: the decoded path is
encoded again, so `%25` escapes are never decoded twice (`/%256ftel/...`
reaches a bridge as `/%6ftel/...`, not `/otel/...`). With fallback upstreams,
only a small request body is held in memory for a retry on the next upstream;
a larger one streams to the first.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from urllib.parse import quote
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy

import httpx
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

log = logging.getLogger("hubzoid.edge")

# Hop-by-hop headers must not be forwarded across a proxy (RFC 7230 §6.1).
# `content-length` is dropped on the response because we re-stream the body
# and let the server frame it (chunked), avoiding a length mismatch.
_HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
})

# Identity headers are set by trusted callers on loopback (the Slack and
# inbound adapters) when they call a bridge. `X-OpenWebUI-*` is the 1.x name,
# still stripped so an old client can never assert an identity. A client on the public port has
# no business sending them, so the edge drops them before forwarding anything.
_IDENTITY_PREFIXES = ("x-hubzoid-", "x-openwebui-")

# The bridge's own API for Hubzoid processes on loopback. Never public: the
# edge's default upstream is a bridge, so these are refused.
_BRIDGE_INTERNAL = ("/v1", "/uploads", "/otel")
_FORWARDED_PREFIX = "x-forwarded-prefix"

# Client-address headers. The edge decides the client's address itself and
# sends the bridge only that (``X-Forwarded-For``), so a client can't pick the
# address the sign-in limits count.
_CLIENT_ADDRESS = frozenset({"x-forwarded-for", "x-real-ip", "forwarded"})


def _direct_from_this_machine(request: Request) -> bool:
    """A loopback peer with no proxy or tunnel header, as the request arrived."""
    from . import appmode

    peer = request.client.host if request.client else None
    if not peer or not appmode.is_loopback_host(peer) or appmode.is_forwarded(request.headers):
        return False
    # Headers only a proxy sends. A bridge can't read these as evidence (the edge
    # itself asserts X-Forwarded-Proto from the public URL), so they count here.
    return not any(request.headers.get(h) is not None for h in _PROXY_HINTS)


_PROXY_HINTS = ("x-forwarded-proto", "x-forwarded-port", "x-forwarded-server", "x-forwarded-ssl",
                "front-end-https", "via")


def _trusted_proxies() -> list:
    """Proxies whose ``X-Forwarded-For`` the edge believes:
    ``HUBZOID_TRUSTED_PROXIES`` (addresses or networks, comma-separated, or
    ``*`` when the public port is reachable only through your proxy), plus
    loopback. Without the setting, private networks are trusted too (a proxy
    on the same LAN); set it to narrow that. A CDN in front (Cloudflare) must
    be listed, or every person counts as one of its few addresses."""
    raw = (os.environ.get("HUBZOID_TRUSTED_PROXIES") or "").strip()
    if raw == "*":
        return ["*"]
    nets = []
    for item in [x.strip() for x in raw.split(",") if x.strip()]:
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            log.warning("edge: HUBZOID_TRUSTED_PROXIES entry %r is not an address or network; ignored", item)
    return nets


def _trusted(addr: str, nets: list) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if nets == ["*"] or ip.is_loopback:
        return True
    if nets:  # an explicit list is the whole list (besides loopback)
        return any(ip in n for n in nets)
    return ip.is_private or ip.is_link_local


def client_address(request: Request) -> str | None:
    """The client's address: the connecting peer, or, when the peer is a
    trusted proxy, the nearest address in ``X-Forwarded-For`` that isn't one."""
    peer = request.client.host if request.client else None
    if not peer:
        return None
    nets = _trusted_proxies()
    if not _trusted(peer, nets):
        return peer
    chain = [a.strip() for v in request.headers.getlist("x-forwarded-for") for a in v.split(",") if a.strip()]
    for addr in reversed(chain):
        if not _trusted(addr, nets):
            return addr
    return chain[0] if chain else peer

# What a path may carry unescaped (RFC 3986 pchar and "/"). Everything else,
# "%" included, is percent-encoded on the way to an upstream.
_PATH_SAFE = "/:@!$&'()*+,;="

# Connections the edge may hold open to its bridges at once. Every open
# conversation keeps one (its event stream), so httpx's default of 100 let the
# 101st open conversation hold every later request, with no limit on the wait.
# A request that still finds no connection within EDGE_POOL_WAIT seconds is
# answered 503 instead of waiting. Short: the web app sends a chat message
# again up to three times on that answer, and a stopping edge has 10 s in all.
EDGE_MAX_CONNECTIONS = 1000
EDGE_KEEPALIVE_CONNECTIONS = 100
EDGE_POOL_WAIT = 3.0
# What a stopping edge spends on its own cleanup (the alert monitor and its
# locks, the connections to the bridges), after requests in flight.
EDGE_CLEANUP_SECONDS = 3.0

# With fallback upstreams (a gateway's other bridges), a body of up to this
# many bytes is held so a refused connection can be retried on the next one. A
# longer body streams to the first upstream only: the edge never buffers a
# request without bound, before any sign-in or endpoint limit has run.
_RETRY_BODY_LIMIT = 64 * 1024


def _upstream_path(path: str) -> str:
    """`path` as the edge checked it (decoded) encoded for the upstream URL, so
    the upstream's one decoding gives back exactly that path. Forwarding the
    decoded path as it was let an escaped escape be decoded twice:
    `/%256ftel/v1/traces` passed the checks as `/%6ftel/v1/traces` and reached
    the bridge as `/otel/v1/traces`."""
    return quote(path, safe=_PATH_SAFE)


def _path_and_query(request: Request) -> tuple[str, str]:
    """The decoded path and the `?query` suffix as the server split them.
    `request.url.path` is not that path: Starlette 1.9 re-escapes `?`, `#` and
    `\\` in it, so `/a%3Fb` was encoded again and forwarded as `/a%253Fb`, and
    earlier releases cut it at a decoded `?`."""
    query = request.scope.get("query_string", b"").decode()
    return request.scope["path"], "?" + query if query else ""


async def _retry_body(request: Request):
    """(content, retryable) for a request that may be retried on a fallback.

    A body of at most `_RETRY_BODY_LIMIT` bytes is read whole (a refused
    connection delivered nothing, so it can be sent again). A longer one,
    declared or found while reading a chunked body, is forwarded as a stream of
    what was read followed by the rest, to one upstream only."""
    declared = request.headers.get("content-length", "").strip()
    stream = request.stream()
    if declared.isdigit() and int(declared) > _RETRY_BODY_LIMIT:
        return stream, False
    held: list[bytes] = []
    size = 0
    async for chunk in stream:
        held.append(chunk)
        size += len(chunk)
        if size > _RETRY_BODY_LIMIT:
            return _chain(held, stream), False
    return b"".join(held), True


async def _chain(held: list[bytes], rest):
    for chunk in held:
        yield chunk
    async for chunk in rest:
        yield chunk


def _clean_path(path: str) -> str:
    """Collapse repeated slashes and drop a trailing one, for matching only."""
    path = re.sub(r"/{2,}", "/", path)
    return path.rstrip("/") or "/"


def _is_bridge_internal(path: str) -> bool:
    path = _clean_path(path)
    return any(path == p or path.startswith(p + "/") for p in _BRIDGE_INTERNAL)


# The OpenAI-compatible chat API is public only for a person's own API key
# (``Authorization: Bearer hzp_...``): the bridge checks the key and runs the
# call as its owner. The bridge's own keys stay internal.
_PERSONAL_KEY_PATHS = ("/v1/chat/completions", "/v1/models")


def _personal_key(request) -> bool:
    """A person's API key, or a JWT-shaped bearer (a machine token from an API
    app). The bridge verifies either; bridge keys are never JWT-shaped."""
    auth = (request.headers.get("authorization") or "").strip()
    if auth[:7].lower() != "bearer ":
        return False
    token = auth[7:].strip()
    return token.startswith("hzp_") or _jwt_shaped(token)


def _jwt_shaped(token: str) -> bool:
    """A JWT: three parts and a JSON header naming an algorithm. A bridge key
    is any string, so ``a.b.c`` alone must not pass as a token for the public
    chat API."""
    import base64
    import json

    if token.count(".") != 2 or len(token) > 8192:
        return False
    head = token.split(".", 1)[0]
    try:
        header = json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4)))
    except (ValueError, UnicodeDecodeError):
        return False
    return isinstance(header, dict) and isinstance(header.get("alg"), str)


def _personal_key_call(request, path: str | None = None) -> bool:
    """A person's API key on the chat API: bare ``/v1/...`` (the first agent)
    or, behind a gateway, ``/b/<agent>/v1/...`` after its prefix is removed."""
    return (_clean_path(request.url.path if path is None else path) in _PERSONAL_KEY_PATHS
            and _personal_key(request))


def _has_dot_segment(path: str) -> bool:
    """`.` or `..` path segments. The prefix checks below run on the path as
    sent, while the upstream client collapses dot segments, so
    `/b/x/artifacts/../v1/chat/completions` would pass the artifact route and
    arrive as `/v1/chat/completions`. Browsers never send them."""
    return any(seg in (".", "..") for seg in path.split("/"))


# The artifact path on a single bridge. The single-hub topology routes exactly
# this prefix to the bridge; the gateway prepends a per-hub prefix.
DEFAULT_ARTIFACT_PREFIX = "/artifacts"


@dataclass(frozen=True)
class EdgeRoute:
    """One prefix-routing rule: paths under `prefix` go to `upstream`.

    `strip_prefix` is removed from the path before forwarding — used by the
    gateway so `/b/<hub>/artifacts/...` reaches the bridge as `/artifacts/...`.
    `fallbacks` are tried in order when `upstream` cannot be reached. The
    gateway lists every bridge for `/portal`, since they share one database.
    """
    prefix: str
    upstream: str
    strip_prefix: str = ""
    fallbacks: tuple[str, ...] = ()
    hub: str = ""  # the hub slug this route belongs to (for its state), if any

    def upstreams(self) -> tuple[str, ...]:
        return (self.upstream, *self.fallbacks)


# The first hub's own addresses at the root. They never fail over to another
# bridge: with the first hub down, a personal API key or an MCP client would
# otherwise get a different agent's answer.
_PINNED_TO_DEFAULT = ("/v1", "/mcp", "/artifacts", "/.well-known/oauth-protected-resource",
                      "/.well-known/oauth-authorization-server")
_WEBHOOK_PREFIXES = ("/webhooks/",)


def _pinned(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in _PINNED_TO_DEFAULT)


def _hub_check(path: str) -> tuple[str, str] | None:
    """``(slug, check)`` for exactly ``/b/<slug>/healthz`` or ``/b/<slug>/readyz``."""
    parts = path.split('/')
    if len(parts) == 4 and parts[0] == '' and parts[1] == 'b' and parts[2] and parts[3] in ('healthz', 'readyz'):
        return parts[2], parts[3]
    return None


def _hub_route(slug: str, routes: tuple[EdgeRoute, ...]) -> EdgeRoute | None:
    """The route of the hub at ``/b/<slug>``: the first that strips that
    prefix (its web app calls), as ordinary requests to it are routed. None
    for a slug the edge does not serve."""
    return next((r for r in routes if r.strip_prefix.rstrip('/') == f"/b/{slug}"), None)


def _own_check(path: str, table: "_Table") -> Response:
    """The edge's own checks, never a hub's: there is one front door, so taking
    it out of rotation (or having the platform replace it) can't help an agent
    that is down or mid-upgrade, and the other agents keep working through it.

    /healthz: the edge process answers (the image's HEALTHCHECK, and the
    supervisor's start check). /readyz, for the load balancer: it serves, and,
    when it started beside another edge during a deploy, every agent has
    answered as itself (``admitted`` in the routing table). /b/<hub>/readyz
    asks that hub."""
    if path == '/readyz' and not table.admitted:
        return JSONResponse({'status': 'waiting'}, status_code=503)
    return JSONResponse({'status': 'ok'})


def _unavailable(state: str = "") -> Response:
    """No bridge answered (or the hub is draining). The text is neutral: why is
    in `hubzoid status` and the logs, never on the public port."""
    message = ("This agent is not available right now." if state == "failed"
               else "This agent is restarting. Try again in a moment.")
    return JSONResponse({"error": {"message": message, "type": "unavailable"}},
                        status_code=503, headers={"Retry-After": "5"})


@dataclass
class _Table:
    """The routing table. Read from the environment, or from the file the
    supervisor writes (``HUBZOID_EDGE_TABLE``), which is read again when it
    changes so hubs can be added, removed or drained without restarting the
    edge."""
    default_base: str
    routes: tuple[EdgeRoute, ...]
    default_bases: tuple[str, ...]
    states: dict
    # False while an edge that started beside another waits for every agent
    # to answer as itself: its /readyz says 503 meanwhile.
    admitted: bool = True

    def refused(self) -> frozenset[str]:
        """The upstreams of hubs that answered as another hub: nothing is
        sent there, it would reach the wrong agent."""
        return frozenset(u for r in self.routes if r.hub and self.states.get(r.hub) == "mismatch"
                         for u in r.upstreams())


def _routes_from(spec) -> tuple[EdgeRoute, ...]:
    return tuple(
        EdgeRoute(prefix=r["prefix"], upstream=str(r["upstream"]).rstrip("/"),
                  strip_prefix=r.get("strip_prefix", ""),
                  fallbacks=tuple(str(f).rstrip("/") for f in r.get("fallbacks", ())),
                  hub=str(r.get("hub") or ""))
        for r in spec)


async def _stop_within(monitor_task, client, seconds: float) -> None:
    """Stop the alert monitor (its locks are released on the way out) and
    close the client, all within ``seconds``: the supervisor stops the edge
    15 s after asking, and uvicorn already gave requests in flight up to 10 of
    them. A lock left behind ends with its database connection."""
    async def cleanup() -> None:
        if monitor_task is not None:
            monitor_task.cancel()
            # Waited for without taking its cancellation as this one's: when
            # the time is up, this stops too, instead of closing the client
            # with no limit.
            await asyncio.wait({monitor_task})
            if not monitor_task.cancelled():
                monitor_task.exception()
        await client.aclose()

    try:
        await asyncio.wait_for(cleanup(), seconds)
    except Exception:  # noqa: BLE001 - the stop goes ahead either way
        log.warning("edge: stopping took longer than %.0f s; leaving the rest", seconds)


class _TableFile:
    """The supervisor's routing table file, re-read at most once a second when
    its modification time changes. A file that can't be read keeps the last
    good table."""

    def __init__(self, path: str, table: _Table):
        self.path = path
        self.table = table
        self._stamp = None
        self._checked = 0.0

    def current(self) -> _Table:
        import time as _time
        now = _time.monotonic()
        if now - self._checked < 1.0:
            return self.table
        self._checked = now
        try:
            st = os.stat(self.path)
            stamp = (st.st_mtime_ns, st.st_size)
            if stamp != self._stamp:
                with open(self.path, encoding="utf-8") as fh:
                    self.table = table_from_json(json.load(fh))
                self._stamp = stamp
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("edge: routing table %s unreadable; keeping the last one", self.path)
        return self.table


def table_from_json(data: dict) -> _Table:
    default = str(data["default"]).rstrip("/")
    fallbacks = tuple(str(f).rstrip("/") for f in data.get("default_fallbacks", ()))
    return _Table(default_base=default, routes=_routes_from(data.get("routes", [])),
                  default_bases=(default, *fallbacks), states=dict(data.get("states") or {}),
                  admitted=data.get("admitted") is not False)


def _match(path: str, routes: tuple[EdgeRoute, ...]) -> EdgeRoute | None:
    for r in routes:
        if path == r.prefix or path.startswith(r.prefix + "/"):
            return r
    return None


def _forward_target(
    path: str, routes: tuple[EdgeRoute, ...], default_base: str
) -> tuple[str, str]:
    """Resolve (upstream_base, forward_path) for an incoming path.

    A matched route sends the path to its bridge (with `strip_prefix`
    removed); an unmatched path goes to the default upstream unchanged.
    """
    route = _match(path, routes)
    if route is None:
        return default_base, path
    fwd = path
    if route.strip_prefix and path.startswith(route.strip_prefix):
        fwd = path[len(route.strip_prefix):] or "/"
    return route.upstream, fwd


def _request_headers(
    request: Request, public_scheme: str = "", *, forwarded_prefix: str = "",
) -> list[tuple[bytes, bytes]]:
    """Forward the client's headers upstream, minus hop-by-hop and identity headers.

    The inbound `Host` is PRESERVED (standard reverse-proxy behaviour). The
    edge is the public front door, so a bridge must build absolute URLs -
    notably the OAuth `redirect_uri` - from the real public host, not the
    loopback upstream it is dialled on. httpx keeps an explicit `Host` header
    instead of deriving one from the connection target, so passing it through
    is enough.

    `public_scheme` (e.g. "https", derived from the operator's declared public
    URL) is asserted as `X-Forwarded-Proto` only when the request carries none.
    An inbound `X-Forwarded-Proto` from a fronting TLS proxy always wins, and
    with no declared scheme nothing is added, so plain-http localhost is
    untouched.

    Client-address headers are replaced by one `X-Forwarded-For`: the address
    the edge believes (`client_address`).

    `forwarded_prefix` drops a client-sent `X-Forwarded-Prefix` and, when
    non-empty, sends the prefix the edge stripped (`/b/<slug>`), so a bridge
    knows the call is hub-scoped.
    """
    headers = [
        (k, v)
        for k, v in request.headers.raw
        if k.decode("latin-1").lower() not in _HOP_BY_HOP
        and not k.decode("latin-1").lower().startswith(_IDENTITY_PREFIXES)
    ]
    headers = [(k, v) for k, v in headers
               if k.decode("latin-1").lower() != _FORWARDED_PREFIX
               and k.decode("latin-1").lower() not in _CLIENT_ADDRESS]
    client = client_address(request)
    if client and not _direct_from_this_machine(request):
        # Only a non-local request carries an address: a bridge reads any as "not local".
        headers.append((b"x-forwarded-for", client.encode("latin-1")))
    if forwarded_prefix:
        headers.append((_FORWARDED_PREFIX.encode("latin-1"),
                        forwarded_prefix.encode("latin-1")))
    viewer = _viewer_scheme(request)
    if viewer:
        # The operator named the header their front door sets with the scheme
        # the person used (CloudFront in front of a plain-HTTP load balancer):
        # it wins over the load balancer's own X-Forwarded-Proto.
        headers = [(k, v) for k, v in headers if k.decode("latin-1").lower() != "x-forwarded-proto"]
        headers.append((b"x-forwarded-proto", viewer.encode("latin-1")))
    elif public_scheme and not any(
        k.decode("latin-1").lower() == "x-forwarded-proto" for k, _ in headers
    ):
        headers.append((b"x-forwarded-proto", public_scheme.encode("latin-1")))
    return headers


def _viewer_scheme(request: Request) -> str:
    """``HUBZOID_FORWARDED_PROTO_HEADER`` names a header a trusted front door
    sets to the person's scheme (``CloudFront-Forwarded-Proto``). Unset: ''."""
    name = (os.environ.get("HUBZOID_FORWARDED_PROTO_HEADER") or "").strip()
    if not name:
        return ""
    value = (request.headers.get(name) or "").split(",")[0].strip().lower()
    return value if value in ("http", "https") else ""


def _response_headers(resp: httpx.Response) -> dict[str, str]:
    """Response headers as a dict, EXCLUDING `set-cookie`.

    A dict collapses duplicate keys, and httpx's `.items()` comma-folds them -
    which is illegal for `Set-Cookie` (RFC 6265 §5.2) and silently loses every
    cookie but the first. The OAuth login callback sets several at once
    (`token`, `oauth_session_id`, ...), so `set-cookie` is excluded here and
    re-appended individually by the handler via `multi_items()`.
    """
    return {
        k: v
        for k, v in resp.headers.items()
        if k.lower() not in _HOP_BY_HOP
        and k.lower() != "content-length"
        and k.lower() != "set-cookie"
    }


def build_edge_app(
    *,
    default_base: str,
    routes: tuple[EdgeRoute, ...] | list[EdgeRoute] = (),
    public_scheme: str = "",
    default_fallbacks: tuple[str, ...] | list[str] = (),
    workflow_hubs: tuple[str, ...] | list[str] = (),
    table_file: str = "",
) -> Starlette:
    """A Starlette reverse proxy: `routes` go to their bridge, the rest to the
    default upstream (a bridge).

    Args:
        default_base: the default upstream, e.g. "http://127.0.0.1:43080".
            Receives every path not matched by a route.
        routes: prefix rules sending hub paths to the right bridge.
        public_scheme: the operator's public scheme ("https"), asserted as
            `X-Forwarded-Proto` when the inbound request carries none. Empty
            (the default) leaves the scheme untouched - correct for localhost.
        default_fallbacks: upstreams tried in order when the default one can't
            be reached (a gateway's other bridges, which share its database).
            Only deployment-wide paths use them: the first hub's own root
            addresses (`_PINNED_TO_DEFAULT`) stay on the default bridge.
        table_file: the supervisor's routing table file. When set, it replaces
            the arguments above and is read again when it changes.
    """
    default_base = default_base.rstrip("/")
    norm_routes = tuple(
        EdgeRoute(r.prefix, r.upstream.rstrip("/"), r.strip_prefix,
                  tuple(f.rstrip("/") for f in r.fallbacks), r.hub) for r in routes
    )
    default_bases = (default_base, *(f.rstrip("/") for f in default_fallbacks))
    # With the supervisor's table, nothing is ready until it has been read:
    # an edge beside another one must not take requests before its supervisor
    # says every agent answered as itself.
    static = _Table(default_base, norm_routes, default_bases, {}, admitted=not table_file)
    source = _TableFile(table_file, static) if table_file else None

    @asynccontextmanager
    async def lifespan(app: Starlette):
        # No read timeout: SSE / long LLM streams must not be cut off.
        # One client serves every visitor, so it must never keep cookies: httpx
        # would store an upstream Set-Cookie (a sign-in token) and send it with
        # the next request that has no Cookie of its own. A raw CookieJar whose
        # policy allows no domain stores nothing (httpx.Cookies would copy it
        # into a default jar and lose the policy).
        app.state.client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=None, write=None, pool=EDGE_POOL_WAIT),
            limits=httpx.Limits(max_connections=EDGE_MAX_CONNECTIONS,
                                max_keepalive_connections=EDGE_KEEPALIVE_CONNECTIONS),
            follow_redirects=False,
            cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
        )
        monitor_task = None
        app.state.workflow_health = {str(h): False for h in workflow_hubs}
        if workflow_hubs:
            from .workflows.monitor import poll
            monitor_task = asyncio.create_task(poll(workflow_hubs, app.state.workflow_health))
        try:
            yield
        finally:
            await _stop_within(monitor_task, app.state.client, EDGE_CLEANUP_SECONDS)

    async def http_handler(request: Request) -> Response:
        table = source.current() if source is not None else static
        norm_routes, default_base, default_bases = table.routes, table.default_base, table.default_bases
        path, query = _path_and_query(request)
        if request.method in ('GET', 'HEAD') and path in ('/healthz', '/readyz'):
            return _own_check(path, table)
        hub_check = _hub_check(path)
        if request.method in ('GET', 'HEAD') and hub_check is not None:
            # One hub's check (/b/<slug>/healthz or /b/<slug>/readyz): whether
            # its bridge answers, and nothing about the hub or its model. It
            # asks that hub's bridges only, never the first hub's: /readyz
            # there is that hub's database and schema.
            slug, check = hub_check
            hit = _hub_route(slug, norm_routes)
            if hit is None:
                return JSONResponse({'status': 'unknown'}, status_code=404)
            candidates = hit.upstreams()
            if table.states.get(hit.hub or slug, "") in ("failed", "stopped", "mismatch"):
                candidates = ()
            ok = False
            for base in candidates:
                try:
                    if (await request.app.state.client.get(base.rstrip('/') + '/' + check, timeout=httpx.Timeout(
                            5.0, pool=min(5.0, EDGE_POOL_WAIT)))).status_code == 200:
                        ok = True
                        break
                except httpx.PoolTimeout:
                    # Every connection to the bridges is in use, and the other
                    # bridges share them: say so now, not after waiting for each.
                    return JSONResponse({'status': 'busy'}, status_code=503, headers={'Retry-After': '5'})
                except httpx.HTTPError:
                    continue
            return JSONResponse({'status': 'ok' if ok else 'unavailable'}, status_code=200 if ok else 503)
        if path == '/healthz/workflows' and request.method in ('GET', 'HEAD'):
            states = getattr(request.app.state, 'workflow_health', {})
            healthy = bool(states) and all(states.values())
            return JSONResponse({'ok': healthy, 'checked': len(states)}, status_code=200 if healthy else 503)
        if not table.admitted:
            # Started beside another edge and not admitted yet: only its own
            # checks answer. A request that reaches it anyway (a load balancer
            # failing open, a direct call) is told to come back, as during a
            # restart, rather than served by a deployment nobody has verified.
            return _unavailable()
        if _has_dot_segment(path):
            return Response("Bad request", status_code=400)
        upstream, fwd_path = _forward_target(path, norm_routes, default_base)
        # The bridge's internal routes stay internal however they're spelled:
        # as sent, and after a /b/<agent> prefix is removed.
        for checked in {path, fwd_path}:
            if _is_bridge_internal(checked) and not _personal_key_call(request, checked):
                if _clean_path(checked) in _PERSONAL_KEY_PATHS:
                    return JSONResponse({"error": {"message": "Send your personal API key: "
                                                   "Authorization: Bearer hzp_...", "type": "auth"}},
                                        status_code=401)
                return Response("Not found", status_code=404)
        matched = _match(path, norm_routes)
        bases = matched.upstreams() if matched is not None else (
            default_bases[:1] if _pinned(path) else default_bases)
        state = table.states.get(matched.hub, "") if matched is not None and matched.hub else ""
        if state == "mismatch":
            # Answers as another hub: its requests would reach the wrong agent.
            return _unavailable("failed")
        if state in ("failed", "stopped") or (state == "draining" and path.startswith(_WEBHOOK_PREFIXES)):
            # A draining hub takes no new webhooks (the sender retries); a
            # stopped or failed one takes nothing.
            return _unavailable(state)
        refused = table.refused()
        if refused and matched is None:
            bases = tuple(b for b in bases if b not in refused)
            if not bases:
                return _unavailable("failed")
        # Tell a bridge which /b/<slug> prefix was stripped (and never pass a
        # client's own claim on).
        prefix = matched.strip_prefix if matched is not None and matched.strip_prefix else ""

        client: httpx.AsyncClient = request.app.state.client
        # With fallbacks, hold a small body so a refused connection can be
        # retried on the next bridge. A larger body goes to the first only.
        # A read that breaks before the answer starts (a busy bridge dropping
        # the connection) is retried once for GET and HEAD, which change
        # nothing; anything else answers 502 instead of an unhandled error.
        # Either way the body is read once, here, and kept for a resend.
        idempotent = request.method in ("GET", "HEAD")
        if len(bases) > 1:
            content, retryable = await _retry_body(request)
            if not retryable:
                bases = bases[:1]
                idempotent = False  # a large body streams once, never twice
        elif idempotent:
            # Held only up to the retry limit: a larger GET body (nothing
            # needs one) streams once instead of filling the edge's memory.
            content, idempotent = await _retry_body(request)
        else:
            content = request.stream()
        resp = None
        for i, base in enumerate(bases):
            for attempt in (0, 1):
                upstream_req = client.build_request(
                    request.method,
                    base + _upstream_path(fwd_path) + query,
                    headers=_request_headers(request, public_scheme, forwarded_prefix=prefix),
                    content=content,
                )
                try:
                    resp = await client.send(upstream_req, stream=True)
                    break
                except asyncio.CancelledError:
                    # The edge's own stop ran out of time before the agent
                    # answered. uvicorn would answer a bare 500, which nobody
                    # sends again; a 503 is sent again by the web app, with the
                    # same key, and reaches the other edge.
                    log.info("edge: stopping before the agent answered %s %s", request.method, path)
                    return JSONResponse({"error": {"message": "The service is restarting. Try again in a moment.",
                                                   "type": "restarting"}},
                                        status_code=503, headers={"Retry-After": "2", "Connection": "close"})
                except httpx.PoolTimeout:
                    # Every connection to the bridges is in use: say so now
                    # rather than queue the visitor without end.
                    log.warning("edge: no free connection to the bridges for %s %s within %.0f s",
                                request.method, path, EDGE_POOL_WAIT)
                    return JSONResponse({"error": {"message": "The service is busy. Try again in a moment.",
                                                   "type": "busy"}},
                                        status_code=503, headers={"Retry-After": "5"})
                except httpx.ConnectError:
                    break  # try the next bridge, if any
                except httpx.TransportError as exc:
                    if idempotent and attempt == 0:
                        log.info("edge: retrying %s %s after %s", request.method, path, type(exc).__name__)
                        continue
                    log.warning("edge: upstream failed for %s %s (%s)", request.method, path, type(exc).__name__)
                    return Response("upstream error", status_code=502)
            if resp is not None:
                break
        if resp is None:
            return _unavailable(state)

        sr = StreamingResponse(
            resp.aiter_raw(),
            status_code=resp.status_code,
            headers=_response_headers(resp),
            background=BackgroundTask(resp.aclose),
        )
        # Re-emit every Set-Cookie individually: a dict (used above) can hold
        # only one, but the OAuth login callback sets several at once.
        for k, v in resp.headers.multi_items():
            if k.lower() == "set-cookie":
                sr.raw_headers.append((b"set-cookie", v.encode("latin-1")))
        return sr

    app = Starlette(
        lifespan=lifespan,
        routes=[
            Route("/{path:path}", http_handler, methods=[
                "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS",
            ]),
        ],
    )
    return app


def _redact_oauth_callback_logs() -> None:
    """The edge's access log sees the same addresses as the bridge: one-time
    sign-in links (``/auth/set-password?token=``, ``/api/auth/link/<token>``),
    sign-in callbacks and connection callbacks all carry single-use secrets.
    Install the same redaction the bridge uses; never fail to start over it."""
    try:
        from .auth import logredact

        logredact.install()
    except Exception:  # noqa: BLE001 - logging hygiene must not stop the front door
        log.warning("edge: could not install sign-in log redaction", exc_info=True)
    try:
        from .connectors import routes as connector_routes
    except ImportError:
        return
    redact = getattr(connector_routes, "redact_oauth_callback_logs", None)
    if redact is None:
        return
    try:
        redact()
    except Exception:  # noqa: BLE001 — logging hygiene must not stop the front door
        log.warning("edge: could not install OAuth callback log redaction", exc_info=True)


class _ExpectedEnds(logging.Filter):
    """Two ends of a response come with every restart, and uvicorn logs each
    one as an error with a traceback, which reads as a crash:

    - the edge's own 10 s stop ran out: uvicorn has already said once how many
      it ended ("Cancel N running task(s)"), so these are dropped;
    - an agent stopped while it was sending a response, mostly a conversation
      stream that the browser opens again: one warning line instead.

    The visitor's connection is closed either way, so a cut response never
    looks complete. Every other error is kept as it is."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not str(record.msg).startswith("Exception in ASGI application"):
            return True
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, asyncio.CancelledError):
            return False
        if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)):
            record.msg, record.args = "edge: an agent closed a response before its end (%s)", (type(exc).__name__,)
            record.exc_info, record.exc_text = None, None
            record.levelno, record.levelname = logging.WARNING, "WARNING"
        return True


def _factory() -> Starlette:
    """uvicorn factory: ``uvicorn hubzoid.edge:_factory --factory``.

    Reads the routing table from the environment so `hubzoid run` / `gateway`
    launch it the same way they launch the bridge:

      HUBZOID_EDGE_DEFAULT        The default upstream (catch-all): a bridge.
      HUBZOID_EDGE_DEFAULT_FALLBACKS  JSON list of upstreams tried when the
                                  default can't be reached (optional).
      HUBZOID_EDGE_ROUTES         JSON: [{"prefix","upstream","strip_prefix","fallbacks"}, ...].
      HUBZOID_EDGE_PUBLIC_SCHEME  Public scheme ("https") asserted upstream as
                                  X-Forwarded-Proto when the request has none.
      HUBZOID_EDGE_TABLE          The supervisor's routing table file
                                  ({"default", "default_fallbacks", "routes",
                                  "states"}), read again when it changes.
    """
    from . import logs, oslimits

    logs.configure()
    oslimits.raise_open_files()  # ~2 sockets per chat: 1,024 runs out at ~500 chats
    from . import supervisor as _supervisor

    _supervisor.watch_parent()
    logging.getLogger("uvicorn.error").addFilter(_ExpectedEnds())
    default_base = os.environ.get("HUBZOID_EDGE_DEFAULT")
    if not default_base:
        raise RuntimeError("edge factory needs HUBZOID_EDGE_DEFAULT in the environment.")
    _redact_oauth_callback_logs()
    raw = os.environ.get("HUBZOID_EDGE_ROUTES", "[]")
    try:
        spec = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"HUBZOID_EDGE_ROUTES is not valid JSON: {exc}") from exc
    routes = list(_routes_from(spec))
    public_scheme = os.environ.get("HUBZOID_EDGE_PUBLIC_SCHEME", "").strip().lower()
    kwargs = {"workflow_hubs": json.loads(os.environ.get("HUBZOID_EDGE_WORKFLOW_HUBS", "[]")),
              "table_file": os.environ.get("HUBZOID_EDGE_TABLE", "").strip()}
    raw_fallbacks = os.environ.get("HUBZOID_EDGE_DEFAULT_FALLBACKS", "").strip()
    if raw_fallbacks:
        try:
            fallbacks = json.loads(raw_fallbacks)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"HUBZOID_EDGE_DEFAULT_FALLBACKS is not valid JSON: {exc}") from exc
        kwargs["default_fallbacks"] = tuple(str(f) for f in fallbacks)
    return build_edge_app(
        default_base=default_base, routes=routes, public_scheme=public_scheme, **kwargs
    )
