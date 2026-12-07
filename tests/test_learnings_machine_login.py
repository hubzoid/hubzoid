"""Saving learnings to a hub's own checkout with this machine's own Git login
(2.2.1), next to ``HUBZOID_LEARNINGS_TOKEN``.

A local Git server that needs a user name and password stands in for GitHub:

* No token, the hub's own checkout: the push signs in with the credential
  helper the machine already uses for that repository, as a plain ``git push``
  would. Only ``credential.*`` settings are taken from the machine's Git
  configuration: nothing else from it runs.
* No token, a hub built into an image (``HUBZOID_LEARNINGS_REPO``): never the
  machine's login. Blocked, with what to set.
* The pull request with no token asks the same helper, for that repository only.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hubzoid.learnings import publisher, service as ls, view
from tests.chat_helpers import make_hub

ANA, REV, OWNER = "ana@example.org", "rev@example.org", "owner@example.org"
PRICE = "Orders over 5,000 need one check."
USER, PASSWORD = "builder", "s3cret-pass"

pytestmark = pytest.mark.slow


def _git(path, *args, env=None):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True,
                          env=env).stdout


class _GitServer:
    """Git smart HTTP with Basic sign-in, plus a tiny GitHub API for pull requests."""

    def __init__(self, root):
        self.root, self.seen, self.api = str(root), [], []
        good = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
        server = self

        class H(BaseHTTPRequestHandler):
            def _go(self):
                auth = self.headers.get("Authorization") or ""
                if self.path.startswith("/repos/"):
                    return self._api(auth)
                server.seen.append("ok" if auth == good else ("bad" if auth else "none"))
                if auth != good:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="test"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                path, _, query = self.path.partition("?")
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                env = {**os.environ, "GIT_PROJECT_ROOT": server.root, "GIT_HTTP_EXPORT_ALL": "1",
                       "PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": self.command,
                       "REMOTE_USER": USER, "CONTENT_TYPE": self.headers.get("Content-Type") or "",
                       "CONTENT_LENGTH": str(len(body))}
                out = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True).stdout
                head, _, rest = out.partition(b"\r\n\r\n")
                status, headers = 200, []
                for line in head.split(b"\r\n"):
                    k, _, v = line.decode().partition(":")
                    if k.lower() == "status":
                        status = int(v.strip().split()[0])
                    elif k:
                        headers.append((k, v.strip()))
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(rest)))
                self.end_headers()
                self.wfile.write(rest)

            def _api(self, auth):
                server.api.append((self.command, self.path.split("?")[0], auth))
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                if auth != f"Bearer {PASSWORD}":
                    body, code = b'{"message":"Bad credentials"}', 401
                elif self.command == "GET":
                    body, code = b"[]", 200
                elif self.path.endswith("/pulls"):
                    body, code = json.dumps({"number": 7, "html_url": "https://github.com/acme/hubs/pull/7"}).encode(), 201
                else:
                    body, code = b"{}", 200
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = _go

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def base(self):
        return f"http://127.0.0.1:{self.port}"


@pytest.fixture
def server(tmp_path):
    root = tmp_path / "srv"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(root / "hubs.git")], check=True)
    s = _GitServer(root)
    yield s
    s.httpd.shutdown()


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """This machine's Git setup: its own home, no system configuration."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("HUBZOID_LEARNINGS_TOKEN", raising=False)
    monkeypatch.delenv("HUBZOID_LEARNINGS_REPO", raising=False)
    monkeypatch.setenv("HUBZOID_LEARNINGS_PUBLISH_SYNC", "1")
    return home


