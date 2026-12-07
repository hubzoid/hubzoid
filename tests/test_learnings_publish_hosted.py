"""Publishing from a hub with no Git checkout (built into an image): the hub's
own publish branch in a shared repository, the pull request, a refused push,
restart recovery, and a scheduled task's files through the publisher."""
from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hubzoid import learnings, schedule_publish, schedule_runner as runner, scheduling as sch
from hubzoid.hub_changes import service as hc
from hubzoid.learnings import publisher, service as ls, view
from hubzoid.learnings.store import ensure, hub_id, now, publishes
from tests.chat_helpers import make_hub

OWNER, ANA, REV = "owner@example.org", "ana@example.org", "rev@example.org"
PRICE = "Orders over 5,000 need one check."
SUB = "Sales/price-agent"

pytestmark = pytest.mark.slow


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True).stdout


def _show(remote, ref_path):
    r = subprocess.run(["git", "--git-dir", str(remote), "show", ref_path], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def _branches(remote):
    return set(subprocess.run(["git", "--git-dir", str(remote), "for-each-ref", "--format=%(refname:short)",
                               "refs/heads"], capture_output=True, text=True).stdout.split())


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """A hub with no checkout, like one built into an image."""
    monkeypatch.setenv("HUBZOID_LEARNINGS_PUBLISH_SYNC", "1")
    hub = make_hub(tmp_path, monkeypatch, name="price-agent")
    (hub / "knowledge").mkdir(exist_ok=True)
    (hub / "knowledge" / "pricing.md").write_text(f"---\nname: pricing\ndescription: Prices\n---\n\n# Pricing\n\n{PRICE}\n")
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
    return hub


@pytest.fixture
def mono(hub, tmp_path, monkeypatch):
    """A repository that holds several hubs, this one in the folder SUB."""
    bare = tmp_path / "mono.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(bare), str(seed)], check=True, capture_output=True)
    for folder in (SUB, "Ops/other-agent"):
        dest = seed / folder
        shutil.copytree(hub, dest, ignore=shutil.ignore_patterns(".hubzoid", ".env*", "*.db*"))
    _git(seed, "add", "-A")
    _git(seed, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "start")
    _git(seed, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setenv("HUBZOID_LEARNINGS_REPO", str(bare))
    monkeypatch.setenv("HUBZOID_LEARNINGS_SUBDIR", SUB)
    return bare


def _settings(hub, text):
    (hub / "hubzoid.yaml").write_text(text)


def _approve(hub, **kw):
    args = dict(actor=ANA, via="chat", path="knowledge/pricing.md", kind="correct", title="Second check",
                find_text=PRICE, new_text="Orders over 5,000 need a second check.", origin="own_words")
    args.update(kw)
    ch = ls.suggest(hub, **args)
    ls.decide(hub, ch["id"], actor=REV, decision="approve")
    return ch


def _protect_main(remote):
    hook = remote / "hooks" / "pre-receive"
    hook.write_text('#!/bin/sh\nwhile read old new ref; do\n  if [ "$ref" = "refs/heads/main" ]; then\n'
                    '    echo "protected branch hook declined" >&2; exit 1\n  fi\ndone\n')
    hook.chmod(0o755)


def _merge(remote, branch, tmp_path):
    """What a person or the repository's automation does: merge the publish branch into main."""
    work = tmp_path / f"merge-{len(list(tmp_path.iterdir()))}"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True)
    _git(work, "-c", "user.name=m", "-c", "user.email=m@m", "merge", "-q", "--no-ff", "-m", "merge", f"origin/{branch}")
    hook = remote / "hooks" / "pre-receive"
    held = hook.read_text() if hook.exists() else None
    if held:
        hook.unlink()
    _git(work, "push", "-q", "origin", "HEAD:main")
    if held:
        hook.write_text(held)
        hook.chmod(0o755)


# -- the publish branch --------------------------------------------------------------------
def test_push_goes_straight_to_main_when_allowed(hub, mono):
    _approve(hub)
    last = publisher.last_finished(hub)
    assert last["state"] == "pushed" and last["branch"] == "main", last
    assert "second check" in _show(mono, f"main:{SUB}/knowledge/pricing.md")
    assert PRICE in _show(mono, "main:Ops/other-agent/knowledge/pricing.md")     # only this hub's folder
    assert _branches(mono) == {"main"}


def test_each_hub_has_its_own_publish_branch(hub, mono, monkeypatch):
    _settings(hub, "learning:\n  publish: pull_request\n")
    _approve(hub)
    mine = f"hubzoid/publish/{SUB}"
    assert publisher.last_finished(hub)["branch"] == mine
    assert "second check" in _show(mono, f"{mine}:{SUB}/knowledge/pricing.md")
    assert PRICE in _show(mono, f"main:{SUB}/knowledge/pricing.md")
    tip = _git(mono, "rev-parse", mine).strip()

    # Another hub of the same repository publishes: this hub's branch is untouched.
    monkeypatch.setenv("HUBZOID_LEARNINGS_SUBDIR", "Ops/other-agent")
    assert publisher.run_now(hub, actor=OWNER)["branch"] == "hubzoid/publish/Ops/other-agent"
    assert _git(mono, "rev-parse", mine).strip() == tip
    assert "second check" in _show(mono, "hubzoid/publish/Ops/other-agent:Ops/other-agent/knowledge/pricing.md")
    assert PRICE in _show(mono, f"hubzoid/publish/Ops/other-agent:{SUB}/knowledge/pricing.md")


def test_a_named_publish_branch_gets_the_folder_too(hub, mono):
    _settings(hub, "learning:\n  publish_branch: learnings\n")
    _approve(hub)
    assert publisher.last_finished(hub)["branch"] == f"learnings/{SUB}"
    assert publisher.status(hub)["branch"] == f"learnings/{SUB}"


def test_a_refused_push_falls_back_to_the_publish_branch(hub, mono):
    _protect_main(mono)
    _approve(hub)
    last = publisher.last_finished(hub)
    assert last["state"] == "pushed" and last["branch"] == f"hubzoid/publish/{SUB}", last
    assert PRICE in _show(mono, f"main:{SUB}/knowledge/pricing.md")
    assert "second check" in _show(mono, f"hubzoid/publish/{SUB}:{SUB}/knowledge/pricing.md")


def test_push_only_is_blocked_by_a_refused_push(hub, mono):
    _settings(hub, "learning:\n  publish: push\n")
    _protect_main(mono)
    _approve(hub)
    last = publisher.last_finished(hub)
    assert last["state"] == "blocked" and "may not push" in last["problem"], last
    assert _branches(mono) == {"main"}


def test_wrong_folder_is_blocked_and_writes_nothing(hub, mono, monkeypatch):
    monkeypatch.setenv("HUBZOID_LEARNINGS_SUBDIR", "Sales")          # a folder, but not an agent
    before = _git(mono, "rev-parse", "main")
    _approve(hub)
    last = publisher.last_finished(hub)
    assert last["state"] == "blocked" and "HUBZOID_LEARNINGS_SUBDIR" in last["problem"], last
    assert _git(mono, "rev-parse", "main") == before and _branches(mono) == {"main"}


def test_no_git_is_blocked_with_a_plain_reason(hub, mono, monkeypatch):
    monkeypatch.setattr(publisher.shutil, "which", lambda name: None)
    _approve(hub)
    last = publisher.last_finished(hub)
    assert last["state"] == "blocked" and "Git is not installed" in last["problem"], last


# -- the pull request ----------------------------------------------------------------------
class _GitHub:
    """A stand-in for the three GitHub calls the publisher makes."""

    def __init__(self, fail=False):
        self.calls, self.open, self.fail = [], [], fail
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, code, doc):
                data = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                outer.calls.append(("GET", self.path, self.headers.get("Authorization"), None))
                self._reply(500, {}) if outer.fail else self._reply(200, outer.open)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                outer.calls.append(("POST", self.path, self.headers.get("Authorization"), body))
                if self.path.endswith("/pulls"):
                    pr = {"number": 7, "html_url": "https://github.com/acme/hubs/pull/7"}
                    outer.open.append(pr)
                    return self._reply(201, pr)
                self._reply(200, [])

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()


