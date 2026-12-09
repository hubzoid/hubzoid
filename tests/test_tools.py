"""Behavior tests for every pre-shipped tool.

Each test invokes a tool through the openai-agents SDK's `on_invoke_tool`
interface (the same path the LLM uses at runtime), so we exercise the
JSON-schema wrapper, not just the inner closure. Mocks `httpx.Client`
for the web tools so the tests stay offline.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from types import SimpleNamespace
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from agents.tool_context import ToolContext

from hubzoid.loaders.knowledge import LoadedKnowledge
from hubzoid.loaders.skills import LoadedSkill
from hubzoid.tools import (
    current_time as ct_mod,
    files as files_mod,
    knowledge as knowledge_mod,
    render as render_mod,
    skills_tool as skills_mod,
    web_http as web_mod,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _call(tool, **kwargs: Any) -> str:
    """Invoke a FunctionTool via the SDK's tool-invocation path."""
    args = json.dumps(kwargs)
    ctx = ToolContext(
        context=None,
        tool_name=tool.name,
        tool_call_id="test",
        tool_arguments=args,
    )
    return asyncio.run(tool.on_invoke_tool(ctx, args))


def _by_name(tools: list, name: str):
    for t in tools:
        if t.name == name:
            return t
    raise KeyError(f"tool {name!r} not in {[t.name for t in tools]}")


@dataclass
class _Ctx:
    """Minimal HubContext stand-in. Mirrors the fields tools actually read."""
    hub_dir: Path
    output_dir: Path
    session_id: str = "test-session"
    settings: Any = None
    skills: list = None
    knowledge: list = None

    def __post_init__(self):
        if self.skills is None:
            self.skills = []
        if self.knowledge is None:
            self.knowledge = []


@pytest.fixture
def ctx(tmp_path: Path) -> _Ctx:
    hub = tmp_path / "hub"
    hub.mkdir()
    out = hub / "output" / "sess"
    out.mkdir(parents=True)
    return _Ctx(hub_dir=hub, output_dir=out)


# ---------------------------------------------------------------------------
# files
# ---------------------------------------------------------------------------


def test_read_file_reads_under_hub(ctx):
    (ctx.hub_dir / "hello.txt").write_text("hello world", encoding="utf-8")
    read_file = _by_name(files_mod.make(ctx), "read_file")
    assert _call(read_file, path="hello.txt") == "hello world"


def test_read_file_refuses_outside_hub(ctx, tmp_path):
    (tmp_path / "outside.txt").write_text("nope", encoding="utf-8")
    read_file = _by_name(files_mod.make(ctx), "read_file")
    result = _call(read_file, path=str(tmp_path / "outside.txt"))
    assert "outside the hub directory" in result


def test_read_file_missing(ctx):
    read_file = _by_name(files_mod.make(ctx), "read_file")
    assert "not found" in _call(read_file, path="nope.txt")


def test_read_file_truncates_large_and_writes_overflow(ctx):
    big = "x" * 50_000
    (ctx.hub_dir / "big.txt").write_text(big, encoding="utf-8")
    read_file = _by_name(files_mod.make(ctx), "read_file")
    out = _call(read_file, path="big.txt")
    assert "truncated at 25,000" in out
    assert "Full output saved to" in out
    assert "read-overflow-" in out
    # Truncated head + footer is well under the original size.
    assert len(out) < 30_000


def test_read_file_offset_and_limit(ctx):
    (ctx.hub_dir / "abc.txt").write_text("abcdefghij", encoding="utf-8")
    read_file = _by_name(files_mod.make(ctx), "read_file")
    assert _call(read_file, path="abc.txt", offset=3, limit=4) == "defg"


def test_list_files_caps_with_refine_hint(ctx):
    for i in range(120):
        (ctx.hub_dir / f"f{i:03d}.txt").write_text("x")
    list_files = _by_name(files_mod.make(ctx), "list_files")
    out = _call(list_files, glob="*.txt")
    assert "Showing 100 of 120" in out
    assert "Refine" in out


