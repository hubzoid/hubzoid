"""HTTP / web tools.

http_get: GET a URL (no JS, no auth). Domain allowlist optional via HTTP_ALLOWLIST env.
web_search: thin wrapper over DuckDuckGo HTML results (no API key needed).

Each tool can be disabled independently via env var, in case the
operator wants to lock the agent to internal tools only:

    HUBZOID_DISABLE_HTTP_GET=true       # removes http_get from the registry
    HUBZOID_DISABLE_WEB_SEARCH=true     # removes web_search from the registry

Address rule for http_get. The URL comes from the model, so a page or a
prompt could point it at the deployment's own network. http_get uses the
connectors' address rule (``hubzoid/connectors/http.py``): public addresses
only, checked on the addresses the name resolves to when connecting, and on
every redirect (followed here, at most five); cloud metadata and credential
services never. ``HUBZOID_HTTP_GET_PRIVATE_HOSTS`` lists hosts on a private or
local address that http_get may still reach (names, addresses or URLs,
separated by commas), for example an intranet wiki or a local test server.
"""
from __future__ import annotations

import os
import re
from urllib.parse import quote_plus, urlparse

import httpx
from .._tool import tool
from ..connectors import http as guarded

_DEFAULT_TIMEOUT = 15.0
_TRUTHY = {"true", "1", "yes", "on"}
PRIVATE_HOSTS_ENV = "HUBZOID_HTTP_GET_PRIVATE_HOSTS"
_MAX_REDIRECTS = 5
_MAX_BYTES = 2_000_000   # read at most this much of a body (the tool returns 50,000 characters)
_MAX_CHARS = 50_000


def _disabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def _allowed(url: str) -> bool:
    allow = os.environ.get("HTTP_ALLOWLIST", "").strip()
    if not allow:
        return True
    host = urlparse(url).hostname or ""
    return any(host == d.strip() or host.endswith("." + d.strip()) for d in allow.split(",") if d.strip())


def _rule() -> guarded.Rule:
    """The connectors' address rule with no server of its own: public
    addresses only, plus the hosts HUBZOID_HTTP_GET_PRIVATE_HOSTS lists."""
    allowed = guarded.private_hosts({guarded.PRIVATE_HOSTS_ENV: os.environ.get(PRIVATE_HOSTS_ENV, "")})
    return guarded.Rule(own_host=None, own_loopback=False, allowed=allowed)


def _refused(host: str, reason: str = "private") -> str:
    if reason == "metadata":
        return f"[http_get refused: {host} is a cloud metadata address]"
    return (f"[http_get refused: {host} is a private or local network address. "
            f"An operator can allow it in {PRIVATE_HOSTS_ENV}]")


def _address_refusal(exc: BaseException | None) -> guarded.AddressRefused | None:
    """The address rule's refusal behind an httpx error, if that is what it was."""
    seen = 0
    while exc is not None and seen < 10:
        if isinstance(exc, guarded.AddressRefused):
            return exc
        exc, seen = exc.__cause__ or exc.__context__, seen + 1
    return None


def _literal_refusal(url: str, rule: guarded.Rule) -> str | None:
    """Refuse a literal private address (or localhost) before any request,
    with the reason; names are checked on their resolved addresses when
    connecting."""
    host = urlparse(url).hostname or ""
    addresses = guarded._literal_addresses(host)
    if addresses is None:
        return None
    try:
        rule.check(host, addresses)
    except guarded.AddressRefused as exc:
        return _refused(exc.host, exc.reason)
    return None


def _get(url: str) -> str:
    rule = _rule()
    with guarded.client(rule=rule, timeout=_DEFAULT_TIMEOUT, deadline=2 * _DEFAULT_TIMEOUT) as client:
        for _ in range(_MAX_REDIRECTS + 1):
            if not url.lower().startswith(("http://", "https://")):
                return "[http_get: only http/https URLs are allowed]"
            if not _allowed(url):
                return f"[http_get refused: {urlparse(url).hostname} is not in HTTP_ALLOWLIST]"
            refused = _literal_refusal(url, rule)
            if refused:
                return refused
            with client.stream("GET", url, headers={"User-Agent": "hubzoid/0.1"}) as r:
                location = r.headers.get("location")
                if r.is_redirect and location:
                    url = str(r.url.join(location))
                    continue
                data = bytearray()
                for chunk in r.iter_bytes():
                    data += chunk
                    if len(data) >= _MAX_BYTES:
                        break
                body = bytes(data[:_MAX_BYTES]).decode(r.encoding or "utf-8", errors="replace")
            if len(body) > _MAX_CHARS:
                body = body[:_MAX_CHARS] + "\n[truncated]"
            return f"HTTP {r.status_code}\n\n{body}"
    return f"[http_get error: more than {_MAX_REDIRECTS} redirects]"


def make(ctx) -> list:  # noqa: ARG001
    @tool
    def http_get(url: str) -> str:
        """GET a URL and return the response body as text.

        Honors HTTP_ALLOWLIST env (comma-separated hostnames) if set. Private,
        local and cloud metadata addresses are refused.

        Args:
            url: Full URL including scheme.

        Returns:
            Response body (truncated to 50_000 chars) or an `[error: ...]` message.
        """
        if not url.lower().startswith(("http://", "https://")):
            return "[http_get: only http/https URLs are allowed]"
        try:
            return _get(url)
        except httpx.InvalidURL as exc:  # a malformed URL or redirect target
            return f"[http_get error: {exc}]"
        except httpx.HTTPError as exc:
            refusal = _address_refusal(exc)
            if refusal is not None and refusal.reason != "unresolved":
                return _refused(refusal.host, refusal.reason)
            return f"[http_get error: {exc}]"

    @tool
    def web_search(query: str, limit: int = 5) -> str:
        """Search the web via DuckDuckGo and return top results.

        Use it for public, current facts the hub's own knowledge does not
        hold. Read a result in full with http_get. Prefer the hub's
        knowledge for its own rules and data.

        Args:
            query: Search query.
            limit: Max results (default 5).

        Returns:
            Markdown bullet list of `title - url\\n  snippet`.
        """
        url = f"https://duckduckgo.com/html/?q={quote_plus(query)}"
        try:
            with httpx.Client(timeout=_DEFAULT_TIMEOUT, follow_redirects=True) as client:
                r = client.get(url, headers={"User-Agent": "hubzoid/0.1"})
            html = r.text
        except httpx.HTTPError as exc:
            return f"[web_search error: {exc}]"

        # Light HTML parsing without bs4 - enough for v1.
        results = []
        for m in re.finditer(
            r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>'
            r'.*?<a[^>]+class="result__snippet"[^>]*>(.*?)</a>',
            html, re.DOTALL,
        ):
            href, title, snippet = m.group(1), _strip_tags(m.group(2)), _strip_tags(m.group(3))
            results.append((title.strip(), href.strip(), snippet.strip()))
            if len(results) >= max(1, limit):
                break
        if not results:
            return "(no results)"
        return "\n".join(f"- **{t}** - {u}\n  {s}" for t, u, s in results)

    out: list = []
    if not _disabled("HUBZOID_DISABLE_HTTP_GET"):
        out.append(http_get)
    if not _disabled("HUBZOID_DISABLE_WEB_SEARCH"):
        out.append(web_search)
    return out


def _strip_tags(s: str) -> str:
    return re.sub(r"<[^>]+>", "", s)