@pytest.fixture
def github(monkeypatch):
    gh = _GitHub()
    monkeypatch.setenv("HUBZOID_GITHUB_API_URL", gh.url)
    monkeypatch.setenv("HUBZOID_LEARNINGS_TOKEN", "tok-should-not-leak-123")
    yield gh
    gh.close()


def test_github_address_is_recognised():
    assert publisher._github_repo("https://github.com/acme/hubs.git") == "acme/hubs"
    assert publisher._github_repo("https://x-access-token@github.com/acme/hubs") == "acme/hubs"
    assert publisher._github_repo("https://gitlab.com/acme/hubs.git") is None
    assert publisher._github_repo("/srv/git/hubs.git") is None
    assert publisher._github_repo("https://github.com.evil.example/acme/hubs") is None


def test_pull_request_is_opened_once_and_labelled(hub, mono, github, monkeypatch):
    monkeypatch.setattr(publisher, "_github_repo", lambda url: "acme/hubs")
    _protect_main(mono)
    _approve(hub)
    last = publisher.last_finished(hub)
    assert last["state"] == "pushed" and last["target"] == "https://github.com/acme/hubs/pull/7", last
    kinds = [(m, p.split("?")[0]) for m, p, _, _ in github.calls]
    assert kinds == [("GET", "/repos/acme/hubs/pulls"), ("POST", "/repos/acme/hubs/pulls"),
                     ("POST", "/repos/acme/hubs/issues/7/labels")]
    opened = github.calls[1][3]
    assert opened["head"] == f"hubzoid/publish/{SUB}" and opened["base"] == "main"
    assert opened["title"] == f"Hubzoid: publish 1 approved learning ({SUB})"
    assert github.calls[2][3] == {"labels": ["hubzoid"]}
    assert all(auth == "Bearer tok-should-not-leak-123" for _, _, auth, _ in github.calls)
    assert all("tok-should-not-leak" not in path for _, path, _, _ in github.calls)

    # A second publish updates the branch and finds the open pull request: no second one.
    _approve(hub, kind="add", find_text=None, new_text="Refunds over 1,000 need a note.", title="Refund note")
    assert publisher.last_finished(hub)["target"] == "https://github.com/acme/hubs/pull/7"
    assert [m for m, p, _, _ in github.calls if p.endswith("/pulls")] == ["POST"]
    assert "tok-should-not-leak" not in str(publisher.attempts(hub))