def test_list_files_globs(ctx):
    (ctx.hub_dir / "a.md").write_text("a")
    (ctx.hub_dir / "b.md").write_text("b")
    (ctx.hub_dir / "c.txt").write_text("c")
    list_files = _by_name(files_mod.make(ctx), "list_files")
    out = _call(list_files, glob="*.md")
    assert "a.md" in out and "b.md" in out and "c.txt" not in out


def test_list_files_empty(ctx):
    list_files = _by_name(files_mod.make(ctx), "list_files")
    assert _call(list_files, glob="nothing*") == ""


def test_write_artifact_refuses_invalid_filename(ctx):
    """`../../etc/passwd` sanitises to `passwd` (basename), but we test ../
    in isolation which leaves nothing."""
    write_artifact = _by_name(files_mod.make(ctx), "write_artifact")
    result = _call(write_artifact, filename="../..", content="x")
    assert "refused" in result.lower() or "empty filename" in result.lower()


# ---------------------------------------------------------------------------
# skills
# ---------------------------------------------------------------------------


def _skill(name: str, body: str = "skill body", description: str = "desc") -> LoadedSkill:
    from hubzoid.loaders.skills import SkillSpec
    spec = SkillSpec(name=name, description=description)
    return LoadedSkill(spec=spec, body=body, source_path=Path(f"/tmp/skills/{name}/SKILL.md"))


def test_list_skills_empty(ctx):
    list_skills = _by_name(skills_mod.make(ctx), "list_skills")
    assert "no skills" in _call(list_skills).lower()


def test_list_skills_with_skills(ctx):
    ctx.skills = [_skill("alpha", description="first"), _skill("beta", description="second")]
    list_skills = _by_name(skills_mod.make(ctx), "list_skills")
    out = _call(list_skills)
    assert "alpha" in out and "beta" in out
    assert "first" in out and "second" in out


def test_load_skill_returns_body(ctx):
    ctx.skills = [_skill("alpha", body="step one\nstep two")]
    load_skill = _by_name(skills_mod.make(ctx), "load_skill")
    assert "step one" in _call(load_skill, name="alpha")


def test_load_skill_missing(ctx):
    ctx.skills = [_skill("alpha")]
    load_skill = _by_name(skills_mod.make(ctx), "load_skill")
    out = _call(load_skill, name="beta")
    assert "no skill" in out.lower()


# ---------------------------------------------------------------------------
# knowledge
# ---------------------------------------------------------------------------


def _kn(name: str, body: str = "kn body", description: str = "desc") -> LoadedKnowledge:
    return LoadedKnowledge(name=name, description=description, body=body)


def _write_kn(ctx, name: str, body: str = "kn body", description: str = "desc") -> None:
    """Persist a knowledge doc to disk. read_knowledge/list_knowledge are
    disk-live (re-scan each call), so tests must write real files, not just
    populate ctx.knowledge."""
    kdir = ctx.hub_dir / "knowledge"
    kdir.mkdir(parents=True, exist_ok=True)
    (kdir / f"{name}.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n{body}\n"
    )


def test_list_knowledge_empty(ctx):
    list_knowledge = _by_name(knowledge_mod.make(ctx), "list_knowledge")
    assert "no knowledge" in _call(list_knowledge).lower()


def test_list_knowledge_with_docs(ctx):
    _write_kn(ctx, "intro", description="overview")
    _write_kn(ctx, "api", description="endpoints")
    list_knowledge = _by_name(knowledge_mod.make(ctx), "list_knowledge")
    out = _call(list_knowledge)
    assert "intro" in out and "api" in out


def test_read_knowledge_returns_body(ctx):
    _write_kn(ctx, "intro", body="hello there")
    read_knowledge = _by_name(knowledge_mod.make(ctx), "read_knowledge")
    assert _call(read_knowledge, name="intro").strip() == "hello there"