@pytest.fixture
def hub(tmp_path, monkeypatch, machine, server):
    """A hub that is its own Git checkout, cloned from the server."""
    hub = make_hub(tmp_path, monkeypatch, name="price-agent")
    (hub / "knowledge").mkdir(exist_ok=True)
    (hub / "knowledge" / "pricing.md").write_text(f"---\nname: pricing\ndescription: Prices\n---\n\n# Pricing\n\n{PRICE}\n")
    (hub / ".gitignore").write_text(".hubzoid/\n*.db*\n.env*\n")
    from hubzoid import access, migrations
    from hubzoid.db import operational_engine

    migrations.upgrade(operational_engine(hub), "operational")
    gs = access.store_for(hub)
    gs.grant(OWNER, hub.name, "manage_access", actor="t")
    gs.grant(REV, hub.name, "review_learnings", actor="t")
    gs.grant(ANA, hub.name, "suggest_learnings", actor="t")
    for who in (OWNER, ANA, REV):
        gs.grant(who, hub.name, "use_hub", actor="t")
    view.invalidate(hub)
    _git(hub, "init", "-q", "-b", "main")
    _git(hub, "add", "-A")
    _git(hub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "start")
    _git(hub, "push", "-q", str(tmp_path / "srv" / "hubs.git"), "HEAD:main")
    _git(hub, "remote", "add", "origin", f"{server.base}/hubs.git")
    _git(hub, "config", "branch.main.remote", "origin")
    _git(hub, "config", "branch.main.merge", "refs/heads/main")
    return hub


def _store_login(where, server, *, repo_local=None):
    """Save the sign-in with Git's own `store` helper, as `git push` would after a prompt."""
    creds = where / ".git-credentials"
    creds.write_text(f"http://{USER}:{PASSWORD}@127.0.0.1:{server.port}\n")
    helper = f"store --file {creds}"
    if repo_local is not None:
        _git(repo_local, "config", "credential.helper", helper)
    else:
        (where / ".gitconfig").write_text(f"[credential]\n\thelper = {helper}\n")


def _approve(hub):
    ch = ls.suggest(hub, actor=ANA, via="chat", path="knowledge/pricing.md", kind="correct", title="Second check",
                    find_text=PRICE, new_text="Orders over 5,000 need a second check.", origin="own_words")
    ls.decide(hub, ch["id"], actor=REV, decision="approve")
    return ch