def test_a_failed_pull_request_call_still_leaves_the_branch(hub, mono, github, monkeypatch):
    monkeypatch.setattr(publisher, "_github_repo", lambda url: "acme/hubs")
    github.fail = True
    _settings(hub, "learning:\n  publish: pull_request\n")
    _approve(hub)
    last = publisher.last_finished(hub)
    assert last["state"] == "pushed" and "Open it by hand" in last["problem"], last
    assert "tok-should-not-leak" not in last["problem"]
    assert "second check" in _show(mono, f"hubzoid/publish/{SUB}:{SUB}/knowledge/pricing.md")


# -- restart recovery ----------------------------------------------------------------------
def _running(hub, started):
    with ensure(hub).begin() as c:
        return c.execute(publishes.insert().values(hub_id=hub_id(hub), state="running", created_at=now(),
                                                   started_at=started)).inserted_primary_key[0]


def test_a_start_leaves_a_live_attempt_alone_and_takes_an_abandoned_one(hub, mono):
    live = _running(hub, now() - 60)                 # another copy of the hub is on it
    publisher.recover(hub)
    assert {a["id"]: a["state"] for a in publisher.attempts(hub)}[live] == "running"

    gone = _running(hub, now() - publisher.ABANDONED_AFTER - 60)
    publisher.recover(hub)
    states = {a["id"]: a["state"] for a in publisher.attempts(hub)}
    assert states[live] == "running" and states[gone] == "failed"
    assert "Interrupted" in {a["id"]: a for a in publisher.attempts(hub)}[gone]["problem"]


# -- hub changes through a pull request ----------------------------------------------------
def test_a_hub_change_is_done_once_its_pull_request_merges(hub, mono, tmp_path):
    _settings(hub, "learning:\n  publish: pull_request\n")
    ch = hc.propose(hub, title="Add a returns note", edits=[{"path": "knowledge/returns.md",
                                                             "content": "# Returns\n\nAsk for the order number.\n"}],
                    actor=OWNER, via="chat", reason="Asked in chat", present=False)
    hc.decide(hub, ch["id"], actor=OWNER, decision="approve")
    assert hc.get(hub, ch["id"])["status"] == "queued"           # waiting for the merge
    branch = f"hubzoid/publish/{SUB}"
    assert "order number" in _show(mono, f"{branch}:{SUB}/knowledge/returns.md")

    _merge(mono, branch, tmp_path)
    out = publisher.run_now(hub, actor=OWNER)
    assert out["state"] == "nothing", out
    assert hc.get(hub, ch["id"])["status"] == "applied"


# -- a scheduled task's files --------------------------------------------------------------
def _task(name="refresh", **kw):
    return sch.ScheduledTask(name=name, schedule="0 3 * * *", cron=sch.parse_cron("0 3 * * *"),
                             body="do the thing", **kw)


def _factory(worker):
    def factory(hub_dir, task, emit):
        return worker
    return factory


def _run(hub, task, write):
    class Worker:
        async def run(self, prompt):
            write()
            return "STATUS: DONE - notes refreshed"

    return asyncio.run(runner.run_task(hub, task, runtime_factory=_factory(Worker())))


def test_task_files_reach_the_repository_with_no_checkout(hub, mono):
    t = _task(commit=["knowledge", ".knowledge-sync/findings.md"])

    def write():
        p = hub / "knowledge" / "pricing.md"
        p.write_text(p.read_text() + "\nRefreshed on Monday.\n")
        (hub / ".knowledge-sync").mkdir(exist_ok=True)
        (hub / ".knowledge-sync" / "findings.md").write_text("Nothing to recheck.\n")
        (hub / "AGENTS.md").write_text((hub / "AGENTS.md").read_text() + "\nstray edit\n")   # not under commit:

    res = _run(hub, t, write)
    assert res.ok, res.error
    assert "Refreshed on Monday." in _show(mono, f"main:{SUB}/knowledge/pricing.md")
    assert _show(mono, f"main:{SUB}/.knowledge-sync/findings.md") == "Nothing to recheck.\n"
    assert "stray edit" not in _show(mono, f"main:{SUB}/AGENTS.md")
    log = _git(mono, "log", "-1", "--format=%an|%s", "main").strip()
    assert log == "Hubzoid|Hubzoid: publish 1 approved hub change"
    [ch] = hc.list_(hub)
    assert ch["status"] == "applied" and ch["proposed_by"] == "schedule:refresh" and ch["proposed_via"] == "schedule"
    assert sorted(ch["paths"]) == [".knowledge-sync/findings.md", "knowledge/pricing.md"]


def test_the_before_record_does_not_depend_on_who_the_run_acts_as(hub, mono):
    """The workflow engine records "before" inside the run, which has its own
    scratch folder per person, and hands over in a later step from a fresh task."""
    during = _task(commit=["knowledge"])
    during.state_rel = ".hubzoid/schedule/refresh@ana-example-org"
    schedule_publish.remember(hub, during)
    (hub / "knowledge" / "pricing.md").write_text("Rewritten in the run.\n")
    ch = schedule_publish.hand_over(hub, _task(commit=["knowledge"]), "schedule(refresh): notes refreshed")
    assert ch["paths"] == ["knowledge/pricing.md"]
    assert _show(mono, f"main:{SUB}/knowledge/pricing.md") == "Rewritten in the run.\n"