def test_read_knowledge_missing_lists_available(ctx):
    _write_kn(ctx, "intro")
    read_knowledge = _by_name(knowledge_mod.make(ctx), "read_knowledge")
    out = _call(read_knowledge, name="nope")
    assert "no document" in out
    assert "intro" in out  # menu of what IS available


# ---------------------------------------------------------------------------
# render_jinja
# ---------------------------------------------------------------------------


def test_render_jinja_basic(ctx):
    render_jinja = _by_name(render_mod.make(ctx), "render_jinja")
    out = _call(render_jinja, template="Hello {{ name }}!", context_json='{"name": "world"}')
    assert out == "Hello world!"


def test_render_jinja_empty_context(ctx):
    render_jinja = _by_name(render_mod.make(ctx), "render_jinja")
    out = _call(render_jinja, template="static", context_json="{}")
    assert out == "static"


def test_render_jinja_invalid_json(ctx):
    render_jinja = _by_name(render_mod.make(ctx), "render_jinja")
    out = _call(render_jinja, template="{{ name }}", context_json="not json")
    assert "[render_jinja" in out or "error" in out.lower()


# ---------------------------------------------------------------------------
# current_time
# ---------------------------------------------------------------------------


def test_current_time_utc_default(ctx):
    current_time = _by_name(ct_mod.make(ctx), "current_time")
    out = _call(current_time)
    # ISO 8601 with +00:00 for UTC, e.g. 2026-05-20T12:34:56+00:00
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$", out), out


def test_current_time_named_zone(ctx):
    current_time = _by_name(ct_mod.make(ctx), "current_time")
    out = _call(current_time, zone="Asia/Kolkata")
    assert out.endswith("+05:30"), out


def test_current_time_unknown_zone(ctx):
    current_time = _by_name(ct_mod.make(ctx), "current_time")
    out = _call(current_time, zone="Mars/Olympus_Mons")
    assert "unknown timezone" in out


# ---------------------------------------------------------------------------
# web_http: http_get + web_search (+ env-disable toggles)
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, text: str, status_code: int = 200):
        self.text = text
        self.status_code = status_code


class _FakeClient:
    last_url: str | None = None

    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, headers=None):
        type(self).last_url = url
        return type(self)._response_for(url)

    @classmethod
    def _response_for(cls, url):
        return _FakeResponse("OK")


@pytest.fixture
def fake_httpx(monkeypatch):
    """Replace httpx.Client with a settable fake. Returns the class for assertions."""
    class C(_FakeClient):
        last_url = None

    monkeypatch.setattr(web_mod.httpx, "Client", C)
    return C


@pytest.fixture
def web_get(ctx, monkeypatch):
    """http_get with the connectors' client served in-process: ``routes`` maps a
    URL to a response, and ``seen`` lists the URLs requested."""
    import httpx

    from hubzoid.connectors import http as guarded

    for name in ("HTTP_ALLOWLIST", "HUBZOID_DISABLE_HTTP_GET", web_mod.PRIVATE_HOSTS_ENV):
        monkeypatch.delenv(name, raising=False)
    routes: dict[str, httpx.Response] = {}
    seen: list[str] = []

    def handler(request):
        seen.append(str(request.url))
        return routes.get(str(request.url), httpx.Response(404, text="missing"))

    monkeypatch.setattr(guarded, "_transport", httpx.MockTransport(handler))
    tool = _by_name(web_mod.make(ctx), "http_get")
    return SimpleNamespace(call=lambda url: _call(tool, url=url), routes=routes, seen=seen)


def test_http_get_returns_body(web_get):
    import httpx

    web_get.routes["https://example.com"] = httpx.Response(200, text="body bytes")
    out = web_get.call("https://example.com")
    assert "HTTP 200" in out and "body bytes" in out
    assert web_get.seen == ["https://example.com"]


def test_http_get_blocks_non_http(ctx):
    http_get = _by_name(web_mod.make(ctx), "http_get")
    assert "only http/https" in _call(http_get, url="file:///etc/passwd")