def _remote_file(tmp_path, rel):
    r = subprocess.run(["git", "--git-dir", str(tmp_path / "srv" / "hubs.git"), "show", f"main:{rel}"],
                       capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def test_the_hub_checkout_pushes_with_this_machines_git_login(hub, machine, server, tmp_path):
    _store_login(machine, server)                       # the machine's own (global) Git login
    t = publisher.target(hub)
    assert (t["mode"], t["login"]) == ("push", "machine")
    assert "with this machine's Git login" in publisher.describe(hub, t)
    ch = _approve(hub)
    last = publisher.last_finished(hub)
    assert last["state"] == "pushed", last
    assert "second check" in _remote_file(tmp_path, "knowledge/pricing.md")
    assert "ok" in server.seen
    # The hub's own folder followed, so it reads as saved.
    assert ls.status_line(hub, ls.get(hub, ch["id"]))["files"] == "in_files"


def test_a_login_kept_in_the_checkout_itself_works_too(hub, machine, server, tmp_path):
    _store_login(tmp_path, server, repo_local=hub)
    _approve(hub)
    assert publisher.last_finished(hub)["state"] == "pushed"


def test_no_login_anywhere_is_blocked_and_never_prompts(hub, machine, server):
    _approve(hub)
    last = publisher.last_finished(hub)
    assert last["state"] == "blocked", last["problem"]
    assert "ok" not in server.seen
    # What the helper said is not kept: it may echo what it holds.
    assert last["problem"].endswith("Git could not sign in with this machine's login (authentication failed).")
    st = publisher.status(hub)
    assert st["stuck"] is True and st["kept"] is False and st["login"] == "machine"


def test_only_credential_settings_come_from_the_machine(hub, machine, server, tmp_path):
    """A filter, an alias or a URL rewrite in the machine's Git configuration
    never applies to a publish: only how it signs in does."""
    _store_login(machine, server)
    marker = tmp_path / "filter-ran"
    with open(machine / ".gitconfig", "a") as fh:
        fh.write(f'[filter "boom"]\n\tclean = touch {marker}; cat\n'
                 f'[url "http://127.0.0.1:1/"]\n\tinsteadOf = {server.base}/\n'
                 f"[core]\n\thooksPath = {tmp_path / 'nohooks'}\n")
    (hub / ".gitattributes").write_text("*.md filter=boom\n")
    pairs = publisher._machine_credentials(hub)
    assert pairs and all(k.startswith("credential.") for k, _ in pairs)
    env = publisher._env(None, local=False, machine=pairs)
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
    keys = {env[f"GIT_CONFIG_KEY_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert "credential.helper" in keys and "core.hooksPath" in keys and "credential.interactive" in keys
    n = int(env["GIT_CONFIG_COUNT"])
    last_key = (env[f"GIT_CONFIG_KEY_{n - 1}"], env[f"GIT_CONFIG_VALUE_{n - 1}"])
    assert last_key == ("credential.interactive", "false")         # never a sign-in window
    assert not any(k.startswith(("filter.", "url.")) for k in keys)
    assert env["GIT_SSH_COMMAND"] == "ssh -o BatchMode=yes" and env["GIT_TERMINAL_PROMPT"] == "0"
    _approve(hub)
    assert publisher.last_finished(hub)["state"] == "pushed"
    assert not marker.exists()


def test_a_hub_built_into_an_image_never_uses_the_machine_login(hub, machine, server, tmp_path, monkeypatch):
    _store_login(machine, server)
    monkeypatch.setenv("HUBZOID_LEARNINGS_REPO", f"{server.base}/hubs.git")
    t = publisher.target(hub)
    assert t["login"] is None
    _approve(hub)
    assert publisher.last_finished(hub)["state"] == "blocked"
    assert "ok" not in server.seen


def test_a_token_still_wins(hub, machine, server, monkeypatch):
    monkeypatch.setenv("HUBZOID_LEARNINGS_TOKEN", PASSWORD)
    t = publisher.target(hub)
    assert t["login"] == "token"
    assert "with HUBZOID_LEARNINGS_TOKEN" in publisher.describe(hub, t)


def test_the_pull_request_asks_the_machine_login_for_that_repository(hub, machine, server, monkeypatch):
    _store_login(machine, server)
    monkeypatch.setenv("HUBZOID_GITHUB_API_URL", server.base)
    monkeypatch.setattr(publisher, "_github_repo", lambda url: "acme/hubs")
    t = publisher.target(hub)
    with publisher._git_session(t["url"], t) as (env, _secrets):
        link, note = publisher._pull_request(t, "hubzoid/publish/price-agent", "main", "Learnings", env=env)
    assert (link, note) == ("https://github.com/acme/hubs/pull/7", None)
    assert all(auth == f"Bearer {PASSWORD}" for _m, _p, auth in server.api)


def test_without_any_login_the_pull_request_is_a_link_to_open(hub, machine, server, monkeypatch):
    monkeypatch.setenv("HUBZOID_GITHUB_API_URL", server.base)
    monkeypatch.setattr(publisher, "_github_repo", lambda url: "acme/hubs")
    t = publisher.target(hub)
    with publisher._git_session(t["url"], t) as (env, _secrets):
        link, note = publisher._pull_request(t, "hubzoid/publish/price-agent", "main", "Learnings", env=env)
    assert link is None
    assert note == ("Branch hubzoid/publish/price-agent is pushed. Open the pull request: "
                    "https://github.com/acme/hubs/compare/main...hubzoid/publish/price-agent?expand=1")
    assert server.api == []


@pytest.mark.parametrize("url,repo", [
    ("git@github.com:acme/hubs.git", "acme/hubs"),
    ("ssh://git@github.com/acme/hubs.git", "acme/hubs"),
    ("https://github.com/acme/hubs.git", "acme/hubs"),
    ("https://x-access-token:abc@github.com/acme/hubs", "acme/hubs"),
    ("git@gitlab.com:acme/hubs.git", None),
])
def test_github_addresses_in_every_form(url, repo):
    assert publisher._github_repo(url) == repo


def test_a_token_turns_a_github_ssh_address_into_https():
    assert publisher._https_for_token("git@github.com:acme/hubs.git") == "https://github.com/acme/hubs.git"
    assert publisher._https_for_token("/srv/hubs.git") == "/srv/hubs.git"