def test_task_with_no_changes_hands_nothing_over(hub, mono):
    res = _run(hub, _task(commit=["knowledge"]), lambda: None)
    assert res.ok and hc.list_(hub) == [] and publisher.attempts(hub) == []


def test_task_never_overwrites_a_change_made_in_the_repository(hub, mono, tmp_path):
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(mono), str(other)], check=True, capture_output=True)
    edited = other / SUB / "knowledge" / "pricing.md"
    edited.write_text(edited.read_text() + "\nA person added this in Git.\n")
    _git(other, "-c", "user.name=o", "-c", "user.email=o@o", "commit", "-qam", "edit")
    _git(other, "push", "-q", "origin", "HEAD:main")

    def write():
        (hub / "knowledge" / "pricing.md").write_text("The task rewrote the whole note.\n")
        (hub / "knowledge" / "new.md").write_text("A new note.\n")

    res = _run(hub, _task(commit=["knowledge"]), write)
    assert res.ok, res.error
    last = publisher.last_finished(hub)
    assert "the file changed since it was approved" in (last["problem"] or ""), last
    assert "A person added this in Git." in _show(mono, f"main:{SUB}/knowledge/pricing.md")
    assert _show(mono, f"main:{SUB}/knowledge/new.md") is None           # one change: all of it or none
    assert hc.list_(hub)[0]["status"] == "queued"


def test_a_second_run_before_the_merge_goes_on_top_of_the_first(hub, mono, tmp_path):
    _settings(hub, "learning:\n  publish: pull_request\n")
    t = _task(commit=["knowledge"])
    note = hub / "knowledge" / "pricing.md"
    assert _run(hub, t, lambda: note.write_text("First run.\n")).ok
    assert _run(hub, t, lambda: note.write_text("Second run.\n")).ok
    branch = f"hubzoid/publish/{SUB}"
    assert _show(mono, f"{branch}:{SUB}/knowledge/pricing.md") == "Second run.\n"
    assert not (publisher.last_finished(hub)["problem"] or "")
    _merge(mono, branch, tmp_path)
    publisher.run_now(hub, actor=OWNER)
    assert {c["status"] for c in hc.list_(hub)} == {"applied"}


def test_a_learning_and_a_task_file_go_in_one_publish(hub, mono, tmp_path):
    """The task wrote the file on disk, which does not hold an approved learning
    yet. One publish carries the task's text with the learning on top, and the
    merge is seen as both being in."""
    _settings(hub, "learning:\n  publish: pull_request\n")
    _approve(hub)
    note = hub / "knowledge" / "pricing.md"
    assert _run(hub, _task(commit=["knowledge"]), lambda: note.write_text(note.read_text() + "\nRefreshed.\n")).ok
    branch = f"hubzoid/publish/{SUB}"
    on_branch = _show(mono, f"{branch}:{SUB}/knowledge/pricing.md")
    assert "Refreshed." in on_branch and "need a second check." in on_branch and PRICE not in on_branch
    assert hc.list_(hub)[0]["status"] == "queued"                        # not in main yet

    _merge(mono, branch, tmp_path)
    tip = _show(mono, f"{branch}:{SUB}/knowledge/pricing.md")
    out = publisher.run_now(hub, actor=OWNER)
    assert out["state"] == "nothing", out                                # nothing more to send
    assert _show(mono, f"main:{SUB}/knowledge/pricing.md") == tip
    assert hc.list_(hub)[0]["status"] == "applied"
    assert publisher.status(hub)["waiting_for_merge"] is None
    assert [a["state"] for a in publisher.attempts(hub)].count("failed") == 0


def test_a_learning_approved_after_the_merge_does_not_hold_the_task_file_back(hub, mono, tmp_path):
    """Main holds the task's text with the first learning on top. A second
    learning for the same file is approved before the hub has seen the merge:
    the task's change is still seen as in, and only the new learning is sent."""
    _settings(hub, "learning:\n  publish: pull_request\n")
    _approve(hub)
    note = hub / "knowledge" / "pricing.md"
    assert _run(hub, _task(commit=["knowledge"]), lambda: note.write_text(note.read_text() + "\nRefreshed.\n")).ok
    branch = f"hubzoid/publish/{SUB}"
    _merge(mono, branch, tmp_path)
    _approve(hub, kind="add", title="Late note", find_text=None, new_text="Ask twice for late orders.")
    publisher.run_now(hub, actor=OWNER)
    assert hc.list_(hub)[0]["status"] == "applied"
    on_branch = _show(mono, f"{branch}:{SUB}/knowledge/pricing.md")
    assert "Refreshed." in on_branch and "need a second check." in on_branch and "late orders" in on_branch
    assert not [a for a in publisher.attempts(hub) if a["state"] in ("failed", "blocked")]