def test_http_get_honors_allowlist(web_get, monkeypatch):
    import httpx

    monkeypatch.setenv("HTTP_ALLOWLIST", "example.com")
    assert "refused" in web_get.call("https://evil.com")
    web_get.routes["https://example.com"] = httpx.Response(200, text="ok")
    assert "HTTP 200" in web_get.call("https://example.com")
    assert web_get.seen == ["https://example.com"]


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8000/admin", "http://localhost/", "http://[::1]/", "http://10.0.0.5/",
    "http://192.168.1.1/", "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/", "http://[::127.0.0.1]/",
    "http://[::ffff:0:7f00:1]/",
])
def test_http_get_refuses_private_and_local_addresses(web_get, url):
    out = web_get.call(url)
    assert "refused" in out and "HUBZOID_HTTP_GET_PRIVATE_HOSTS" in out
    assert web_get.seen == []                       # nothing was requested


@pytest.mark.parametrize("url", ["http://169.254.169.254/latest/meta-data/", "http://[fd00:ec2::254]/",
                                 "http://169.254.170.2/v2/credentials"])
def test_http_get_never_reaches_cloud_metadata_even_when_listed(web_get, monkeypatch, url):
    monkeypatch.setenv(web_mod.PRIVATE_HOSTS_ENV, "169.254.169.254,fd00:ec2::254,169.254.170.2")
    assert "cloud metadata" in web_get.call(url)
    assert web_get.seen == []


def test_http_get_checks_every_redirect(web_get):
    import httpx

    web_get.routes["https://example.com/a"] = httpx.Response(302, headers={"location": "/b"})
    web_get.routes["https://example.com/b"] = httpx.Response(200, text="moved here")
    assert "moved here" in web_get.call("https://example.com/a")
    web_get.routes["https://example.com/c"] = httpx.Response(
        302, headers={"location": "http://169.254.169.254/latest/meta-data/"})
    assert "cloud metadata" in web_get.call("https://example.com/c")
    web_get.routes["https://example.com/d"] = httpx.Response(307, headers={"location": "http://127.0.0.1:8000/"})
    assert "refused" in web_get.call("https://example.com/d")
    web_get.routes["https://example.com/e"] = httpx.Response(302, headers={"location": "file:///etc/passwd"})
    assert "only http/https" in web_get.call("https://example.com/e")
    assert not any("169.254" in u or "127.0.0.1" in u for u in web_get.seen)


def test_http_get_answers_a_malformed_redirect_in_words(web_get):
    import httpx

    web_get.routes["https://example.com/bad"] = httpx.Response(302, headers={"location": "http://[::1"})
    assert web_get.call("https://example.com/bad").startswith("[http_get error:")


def test_http_get_stops_after_five_redirects(web_get):
    import httpx

    web_get.routes["https://example.com/loop"] = httpx.Response(302, headers={"location": "/loop"})
    assert "more than 5 redirects" in web_get.call("https://example.com/loop")
    assert len(web_get.seen) == 6


def test_http_get_allowlist_applies_to_redirects(web_get, monkeypatch):
    import httpx

    monkeypatch.setenv("HTTP_ALLOWLIST", "example.com")
    web_get.routes["https://example.com/x"] = httpx.Response(302, headers={"location": "https://evil.com/"})
    assert "not in HTTP_ALLOWLIST" in web_get.call("https://example.com/x")


def test_http_get_private_hosts_setting_allows_a_listed_host(web_get, monkeypatch):
    import httpx

    monkeypatch.setenv(web_mod.PRIVATE_HOSTS_ENV, "127.0.0.1, wiki.corp.example")
    web_get.routes["http://127.0.0.1:9000/page"] = httpx.Response(200, text="local page")
    assert "local page" in web_get.call("http://127.0.0.1:9000/page")
    assert "refused" in web_get.call("http://10.0.0.5/")      # only the listed host


