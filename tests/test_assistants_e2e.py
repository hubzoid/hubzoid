"""Settings > MCP servers end to end: a real ``hubzoid run`` with sign-in on.

The address the web app shows (GET /api/hubs/<key>/mcp, through the public
edge) is the one an assistant connects to: this test signs in to it the way
Claude Code and Codex do (OAuth discovery, dynamic client registration, PKCE,
"Allow connection", the token) and lists the agent's tools with it. Then the
person's connections page, where they revoke it. With MCP_SERVER=false the
page gets no address. Scripted model, no provider.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

pytestmark = [pytest.mark.slow, pytest.mark.timeout(240)]
REPO = Path(__file__).resolve().parents[1]
EMAIL, PASSWORD = "owner@example.com", "assistants-e2e-password-123"
CALLBACK = "http://127.0.0.1:53682/callback"  # a CLI's loopback redirect; nothing listens, the code is read off it


def _ports(n):
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


@contextmanager
def running(tmp_path, *, mcp=None, sign_in=True):
    edge, bridge = _ports(2)
    hub = tmp_path / "sales-desk"
    hub.mkdir(exist_ok=True)
    (hub / "AGENTS.md").write_text("---\nname: Sales Desk\ndescription: Answers sales questions\n---\nHelp with sales.\n")
    base = f"http://127.0.0.1:{edge}"
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "TMPDIR", "USER", "CI")}
    env.update(PATH=str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", ""),
               PYTHONPATH=str(REPO), MODEL="hubzoid-test/scripted", HUBZOID_TEST_RUNTIME="1",
               HUBZOID_TELEMETRY="false", DO_NOT_TRACK="1",
               NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost",
               HUBZOID_DISABLE_SCHEDULE="true", LITELLM_LOCAL_MODEL_COST_MAP="True")
    if sign_in:
        env.update(HUBZOID_AUTH="true", HUBZOID_MFA_REQUIRED="none", HUBZOID_PUBLIC_URL=base,
                   HUBZOID_ADMIN_EMAIL=EMAIL, HUBZOID_ADMIN_PASSWORD=PASSWORD)
    if mcp is not None:
        env["MCP_SERVER"] = mcp  # unset: `hubzoid run` turns it on for a loopback address
    log_path = tmp_path / f"run-{edge}.log"
    with log_path.open("ab") as log:
        proc = subprocess.Popen(
            [sys.executable, "-m", "hubzoid", "run", str(hub), "--port", str(edge),
             "--bridge-port", str(bridge), "--no-open", "--no-check"],
            cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            with httpx.Client(base_url=base, timeout=20, headers={"Origin": base}, trust_env=False) as client:
                deadline = time.monotonic() + 120
                while time.monotonic() < deadline:
                    assert proc.poll() is None, log_path.read_text()[-6000:]
                    try:
                        if client.get("/").status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(.2)
                else:
                    pytest.fail("startup timed out: " + log_path.read_text()[-6000:])
                if sign_in:
                    r = client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
                    assert r.status_code == 200, r.text
                yield base, client
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def _hub(client) -> str:
    agents = client.get("/api/agents").json()["agents"]
    assert agents, "the person has an agent"
    return agents[0].get("hub") or agents[0]["id"]


def _sign_in_as_an_assistant(client, url):
    """What `claude mcp login` and `codex mcp login` do with the address."""
    origin = "{0.scheme}://{0.netloc}".format(urlsplit(url))
    path = urlsplit(url).path
    anon = httpx.Client(timeout=20, trust_env=False)
    r = anon.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                  headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401 and "resource_metadata" in r.headers["www-authenticate"], r.text
    meta_url = re.search(r'resource_metadata="([^"]+)"', r.headers["www-authenticate"]).group(1)
    resource = anon.get(meta_url).json()
    assert resource["resource"] == url
    issuer = resource["authorization_servers"][0].rstrip("/")
    as_path = urlsplit(issuer).path
    md = anon.get(f"{origin}/.well-known/oauth-authorization-server{as_path}").json()

    reg = anon.post(md["registration_endpoint"], json={
        "client_name": "Assistants e2e", "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]})
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")

    # The browser step, signed in as the person: the consent page and "Allow connection".
    r = client.get(md["authorization_endpoint"], params={
        "client_id": client_id, "redirect_uri": CALLBACK, "response_type": "code", "state": "s1",
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": url,
        "scope": " ".join(md.get("scopes_supported") or [])}, follow_redirects=False)
    assert r.status_code in (302, 303), r.text
    consent = r.headers["location"]
    page = client.get(consent)
    assert page.status_code == 200 and "Allow connection" in page.text, page.text[:2000]
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    r = client.post(consent, data={"csrf": csrf, "decision": "allow"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    back = parse_qs(urlsplit(r.headers["location"]).query)
    assert back["state"] == ["s1"] and r.headers["location"].startswith(CALLBACK)

    tok = anon.post(md["token_endpoint"], data={
        "grant_type": "authorization_code", "code": back["code"][0], "redirect_uri": CALLBACK,
        "client_id": client_id, "code_verifier": verifier, "resource": url})
    assert tok.status_code == 200, tok.text
    token = tok.json()["access_token"]
    r = anon.post(url, json={"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}}},
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"})
    assert r.status_code == 200, r.text
    session = r.headers.get("mcp-session-id")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
               **({"mcp-session-id": session} if session else {})}
    anon.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)
    r = anon.post(url, json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, headers=headers)
    assert r.status_code == 200, r.text
    assert '"tools"' in r.text and '"name"' in r.text, r.text[:2000]
    assert path.endswith("/mcp")


def test_the_address_settings_shows_is_one_an_assistant_signs_in_to(tmp_path):
    with running(tmp_path) as (base, client):
        r = client.get(f"/api/hubs/{_hub(client)}/mcp")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["enabled"] is True and body["url"] == f"{base}/mcp", body
        assert body["name"] == "sales-desk" and body["remote"] is False and body["manage"] is True
        _sign_in_as_an_assistant(client, body["url"])
        # The connections page lists it, for the person to revoke.
        page = client.get(body["connections"])
        assert page.status_code == 200 and "Assistants e2e" in page.text, page.text[:2000]


def test_with_mcp_off_settings_shows_no_address(tmp_path):
    with running(tmp_path, mcp="false") as (base, client):
        body = client.get(f"/api/hubs/{_hub(client)}/mcp").json()
        assert body == {"enabled": False, "name": "sales-desk", "manage": True}
        assert client.post("/mcp", json={}).status_code == 404


def test_sign_in_off_the_owner_on_this_computer_connects(tmp_path):
    """Local mode: no sign-in, the owner allows the connection from this computer."""
    with running(tmp_path, sign_in=False) as (base, client):
        body = client.get(f"/api/hubs/{_hub(client)}/mcp").json()
        assert body["enabled"] is True and body["url"] == f"{base}/mcp", body
        _sign_in_as_an_assistant(client, body["url"])
        assert "Assistants e2e" in client.get(body["connections"]).text