def test_a_task_file_made_on_the_old_image_goes_on_main_that_has_a_merged_learning(hub, mono, tmp_path):
    """The learning's pull request has merged but the hub still runs the old
    files. A task then changes that file. Main differs from what the task
    started from only by the learning, so the task's text is still written."""
    _settings(hub, "learning:\n  publish: pull_request\n")
    _approve(hub)
    branch = f"hubzoid/publish/{SUB}"
    assert publisher.run_now(hub, actor=OWNER)["state"] == "pushed"
    _merge(mono, branch, tmp_path)
    note = hub / "knowledge" / "pricing.md"
    assert PRICE in note.read_text()                                     # the hub's own file is the old one
    assert _run(hub, _task(commit=["knowledge"]), lambda: note.write_text(note.read_text() + "\nRefreshed.\n")).ok
    on_branch = _show(mono, f"{branch}:{SUB}/knowledge/pricing.md")
    assert "Refreshed." in on_branch and "need a second check." in on_branch and PRICE not in on_branch
    assert not [a for a in publisher.attempts(hub) if a["state"] in ("failed", "blocked")]


def test_a_run_that_did_not_finish_is_included_by_the_one_that_does(hub, mono):
    t = _task(commit=["knowledge"], max_rounds=1)

    class Half:
        async def run(self, prompt):
            (hub / "knowledge" / "half.md").write_text("First half.\n")
            return "STATUS: CONTINUE - more to do"

    first = asyncio.run(runner.run_task(hub, t, runtime_factory=_factory(Half())))
    assert first.result == "incomplete" and hc.list_(hub) == []
    assert _run(hub, t, lambda: (hub / "knowledge" / "rest.md").write_text("The rest.\n")).ok
    assert sorted(hc.list_(hub)[0]["paths"]) == ["knowledge/half.md", "knowledge/rest.md"]
    assert _show(mono, f"main:{SUB}/knowledge/half.md") == "First half.\n"


def test_a_file_a_deploy_replaced_between_runs_starts_from_what_it_is_now(hub, mono):
    t = _task(commit=["knowledge"])
    schedule_publish.remember(hub, t)
    schedule_publish.run_ended(hub, t)                                   # a run that did not finish
    (hub / "knowledge" / "pricing.md").write_text("A deploy put a newer note here.\n")
    assert _run(hub, t, lambda: (hub / "knowledge" / "extra.md").write_text("Extra.\n")).ok
    assert hc.list_(hub)[0]["paths"] == ["knowledge/extra.md"]


@pytest.mark.parametrize("name,data,needle", [
    ("knowledge/logo.png", b"\x89PNG\r\n\x1a\n\xff\xfe", "not a text file"),
    ("knowledge/keys.md", b"token: ghp_" + b"a" * 36 + b"\n", "password or key"),
    ("knowledge/big.md", b"x" * 1_000_001, "too large"),
])
def test_task_files_that_cannot_be_published_fail_the_run_and_queue_nothing(hub, mono, name, data, needle):
    res = _run(hub, _task(commit=["knowledge"]), lambda: (hub / name).write_bytes(data))
    assert res.result == "error" and needle in res.error, res.error
    assert hc.list_(hub) == [] and _branches(mono) == {"main"}


def test_task_may_not_publish_settings(hub, mono):
    res = _run(hub, _task(commit=["access.yaml"]), lambda: (hub / "access.yaml").write_text("everyone: admin\n"))
    assert res.result == "error" and "can't be published by a task" in res.error


def test_without_a_repository_setting_the_old_error_names_the_fix(hub):
    res = _run(hub, _task(commit=["knowledge"]), lambda: (hub / "knowledge" / "x.md").write_text("x\n"))
    assert res.result == "error" and "HUBZOID_LEARNINGS_REPO" in res.error


# -- a hub's own tools ---------------------------------------------------------------------
def test_read_text_gives_a_tool_what_the_agent_reads(hub, monkeypatch):
    monkeypatch.setattr(publisher, "queue", lambda *a, **k: None)        # approved, not yet in the files
    assert learnings.read_text(hub, "knowledge/pricing.md") == (hub / "knowledge" / "pricing.md").read_text()
    _approve(hub)
    text = learnings.read_text(hub, hub / "knowledge" / "pricing.md")
    assert "need a second check." in text and PRICE not in text and text.startswith("---\nname: pricing")
    assert PRICE in (hub / "knowledge" / "pricing.md").read_text()
    assert learnings.read_text(hub, "knowledge/missing.md") is None
    assert learnings.read_text(hub, "../outside.md") is None


# -- found by review -----------------------------------------------------------------------
def _change(cid, *files):
    return {"id": cid, "files": [{"path": p, "base_sha": hc._sha(None if b is None else b.encode()), "base_text": b,
                                  "text": t} for p, b, t in files]}


def test_a_change_a_later_one_puts_back_is_still_published(tmp_path):
    """The file is A. One change makes it B, a later one makes it A again and
    also touches a file that has moved on. The later one is left out, so the
    first must be written, not counted as already there."""
    (tmp_path / "f.md").write_text("A\n")
    (tmp_path / "g.md").write_text("changed by someone\n")
    snap = {"learnings": {}, "changes": [_change(1, ("f.md", "A\n", "B\n")),
                                         _change(2, ("f.md", "B\n", "A\n"), ("g.md", "old\n", "new\n"))]}
    files, left_out, written = publisher.compose(tmp_path, snap)
    assert files == {"f.md": "B\n"}
    assert written == [{"hub_change": 1, "paths": ["f.md"], "landed": False}]
    assert [x["hub_change"] for x in left_out] == [2]