def test_http_get_checks_the_resolved_address_of_a_name(ctx, monkeypatch):
    """A public-looking name that resolves to a private address is refused when
    connecting, before any byte is sent (DNS rebinding included: the connection
    goes only to the addresses that were checked)."""
    from hubzoid.connectors import http as guarded

    for name in ("HTTP_ALLOWLIST", "HUBZOID_DISABLE_HTTP_GET", web_mod.PRIVATE_HOSTS_ENV,
                 "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(guarded, "_transport", None)
    monkeypatch.setattr(guarded, "_resolve", lambda host, port: ["10.1.2.3"])
    opened: list = []
    monkeypatch.setattr(guarded.httpcore.SyncBackend, "connect_tcp", lambda *a, **k: opened.append(a))
    tool = _by_name(web_mod.make(ctx), "http_get")
    out = _call(tool, url="https://internal.example.com/")
    assert "refused" in out and "internal.example.com" in out
    monkeypatch.setattr(guarded, "_resolve", lambda host, port: ["169.254.169.254"])
    assert "cloud metadata" in _call(tool, url="http://metadata.example.com/")
    assert opened == []


def test_http_get_disabled_via_env(ctx, monkeypatch):
    monkeypatch.setenv("HUBZOID_DISABLE_HTTP_GET", "true")
    monkeypatch.delenv("HUBZOID_DISABLE_WEB_SEARCH", raising=False)
    tool_names = {t.name for t in web_mod.make(ctx)}
    assert "http_get" not in tool_names
    assert "web_search" in tool_names  # the other one still ships


def test_web_search_parses_results(ctx, fake_httpx, monkeypatch):
    monkeypatch.delenv("HUBZOID_DISABLE_WEB_SEARCH", raising=False)
    html = """
    <a class="result__a" href="https://a.example.com">Title One</a>
    <a class="result__snippet">snippet one</a>
    <a class="result__a" href="https://b.example.com">Title Two</a>
    <a class="result__snippet">snippet two</a>
    """
    fake_httpx._response_for = classmethod(lambda cls, u: _FakeResponse(html))
    web_search = _by_name(web_mod.make(ctx), "web_search")
    out = _call(web_search, query="hubzoid", limit=5)
    assert "Title One" in out and "Title Two" in out
    assert "https://a.example.com" in out


def test_web_search_no_results(ctx, fake_httpx, monkeypatch):
    monkeypatch.delenv("HUBZOID_DISABLE_WEB_SEARCH", raising=False)
    fake_httpx._response_for = classmethod(lambda cls, u: _FakeResponse("<html></html>"))
    web_search = _by_name(web_mod.make(ctx), "web_search")
    out = _call(web_search, query="hubzoid")
    assert out == "(no results)"


def test_web_search_disabled_via_env(ctx, monkeypatch):
    monkeypatch.setenv("HUBZOID_DISABLE_WEB_SEARCH", "true")
    monkeypatch.delenv("HUBZOID_DISABLE_HTTP_GET", raising=False)
    tool_names = {t.name for t in web_mod.make(ctx)}
    assert "web_search" not in tool_names
    assert "http_get" in tool_names


def test_both_web_tools_disabled(ctx, monkeypatch):
    monkeypatch.setenv("HUBZOID_DISABLE_HTTP_GET", "true")
    monkeypatch.setenv("HUBZOID_DISABLE_WEB_SEARCH", "true")
    tools = web_mod.make(ctx)
    assert tools == []


def test_a_chats_overflow_is_readable_but_not_a_document(ctx):
    import re

    from hubzoid import _request_ctx, memory

    (ctx.hub_dir / "big.txt").write_text("x" * 40_000 + "TAIL", encoding="utf-8")
    read_file = _by_name(files_mod.make(ctx), "read_file")
    with _request_ctx.chat_scope("web-overflow-chat"):
        out = _call(read_file, path="big.txt")
        spill = re.search(r"saved to `([^`]+)`", out).group(1)
        assert "/tool-output/" in spill
        assert _call(read_file, path=spill, offset=40_000, limit=10) == "TAIL"
    artifacts = memory.chat_artifact_dir(ctx.hub_dir, "web-overflow-chat")
    assert not [p for p in artifacts.iterdir() if p.is_file()]  # only top-level files become documents