def test_a_change_that_repeats_a_waiting_one_is_not_counted_as_merged(tmp_path):
    (tmp_path / "f.md").write_text("A\n")
    snap = {"learnings": {}, "changes": [_change(1, ("f.md", "A\n", "B\n")), _change(2, ("f.md", "A\n", "B\n"))]}
    files, _left, written = publisher.compose(tmp_path, snap)
    assert files == {"f.md": "B\n"} and [w["landed"] for w in written] == [False, False]
    (tmp_path / "f.md").write_text("B\n")                                 # merged
    files, _left, written = publisher.compose(tmp_path, snap)
    assert files == {} and [w["landed"] for w in written] == [True, True]


def test_two_folder_names_never_share_a_publish_branch():
    a = publisher.publish_branch({"subdir": "Sales/price.agent", "publish_branch": None})
    b = publisher.publish_branch({"subdir": "Sales/price-agent", "publish_branch": None})
    assert b == "hubzoid/publish/Sales/price-agent" and a != b and a.startswith("hubzoid/publish/Sales/price-agent-")
    subprocess.run(["git", "check-ref-format", "--branch", a], check=True, capture_output=True)


def test_every_waiting_change_is_in_the_snapshot(hub, mono, monkeypatch):
    monkeypatch.setattr(publisher, "queue", lambda *a, **k: None)
    for n in range(101):
        hc.record_written(hub, title=f"run {n}", actor="schedule:refresh", note="t",
                          files=[{"path": "knowledge/n.md", "base_sha": None, "base_text": None, "text": f"{n}\n"}])
    assert len(publisher.snapshot(hub)["changes"]) == 101


def test_a_branch_name_in_the_way_is_blocked_with_what_to_do(hub, mono):
    _git(mono, "branch", "learnings", "main")
    _settings(hub, "learning:\n  publish_branch: learnings\n")
    _approve(hub)
    last = publisher.last_finished(hub)
    assert last["state"] == "blocked" and "in the way" in last["problem"] and "publish_branch" in last["problem"], last


def test_an_attempt_closed_as_abandoned_stops_before_it_pushes(hub, mono, monkeypatch):
    _settings(hub, "learning:\n  publish: pull_request\n")
    monkeypatch.setattr(publisher, "queue", lambda *a, **k: None)
    _approve(hub)
    real = publisher.compose

    def slow(root, snap):                       # while this worker composes, another copy closes the attempt
        with ensure(hub).begin() as c:
            c.execute(publishes.update().where(publishes.c.state == "running").values(state="failed"))
        return real(root, snap)

    monkeypatch.setattr(publisher, "compose", slow)
    out = publisher.run_now(hub, actor=OWNER)
    assert out["state"] == "failed" and _branches(mono) == {"main"}, out


def test_a_new_key_is_refused_even_next_to_an_example_key(hub, mono):
    note = hub / "knowledge" / "pricing.md"
    example = "ghp_" + "e" * 36
    note.write_text(note.read_text() + f"\nExample only: {example}\n")
    t = _task(commit=["knowledge"])
    assert _run(hub, t, lambda: note.write_text(note.read_text() + "\nA plain line.\n")).ok   # the example stays
    res = _run(hub, t, lambda: note.write_text(note.read_text() + "\nreal: ghp_" + "r" * 36 + "\n"))
    assert res.result == "error" and "password or key" in res.error
    assert len(hc.list_(hub)) == 1


def test_a_linked_folder_is_never_read_or_published(hub, mono, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.md").write_text("Not the hub's.\n")
    (hub / "notes").symlink_to(outside)
    (hub / "knowledge" / "inner").symlink_to(outside)
    t = _task(commit=["notes", "knowledge"])
    seen = schedule_publish._scan(hub, t.commit)
    assert "knowledge/pricing.md" in seen and not [k for k in seen if "private" in k or k.startswith("notes")]
    res = _run(hub, t, lambda: (outside / "private.md").write_text("Changed.\n"))
    assert res.ok and hc.list_(hub) == []


@pytest.mark.parametrize("path", ["hubzoid.yaml", "work-items.yaml", "schedule/refresh.md", "connectors/notes.md"])
def test_task_may_not_publish_run_settings_or_the_schedule(hub, mono, path):
    def write():
        (hub / path).parent.mkdir(parents=True, exist_ok=True)
        (hub / path).write_text("changed: true\n")

    res = _run(hub, _task(commit=[path]), write)
    assert res.result == "error" and "can't be published by a task" in res.error, res.error
    assert hc.list_(hub) == []


def test_a_run_cut_off_by_a_crash_is_handed_over_by_the_next_one(hub, mono):
    t = _task(commit=["knowledge"])
    schedule_publish.remember(hub, t)                                     # the run starts ...
    (hub / "knowledge" / "half.md").write_text("Written before the crash.\n")   # ... and the process dies
    assert _run(hub, t, lambda: None).ok
    assert hc.list_(hub)[0]["paths"] == ["knowledge/half.md"]
    assert _show(mono, f"main:{SUB}/knowledge/half.md") == "Written before the crash.\n"


def test_handing_over_twice_makes_one_change(hub, mono, monkeypatch):
    monkeypatch.setattr(publisher, "queue", lambda *a, **k: None)
    t = _task(commit=["knowledge"])
    schedule_publish.remember(hub, t)
    (hub / "knowledge" / "x.md").write_text("x\n")
    first = schedule_publish.hand_over(hub, t, "run")
    assert schedule_publish.hand_over(hub, t, "run") is None             # replayed after it finished
    assert [c["id"] for c in hc.list_(hub)] == [first["id"]]
    again = hc.record_written(hub, title="run", actor="schedule:refresh", note="t",   # replayed half way
                              files=[{"path": f["path"], "base_sha": f["base_sha"], "base_text": f["base_text"],
                                      "text": f["text"]} for f in first["files"]])
    assert again["id"] == first["id"] and len(hc.list_(hub)) == 1


def test_a_large_file_under_commit_is_never_read_and_never_published(hub, mono, monkeypatch):
    big = hub / "knowledge" / "dump.md"
    big.write_bytes(b"x" * (schedule_publish.MAX_FILE_BYTES + 1))
    assert schedule_publish._sig(big).startswith("big:")
    t = _task(commit=["knowledge"])
    assert _run(hub, t, lambda: (hub / "knowledge" / "x.md").write_text("x\n")).ok    # untouched: no problem
    assert hc.list_(hub)[0]["paths"] == ["knowledge/x.md"]
    res = _run(hub, t, lambda: big.write_bytes(b"y" * (schedule_publish.MAX_FILE_BYTES + 2)))
    assert res.result == "error" and "too large" in res.error


def test_a_very_large_tree_publishes_without_keeping_the_text_before(hub, mono, monkeypatch):
    monkeypatch.setattr(schedule_publish, "KEEP_FILES", 0)
    t = _task(commit=["knowledge"])
    note = hub / "knowledge" / "pricing.md"
    assert _run(hub, t, lambda: note.write_text(note.read_text() + "\nMore.\n")).ok
    ch = hc.list_(hub)[0]
    assert ch["files"][0]["base_text"] is None and ch["files"][0]["base_sha"]
    assert "More." in _show(mono, f"main:{SUB}/knowledge/pricing.md")
    assert not (schedule_publish._base_dir(hub, t) / "files").exists()


def test_a_hosted_task_writes_its_commit_paths_with_the_task_tool(hub, mono, tmp_path, monkeypatch):
    """With a separate data folder the hub's own files come from the image. The
    task's write tool still takes its `commit:` paths, because Hubzoid publishes
    them. Anything else of the hub's stays refused."""
    from agents.tool_context import ToolContext

    from hubzoid.tools import schedule_tools

    monkeypatch.setattr(datadir_mod(), "hub_read_only", lambda hub_dir, env=None: True)
    monkeypatch.setattr(datadir_mod(), "root", lambda hub_dir, env=None: tmp_path / "data")
    t = _task(commit=["knowledge"], write=["notes"])
    tools = schedule_tools.make(hub, t, lambda **kw: None)
    write = next(x for x in tools if x.name == "write_hub_file")

    def call(**kw):
        args = json.dumps(kw)
        ctx = ToolContext(context=None, tool_name=write.name, tool_call_id="t", tool_arguments=args)
        return asyncio.run(write.on_invoke_tool(ctx, args))

    assert "wrote" in call(path="knowledge/new.md", content="New.\n")
    assert "refused" in call(path="notes/n.md", content="x")            # not published: would be lost
    monkeypatch.delenv("HUBZOID_LEARNINGS_REPO")                          # nowhere to publish: refused as before
    assert "refused" in call(path="knowledge/other.md", content="x")


def datadir_mod():
    from hubzoid import datadir

    return datadir


# -- what a person is told -----------------------------------------------------------------
def test_status_says_what_a_publish_is_waiting_on(hub, mono, github, monkeypatch):
    monkeypatch.setattr(publisher, "_github_repo", lambda url: "acme/hubs")
    _settings(hub, "learning:\n  publish: pull_request\n")
    assert publisher.status(hub)["waiting_for_merge"] is None
    _approve(hub)
    st = publisher.status(hub)
    assert st["waiting_for_merge"] == {"branch": f"hubzoid/publish/{SUB}", "into": "main",
                                       "pull_request": "https://github.com/acme/hubs/pull/7"}
    line = publisher.outcome_line(publisher.last_finished(hub))
    assert "pull request is merged: https://github.com/acme/hubs/pull/7" in line and "tok-should-not-leak" not in line

    from hubzoid import doctor

    check = doctor._learning_store(hub)
    assert check.status == "info" and "Waiting for branch" in check.summary and "/pull/7" in check.summary


def test_a_blocked_attempt_is_said_in_plain_words(hub, mono, monkeypatch):
    monkeypatch.setenv("HUBZOID_LEARNINGS_SUBDIR", "Sales")
    _approve(hub)
    line = publisher.outcome_line(publisher.last_finished(hub))
    assert line.startswith("Blocked: ") and "HUBZOID_LEARNINGS_SUBDIR" in line
    from hubzoid import doctor

    check = doctor._learning_store(hub)
    assert check.status == "warn" and "did not go through" in check.summary
    assert publisher.outcome_line({"state": "nothing"}) == "Nothing new to write."


def test_a_task_run_says_its_files_were_sent_for_publishing(hub, mono):
    res = _run(hub, _task(commit=["knowledge"]), lambda: (hub / "knowledge" / "x.md").write_text("x\n"))
    assert res.ok and res.publish_change == hc.list_(hub)[0]["id"] and res.commit_sha is None


def test_a_start_checks_changes_that_were_waiting_for_a_merge(hub, mono, tmp_path):
    _settings(hub, "learning:\n  publish: pull_request\n")
    assert _run(hub, _task(commit=["knowledge"]), lambda: (hub / "knowledge" / "x.md").write_text("x\n")).ok
    assert publisher.retry_waiting(hub) is None                           # just ran: nothing to do for hours
    _merge(mono, f"hubzoid/publish/{SUB}", tmp_path)
    assert publisher.retry_waiting(hub, every=0) is not None              # what a start does
    assert hc.list_(hub)[0]["status"] == "applied"


# -- saved state for a hub built into an image (2.2.1) -------------------------------------
SECOND = "Orders over 5,000 need a second check."


def _copy_here(hub):
    """What the agent reads from this copy of the hub: the file plus approved learnings."""
    raw = (hub / "knowledge" / "pricing.md").read_text()
    return view.apply(raw, view.approved_for(hub, "knowledge/pricing.md"))[0]


def test_a_save_that_reached_the_repository_reads_as_saved_before_the_deploy(hub, mono):
    ch = _approve(hub)
    assert publisher.last_finished(hub)["state"] == "pushed"
    assert PRICE in (hub / "knowledge" / "pricing.md").read_text()      # this copy is a deploy behind
    assert ls.status_line(hub, ls.get(hub, ch["id"]))["files"] == "in_files"
    assert publisher.status(hub)["waiting"] == 0


def test_a_newer_attempt_that_left_it_out_overrides_an_older_save(hub, mono, tmp_path):
    ch = _approve(hub)
    work = tmp_path / "someone"
    subprocess.run(["git", "clone", "-q", str(mono), str(work)], check=True, capture_output=True)
    f = work / SUB / "knowledge" / "pricing.md"
    f.write_text(f.read_text().replace(SECOND, "Orders over 9,000 need a manager."))
    _git(work, "-c", "user.name=p", "-c", "user.email=p@p", "commit", "-qam", "a person changed it")
    _git(work, "push", "-q", "origin", "HEAD:main")
    publisher.run_now(hub, actor=OWNER)
    assert ls.status_line(hub, ls.get(hub, ch["id"]))["files"] != "in_files"


def test_an_edit_of_a_saved_learning_works_here_and_reaches_the_repository(hub, mono):
    ch = _approve(hub)
    assert SECOND in _copy_here(hub)
    ed = ls.change(hub, ch["id"], actor=REV, action="edit", new_text="Orders over 5,000 need a third check.")
    ls.decide(hub, ed["id"], actor=REV, decision="approve")
    here = _copy_here(hub)
    assert "a third check" in here and PRICE not in here, here          # not back to the old text
    assert "a third check" in _show(mono, f"main:{SUB}/knowledge/pricing.md")
    assert ls.status_line(hub, ls.get(hub, ch["id"]))["files"] == "in_files"


def test_stop_using_a_saved_learning_takes_it_out_of_the_repository(hub, mono):
    ch = _approve(hub)
    stop = ls.change(hub, ch["id"], actor=REV, action="retire")
    ls.decide(hub, stop["id"], actor=REV, decision="approve")
    assert PRICE in _copy_here(hub) and SECOND not in _copy_here(hub)
    remote = _show(mono, f"main:{SUB}/knowledge/pricing.md")
    assert PRICE in remote and SECOND not in remote


def test_learnings_saved_before_2_2_1_are_checked_again(hub, mono):
    """2.2.0 recorded no saved mark: the learning reads as waiting, and a start
    queues an attempt that confirms it (or writes it)."""
    ch = _approve(hub)
    with ensure(hub).begin() as c:
        for r in c.execute(publishes.select()).all():
            items = [{k: v for k, v in m.items() if k not in ("saved", "dest")} for m in json.loads(r.items_json or "[]")]
            c.execute(publishes.update().where(publishes.c.id == r.id).values(items_json=json.dumps(items),
                                                                              finished_at=1.0))
    publisher.saved_keys(hub, fresh=True)
    assert publisher.status(hub)["waiting_learnings"] == 1
    assert publisher.retry_waiting(hub, every=0) is not None
    assert ls.status_line(hub, ls.get(hub, ch["id"]))["files"] == "in_files"


def test_a_check_while_the_pull_request_waits_tells_history_once(hub, mono):
    from hubzoid.learnings import log as activity

    _protect_main(mono)
    _approve(hub)
    publisher.run_now(hub, actor=OWNER)
    rows = [r for r in activity.history(hub, limit=50) if r["action"] == "publish_branch"]
    assert len(rows) == 1, rows
