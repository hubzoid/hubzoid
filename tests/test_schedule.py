"""Tests for hub-owned scheduled tasks (<hub>/schedule/*.md).

Covers the three layers separately and end-to-end with a stubbed Runtime:

  * scheduling.py  — cron parsing/next-fire, the task loader + validation,
                     fire-state anchors (incl. missed-run catch-up), run lock
  * schedule_runner.py — the round harness (DONE / CONTINUE / no-STATUS /
                     timeout / backend-error paths), JSONL logging, and the
                     scoped commit+push capture against real git repos
  * tools/schedule_tools.py — run_git whitelist + write_hub_file path guard
  * scheduler.py   — due computation, idle gate, lock skip, disable switch
  * cli.py         — schedule list / run / status

A real LLM end-to-end lives in tests/e2e/test_schedule_e2e.py (marked e2e).
"""
from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from agents.tool_context import ToolContext
from typer.testing import CliRunner

from hubzoid import cli
from hubzoid import schedule_runner as runner
from hubzoid import scheduler as scheduler_lib
from hubzoid import scheduling as sch
from hubzoid.tools import schedule_tools


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _run(args, cwd):
    subprocess.run(args, cwd=str(cwd), check=True, capture_output=True, text=True)


def _git_repo(path: Path, subjects: list[str]) -> list[str]:
    path.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-q"], path)
    _run(["git", "config", "user.email", "t@t.dev"], path)
    _run(["git", "config", "user.name", "tester"], path)
    shas = []
    for i, subj in enumerate(subjects):
        (path / f"f{i}.txt").write_text(str(i))
        _run(["git", "add", "-A"], path)
        _run(["git", "commit", "-q", "-m", subj], path)
        shas.append(
            subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                           capture_output=True, text=True, check=True).stdout.strip()
        )
    return shas


def _task(name="t", cron="0 3 * * *", body="do the thing", **kw) -> sch.ScheduledTask:
    return sch.ScheduledTask(
        name=name, schedule=cron, cron=sch.parse_cron(cron), body=body, **kw,
    )


def _invoke(tool, **kwargs) -> str:
    """Call a FunctionTool through the SDK's invocation path."""
    args = json.dumps(kwargs)
    ctx = ToolContext(
        context=None, tool_name=tool.name,
        tool_call_id="test", tool_arguments=args,
    )
    return asyncio.run(tool.on_invoke_tool(ctx, args))


class StubRuntime:
    """Scripted Runtime: returns canned replies, records every prompt."""

    name = "stub"

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts: list[str] = []

    async def run(self, prompt: str) -> str:
        self.prompts.append(prompt)
        return self.replies.pop(0) if self.replies else "STATUS: CONTINUE — out of script"


def _factory_for(rt):
    def factory(hub_dir, task, emit):
        return rt
    return factory


# ===========================================================================
# cron
# ===========================================================================
def test_cron_parse_basics():
    c = sch.parse_cron("7 3 * * 1")
    assert c.minutes == {7} and c.hours == {3}
    assert c.dom_star and not c.dow_star and c.dows == {1}
    c2 = sch.parse_cron("*/15 0,12 1-3 * *")
    assert c2.minutes == {0, 15, 30, 45} and c2.hours == {0, 12} and c2.doms == {1, 2, 3}


def test_cron_dow_seven_is_sunday():
    assert sch.parse_cron("0 0 * * 7").dows == {0}


@pytest.mark.parametrize("bad", [
    "* * * *",            # 4 fields
    "60 * * * *",         # minute out of range
    "* 24 * * *",         # hour out of range
    "* * 0 * *",          # dom out of range
    "* * * 13 *",         # month out of range
    "* * * * 8",          # dow out of range
    "*/0 * * * *",        # zero step
    "a * * * *",          # junk
    "5-1 * * * *",        # inverted range
])
def test_cron_rejects_garbage(bad):
    with pytest.raises(ValueError):
        sch.parse_cron(bad)


def test_next_fire_every_five_minutes():
    c = sch.parse_cron("*/5 * * * *")
    nxt = sch.next_fire(c, datetime(2026, 6, 8, 10, 2))
    assert nxt == datetime(2026, 6, 8, 10, 5)


def test_next_fire_weekly_monday():
    c = sch.parse_cron("7 3 * * 1")
    # 2026-06-08 is a Monday. Before 03:07 -> same day; at 03:07 -> next week.
    assert sch.next_fire(c, datetime(2026, 6, 8, 3, 0)) == datetime(2026, 6, 8, 3, 7)
    assert sch.next_fire(c, datetime(2026, 6, 8, 3, 7)) == datetime(2026, 6, 15, 3, 7)


def test_next_fire_dom_dow_or_rule():
    # Standard cron quirk: both restricted => EITHER matches.
    c = sch.parse_cron("0 0 13 * 5")
    # From Tue 2026-06-09: Friday the 12th comes before the 13th.
    assert sch.next_fire(c, datetime(2026, 6, 9)) == datetime(2026, 6, 12, 0, 0)
    assert sch.next_fire(c, datetime(2026, 6, 12, 0, 0)) == datetime(2026, 6, 13, 0, 0)


def test_next_fire_unsatisfiable_returns_none():
    assert sch.next_fire(sch.parse_cron("0 0 30 2 *"), datetime(2026, 1, 1)) is None


# ===========================================================================
# loader
# ===========================================================================
def _write_task(hub: Path, name: str, fm: str, body: str = "Do the work.") -> Path:
    sdir = hub / "schedule"
    sdir.mkdir(parents=True, exist_ok=True)
    p = sdir / f"{name}.md"
    p.write_text(f"---\n{fm}\n---\n\n{body}\n")
    return p


def test_loader_discovers_and_defaults(tmp_path):
    _write_task(tmp_path, "refresh", 'schedule: "7 3 * * 1"')
    tasks, problems = sch.load_tasks(tmp_path)
    assert problems == []
    [t] = tasks
    assert t.name == "refresh"
    assert t.timeout == sch.DEFAULT_TIMEOUT
    assert t.max_rounds == sch.DEFAULT_MAX_ROUNDS
    assert t.max_turns == sch.DEFAULT_MAX_TURNS
    assert t.commit == [] and t.push is False and t.enabled
    assert "Do the work." in t.body
    assert t.scratch_rel == ".hubzoid/schedule/refresh"


def test_loader_full_frontmatter_and_disabled(tmp_path):
    _write_task(tmp_path, "full",
                'schedule: "0 4 * * *"\ntimeout: 600\nmax_rounds: 3\n'
                'max_turns: 25\ncommit: ["knowledge/"]\npush: true\nenabled: false')
    [t], problems = sch.load_tasks(tmp_path)
    assert problems == []
    assert (t.timeout, t.max_rounds, t.max_turns) == (600, 3, 25)
    assert t.commit == ["knowledge/".rstrip("/")] or t.commit == ["knowledge"]
    assert t.push is True and t.enabled is False
    assert t.writable_paths() == ["knowledge", ".hubzoid/schedule/full"]


def test_loader_commit_accepts_single_string(tmp_path):
    _write_task(tmp_path, "one", 'schedule: "0 4 * * *"\ncommit: knowledge/')
    [t], _ = sch.load_tasks(tmp_path)
    assert t.commit == ["knowledge"]


def test_loader_write_grants_writable_without_commit(tmp_path):
    """`write:` = writable but NOT auto-committed (review-by-hand mode).
    Overlap with commit: is deduped in writable_paths()."""
    _write_task(tmp_path, "rw", 'schedule: "0 4 * * *"\nwrite: ["knowledge/"]')
    [t], problems = sch.load_tasks(tmp_path)
    assert problems == []
    assert t.write == ["knowledge"] and t.commit == []
    assert t.writable_paths() == ["knowledge", ".hubzoid/schedule/rw"]
    _write_task(tmp_path, "both",
                'schedule: "0 4 * * *"\nwrite: ["knowledge/"]\ncommit: ["knowledge/"]')
    tasks, _ = sch.load_tasks(tmp_path)
    t2 = next(t for t in tasks if t.name == "both")
    assert t2.writable_paths() == ["knowledge", ".hubzoid/schedule/both"]


@pytest.mark.parametrize("fm,needle", [
    ("timeout: 600", "schedule"),                                  # missing schedule
    ('schedule: "61 * * * *"', "range"),                           # bad cron
    ('schedule: "0 0 30 2 *"', "never matches"),                   # Feb 30
    ('schedule: "0 4 * * *"\ncommit: ["../escape"]', ".."),        # path escape
    ('schedule: "0 4 * * *"\npush: true', "push"),                 # push w/o commit
    ('schedule: "0 4 * * *"\ntimeout: 0', "timeout"),              # bad int
])
def test_loader_rejects_bad_tasks_as_problems(tmp_path, fm, needle):
    _write_task(tmp_path, "bad", fm)
    tasks, problems = sch.load_tasks(tmp_path)
    assert tasks == []
    assert len(problems) == 1 and needle in problems[0]


def test_loader_empty_body_rejected(tmp_path):
    _write_task(tmp_path, "empty", 'schedule: "0 4 * * *"', body="")
    tasks, problems = sch.load_tasks(tmp_path)
    assert tasks == [] and "empty" in problems[0]


def test_loader_one_bad_task_does_not_hide_good_one(tmp_path):
    _write_task(tmp_path, "good", 'schedule: "0 4 * * *"')
    _write_task(tmp_path, "bad", "timeout: 5")
    tasks, problems = sch.load_tasks(tmp_path)
    assert [t.name for t in tasks] == ["good"] and len(problems) == 1


def test_loader_skips_readme_and_accepts_alias_dir(tmp_path):
    sdir = tmp_path / "Schedules"          # case+plural alias
    sdir.mkdir()
    (sdir / "README.md").write_text("docs, not a task")
    (sdir / "job.md").write_text('---\nschedule: "0 4 * * *"\n---\n\nwork\n')
    tasks, problems = sch.load_tasks(tmp_path)
    assert [t.name for t in tasks] == ["job"] and problems == []


# ===========================================================================
# fire-state: anchors, catch-up
# ===========================================================================
def test_new_task_anchors_now_not_retroactively(tmp_path):
    t = _task(cron="0 3 * * *")
    state = sch.ScheduleState(tmp_path)
    now = datetime(2026, 6, 9, 12, 0)
    assert not sch.is_due(t, state, now)                      # first sight: not due
    nxt = sch.next_fire_for(t, state, now)
    assert nxt == datetime(2026, 6, 10, 3, 0)                  # next future match
    assert state.get(t.name).get("first_seen_at")              # anchor persisted


def test_due_after_cron_match_passes_and_clears_on_fire(tmp_path):
    t = _task(cron="0 3 * * *")
    state = sch.ScheduleState(tmp_path)
    state.record_seen(t.name, datetime(2026, 6, 9, 12, 0))
    assert sch.is_due(t, state, datetime(2026, 6, 10, 3, 1))   # match passed -> due
    state.record_fired(t.name, datetime(2026, 6, 10, 3, 1), result="done")
    assert not sch.is_due(t, state, datetime(2026, 6, 10, 3, 5))  # fired -> not due
    assert sch.is_due(t, state, datetime(2026, 6, 11, 3, 1))      # due again next day


def test_missed_runs_collapse_to_one_catch_up_fire(tmp_path):
    """Down for 3 weeks across a weekly cron => due once, not three times."""
    t = _task(cron="7 3 * * 1")
    state = sch.ScheduleState(tmp_path)
    state.record_fired(t.name, datetime(2026, 5, 18, 3, 7), result="done")
    now = datetime(2026, 6, 9, 9, 0)                           # 3 Mondays missed
    assert sch.is_due(t, state, now)
    state.record_fired(t.name, now, result="done")             # one catch-up fire
    assert not sch.is_due(t, state, datetime(2026, 6, 9, 9, 5))


def test_state_survives_corrupt_file(tmp_path):
    state = sch.ScheduleState(tmp_path)
    state.path.parent.mkdir(parents=True, exist_ok=True)
    state.path.write_text("{not json")
    assert state.get("x") == {}                                # no crash
    state.record_seen("x", datetime.now())                     # rewrites cleanly
    assert state.get("x").get("first_seen_at")


def test_a_listing_reads_each_task_and_the_state_once(tmp_path, monkeypatch):
    """#207: a page listing many tasks parsed every task file, and read the
    state file once per task. A task file is parsed again only when it
    changes; the state once per request, again after a write."""
    from hubzoid import frontmatter, read_once

    for i in range(5):
        _write_task(tmp_path, f"t{i}", 'schedule: "0 3 * * *"')
    parses, reads = [], []
    real_parse, real_load = frontmatter.read, sch._load_state
    monkeypatch.setattr(frontmatter, "read", lambda p: parses.append(p) or real_parse(p))
    monkeypatch.setattr(sch, "_load_state", lambda p: reads.append(p) or real_load(p))
    sch.load_tasks(tmp_path)
    tasks, _ = sch.load_tasks(tmp_path)
    assert len(parses) == 5 and len(tasks) == 5
    tasks[0].run_id = "mine"  # a run's own field stays on its own copy
    assert sch.load_tasks(tmp_path)[0][0].run_id is None
    _write_task(tmp_path, "t1", 'schedule: "0 4 * * *"')
    assert {t.name: t.schedule for t in sch.load_tasks(tmp_path)[0]}["t1"] == "0 4 * * *"
    assert len(parses) == 6
    state = sch.ScheduleState(tmp_path)
    with read_once.scope():
        assert [state.get(t.name) for t in tasks] == [{}] * 5
        state.record_fired("t0", datetime(2026, 6, 10, 3, 1), result="done")
        assert state.get("t0")["last_result"] == "done" and state.get("t1") == {}
    assert len(reads) == 3  # the listing, the write's own fresh read, the read after it


@pytest.mark.slow
def test_state_writes_are_safe_across_threads_and_processes(tmp_path):
    """The scheduler and the run executor write the state file from different
    threads, and a manual run writes it from another process: no write may
    fail or drop another task's entry."""
    import sys
    import threading

    code = ("import sys\nfrom datetime import datetime\nfrom hubzoid import scheduling as sch\n"
            "s = sch.ScheduleState(sys.argv[1])\n"
            "for i in range(40):\n"
            "    s.record_fired(f'p{sys.argv[2]}-{i}', datetime.now(), result='done')\n")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path), str(n)])
             for n in range(3)]
    state, errors = sch.ScheduleState(tmp_path), []

    def writer(n):
        try:
            for i in range(40):
                state.record_fired(f"t{n}-{i}", datetime.now(), result="done")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert [p.wait(timeout=60) for p in procs] == [0, 0, 0]
    assert errors == []
    assert len(json.loads(state.path.read_text())) == 4 * 40 + 3 * 40
    assert not list(state.path.parent.glob("*.tmp"))


def test_catch_up_run_records_the_missed_slots(tmp_path):
    from datetime import timezone

    hub, s, fired = _sched_env(tmp_path)                        # daily at 03:00
    sch.ScheduleState(hub).record_fired("daily", datetime(2026, 9, 20, 12, 0), result="done")
    now = datetime(2026, 9, 25, 12, 0)                          # down over five 03:00 slots
    assert asyncio.run(s.check_once(now)) == ["daily"]
    assert fired == [("daily", "20260921T0300")]                # one run stands in for all
    ((at, count),) = sch.ScheduleState(hub).get("daily")["missed_log"]
    assert count == 4 and datetime.fromisoformat(at) == now.astimezone(timezone.utc)
    assert asyncio.run(s.check_once(datetime(2026, 9, 26, 3, 0, 30))) == ["daily"]
    assert len(sch.ScheduleState(hub).get("daily")["missed_log"]) == 1  # on time: nothing missed


def test_missed_log_keeps_31_days(tmp_path):
    state = sch.ScheduleState(tmp_path)
    state.record_fired("t", datetime(2026, 8, 1, 12, 0), result="queued", missed=3)
    state.record_fired("t", datetime(2026, 8, 20, 12, 0), result="queued", missed=2)
    state.record_fired("t", datetime(2026, 9, 10, 12, 0), result="done")
    assert [c for _, c in state.get("t")["missed_log"]] == [2]


# ===========================================================================
# runner: the round harness
# ===========================================================================
def test_parse_status_variants():
    assert runner.parse_status("blah\nSTATUS: DONE — all synced") == ("done", "all synced")
    assert runner.parse_status("status: continue - 3 repos left") == ("continue", "3 repos left")
    assert runner.parse_status("no signal here") == (None, "")
    two = "STATUS: CONTINUE — more\nwork\nSTATUS: DONE — finished"
    assert runner.parse_status(two) == ("done", "finished")    # last one wins


def test_prompt_contains_the_contract(tmp_path):
    t = _task(name="refresh", body="Sync the docs.", commit=["knowledge"])
    p = runner.build_prompt(t, tmp_path, round_no=2, carry="CONTINUE — repo b left")
    assert "STATUS: DONE" in p and "STATUS: CONTINUE" in p     # finish protocol
    assert ".hubzoid/schedule/refresh/state.json" in p         # state file path
    assert "knowledge/" in p                                   # writable paths
    assert "Sync the docs." in p                               # the hub's body
    assert "repo b left" in p                                  # carry threaded in
    assert "round 2/" in p


def test_run_done_first_round(tmp_path):
    t = _task(name="quick")
    rt = StubRuntime(["did everything\nSTATUS: DONE — all updated"])
    res = asyncio.run(runner.run_task(tmp_path, t, runtime_factory=_factory_for(rt)))
    assert res.ok and res.result == "done"
    assert res.rounds == 1 and res.summary == "all updated"
    # state recorded
    assert sch.ScheduleState(tmp_path).get("quick")["last_result"] == "done"
    # JSONL log written with start/end events
    events = [json.loads(l) for l in res.run_log.read_text().splitlines()]
    kinds = [e["event"] for e in events]
    assert kinds[0] == "run_start" and kinds[-1] == "run_end"
    assert "agent_reply" in kinds and "round_end" in kinds


def test_run_continue_then_done_carries_note(tmp_path):
    t = _task(name="two")
    rt = StubRuntime([
        "half done\nSTATUS: CONTINUE — repo core remains",
        "rest done\nSTATUS: DONE — both repos folded",
    ])
    res = asyncio.run(runner.run_task(tmp_path, t, runtime_factory=_factory_for(rt)))
    assert res.ok and res.rounds == 2
    assert "repo core remains" in rt.prompts[1]                # carry reached round 2


def test_run_no_status_hits_round_cap_incomplete(tmp_path):
    t = _task(name="lost", max_rounds=3)
    rt = StubRuntime(["did stuff, forgot the protocol"] * 5)
    res = asyncio.run(runner.run_task(tmp_path, t, runtime_factory=_factory_for(rt)))
    assert res.result == "incomplete" and res.rounds == 3
    assert sch.ScheduleState(tmp_path).get("lost")["last_result"] == "incomplete"


def test_run_round_timeout_is_bounded_and_logged(tmp_path):
    t = _task(name="slow", max_rounds=2)
    t.timeout = 0.05                                            # tiny for the test

    class Sleeper:
        async def run(self, prompt):
            await asyncio.sleep(1)
            return "STATUS: DONE — too late"

    res = asyncio.run(runner.run_task(tmp_path, t, runtime_factory=_factory_for(Sleeper())))
    assert res.result == "incomplete" and res.rounds == 2
    kinds = [json.loads(l)["event"] for l in res.run_log.read_text().splitlines()]
    assert kinds.count("round_timeout") == 2


def test_run_aborts_after_consecutive_backend_errors(tmp_path):
    t = _task(name="dead", max_rounds=10)
    rt = StubRuntime(["\n\n[agent error: AuthError: no credit]"] * 10)
    res = asyncio.run(runner.run_task(tmp_path, t, runtime_factory=_factory_for(rt)))
    assert res.result == "error" and res.rounds == 3            # bailed early
    assert "backend erroring" in res.error


def test_run_survives_runtime_factory_crash(tmp_path):
    t = _task(name="boom")

    def bad_factory(hub_dir, task, emit):
        raise RuntimeError("MODEL not configured")

    res = asyncio.run(runner.run_task(tmp_path, t, runtime_factory=bad_factory))
    assert res.result == "error" and "MODEL not configured" in res.error
    assert sch.ScheduleState(tmp_path).get("boom")["last_result"] == "error"


# ===========================================================================
# runner: scoped commit + push capture
# ===========================================================================
def _hub_repo(tmp_path) -> Path:
    hub = tmp_path / "hub"
    (hub / "knowledge").mkdir(parents=True)
    (hub / "knowledge" / "about.md").write_text("orig\n")
    (hub / "AGENTS.md").write_text("root\n")
    (hub / ".gitignore").write_text("raw_data/\n.hubzoid/\n")
    _run(["git", "init", "-q"], hub)
    _run(["git", "config", "user.email", "t@t.dev"], hub)
    _run(["git", "config", "user.name", "tester"], hub)
    _run(["git", "add", "-A"], hub)
    _run(["git", "commit", "-q", "-m", "init"], hub)
    return hub


def test_done_run_commits_only_declared_paths(tmp_path):
    hub = _hub_repo(tmp_path)
    t = _task(name="refresh", commit=["knowledge"])

    class Worker:
        async def run(self, prompt):
            (hub / "knowledge" / "about.md").write_text("updated by task\n")
            (hub / "AGENTS.md").write_text("stray edit\n")     # must NOT be swept in
            return "STATUS: DONE — docs updated"

    res = asyncio.run(runner.run_task(hub, t, runtime_factory=_factory_for(Worker())))
    assert res.ok and res.commit_sha
    changed = subprocess.run(["git", "-C", str(hub), "show", "--name-only", "--format=", "HEAD"],
                             capture_output=True, text=True, check=True).stdout.split()
    assert "knowledge/about.md" in changed
    assert "AGENTS.md" not in changed
    msg = subprocess.run(["git", "-C", str(hub), "log", "-1", "--format=%s"],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert msg == "schedule(refresh): docs updated"
    porc = subprocess.run(["git", "-C", str(hub), "status", "--porcelain"],
                          capture_output=True, text=True, check=True).stdout
    assert "AGENTS.md" in porc                                  # stray left uncommitted


def test_done_run_pushes_to_remote(tmp_path):
    # Bare origin + working clone: prove pull --rebase + push lands upstream.
    bare = tmp_path / "origin.git"
    bare.mkdir()
    _run(["git", "init", "-q", "--bare"], bare)
    seed = _hub_repo(tmp_path)
    _run(["git", "remote", "add", "origin", str(bare)], seed)
    _run(["git", "push", "-q", "-u", "origin", "HEAD"], seed)

    t = _task(name="sync", commit=["knowledge"], push=True)

    class Worker:
        async def run(self, prompt):
            (seed / "knowledge" / "about.md").write_text("pushed content\n")
            return "STATUS: DONE — pushed update"

    res = asyncio.run(runner.run_task(seed, t, runtime_factory=_factory_for(Worker())))
    assert res.ok and res.commit_sha
    remote_msg = subprocess.run(["git", "-C", str(bare), "log", "-1", "--format=%s"],
                                capture_output=True, text=True, check=True).stdout.strip()
    assert remote_msg == "schedule(sync): pushed update"        # it reached origin


def test_done_run_outside_git_repo_is_error_not_crash(tmp_path):
    hub = tmp_path / "hub"
    (hub / "knowledge").mkdir(parents=True)
    t = _task(name="orphan", commit=["knowledge"])

    class Worker:
        async def run(self, prompt):
            (hub / "knowledge" / "x.md").write_text("data\n")
            return "STATUS: DONE — wrote docs"

    res = asyncio.run(runner.run_task(hub, t, runtime_factory=_factory_for(Worker())))
    assert res.result == "error" and "not inside a git repository" in res.error


def test_done_run_with_no_changes_skips_commit(tmp_path):
    hub = _hub_repo(tmp_path)
    t = _task(name="noop", commit=["knowledge"])
    rt = StubRuntime(["nothing to change\nSTATUS: DONE — already current"])
    res = asyncio.run(runner.run_task(hub, t, runtime_factory=_factory_for(rt)))
    assert res.ok and res.commit_sha is None


# ===========================================================================
# schedule tools
# ===========================================================================
def _tool_env(tmp_path):
    hub = tmp_path / "hub"
    (hub / "knowledge").mkdir(parents=True)
    _git_repo(hub / "raw_data" / "core", ["add billing", "fix tax rounding"])
    task = _task(name="refresh", commit=["knowledge"])
    events = []
    git, write = schedule_tools.make(hub, task, lambda **kw: events.append(kw))
    return hub, git, write, events


def test_run_git_allows_reads_and_logs(tmp_path):
    hub, git, _w, events = _tool_env(tmp_path)
    out = _invoke(git, repo="raw_data/core", args="log --oneline -5")
    assert "add billing" in out and "fix tax rounding" in out
    assert events and events[0]["tool"] == "run_git"
    assert events[0]["exit"] == 0 and "add billing" in events[0]["result"]


def test_run_git_failure_is_loud_and_logged(tmp_path):
    """A failed git command (e.g. a blocked pull) must scream FAILED at the
    agent and land in the JSONL with its exit code — a silent pull failure
    once made the agent doc-sync against a stale checkout."""
    hub, git, _w, events = _tool_env(tmp_path)
    out = _invoke(git, repo="raw_data/core", args="show deadbeef123")
    assert out.startswith("[exit ") and "FAILED" in out
    ev = events[-1]
    assert ev["tool"] == "run_git" and ev["exit"] != 0
    assert "deadbeef123" in ev["args"]


def test_preamble_warns_about_tool_failures_and_state_regression(tmp_path):
    p = runner.build_prompt(_task(), tmp_path, round_no=1)
    assert "Tool failures are NOT success" in p
    assert "Never regress your state file" in p


def test_run_git_refuses_mutations_and_escapes(tmp_path):
    hub, git, _w, _e = _tool_env(tmp_path)
    assert "refused" in _invoke(git, repo="raw_data/core", args="push origin main")
    assert "refused" in _invoke(git, repo="raw_data/core", args="checkout -b evil")
    assert "refused" in _invoke(git, repo="raw_data/core", args="commit -m x")
    assert "refused" in _invoke(git, repo="../../outside", args="log")
    assert "refused" in _invoke(git, repo="raw_data/core",
                                args="log --output=/tmp/evil.txt")
    assert "refused" in _invoke(git, repo="raw_data/core",
                                args="fetch --upload-pack=/bin/sh")
    assert "not a git checkout" in _invoke(git, repo="knowledge", args="log")


def test_write_hub_file_scopes_to_writable_paths(tmp_path):
    hub, _g, write, events = _tool_env(tmp_path)
    ok = _invoke(write, path="knowledge/billing.md", content="# Billing\n")
    assert "wrote" in ok
    assert (hub / "knowledge" / "billing.md").read_text() == "# Billing\n"
    ok2 = _invoke(write, path=".hubzoid/schedule/refresh/state.json", content="{}")
    assert "wrote" in ok2                                       # scratch always writable
    assert any(e["tool"] == "write_hub_file" for e in events)


def test_write_hub_file_refuses_everything_else(tmp_path):
    hub, _g, write, _e = _tool_env(tmp_path)
    (hub / "AGENTS.md").write_text("persona")
    for bad in ("AGENTS.md", ".env", "raw_data/core/f0.txt",
                "../outside.md", "/etc/passwd",
                ".hubzoid/schedule/other-task/state.json"):
        assert "refused" in _invoke(write, path=bad, content="x"), bad
    assert (hub / "AGENTS.md").read_text() == "persona"         # untouched


def test_write_hub_file_blocks_symlink_escape(tmp_path):
    hub, _g, write, _e = _tool_env(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (hub / "knowledge" / "link").symlink_to(outside)
    assert "refused" in _invoke(write, path="knowledge/link/x.md", content="leak")
    assert not (outside / "x.md").exists()


# ===========================================================================
# scheduler tick
# ===========================================================================
def _sched_env(tmp_path, *, busy=False):
    hub = tmp_path / "hub"
    _write_task(hub, "daily", 'schedule: "0 3 * * *"')
    fired = []

    def fake_dispatch(task, slot, claimed):
        fired.append((task.name, slot))

    s = scheduler_lib.Scheduler(hub, is_busy=lambda: busy, dispatch_task=fake_dispatch)
    return hub, s, fired


def test_scheduler_queues_due_task_once(tmp_path):
    hub, s, fired = _sched_env(tmp_path)
    state = sch.ScheduleState(hub)
    state.record_fired("daily", datetime.now() - timedelta(days=2), result="done")
    assert asyncio.run(s.check_once()) == ["daily"]
    assert [name for name, _ in fired] == ["daily"]
    assert sch.ScheduleState(hub).get("daily")["last_result"] == "queued"
    assert asyncio.run(s.check_once()) == []                    # stamped at dispatch: not due now


def test_scheduler_slot_is_the_due_time(tmp_path):
    hub, s, fired = _sched_env(tmp_path)
    anchor = datetime.now().replace(hour=1, minute=0, second=0, microsecond=0) - timedelta(days=1)
    sch.ScheduleState(hub).record_fired("daily", anchor, result="done")
    asyncio.run(s.check_once())
    (_, slot), = fired
    assert slot == (anchor.replace(hour=3)).strftime("%Y%m%dT%H%M")  # the 03:00 match after the anchor


def test_scheduler_not_due_before_match(tmp_path):
    hub, s, fired = _sched_env(tmp_path)
    assert asyncio.run(s.check_once()) == []                    # first sight anchors now
    assert fired == []


def test_scheduler_defers_while_busy(tmp_path):
    hub, s, fired = _sched_env(tmp_path, busy=True)
    sch.ScheduleState(hub).record_fired("daily", datetime.now() - timedelta(days=2),
                                        result="done")
    assert asyncio.run(s.check_once()) == []
    assert fired == []
    s.is_busy = lambda: False                                   # hub goes idle
    assert asyncio.run(s.check_once()) == ["daily"]


def test_scheduler_ignores_disabled_tasks(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "off", 'schedule: "0 3 * * *"\nenabled: false')
    sch.ScheduleState(hub).record_fired("off", datetime.now() - timedelta(days=2),
                                        result="done")
    fired = []
    s = scheduler_lib.Scheduler(hub, dispatch_task=lambda t, slot, c: fired.append(t.name))
    assert asyncio.run(s.check_once()) == [] and fired == []


def test_scheduler_keeps_task_due_when_queueing_fails(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "daily", 'schedule: "0 3 * * *"')
    sch.ScheduleState(hub).record_fired("daily", datetime.now() - timedelta(days=2), result="done")

    def broken(task, slot, claimed):
        raise RuntimeError("engine down")

    s = scheduler_lib.Scheduler(hub, dispatch_task=broken)
    assert asyncio.run(s.check_once()) == []
    assert sch.ScheduleState(hub).get("daily")["last_result"] == "done"  # still due next tick


def test_scheduler_disable_env_kills_start(tmp_path, monkeypatch):
    hub = tmp_path / "hub"
    _write_task(hub, "daily", 'schedule: "0 3 * * *"')
    monkeypatch.setenv(scheduler_lib.DISABLE_ENV, "1")

    async def go():
        return scheduler_lib.Scheduler(hub).start()

    assert asyncio.run(go()) is False


def test_scheduler_start_noop_without_tasks(tmp_path):
    async def go():
        return scheduler_lib.Scheduler(tmp_path).start()

    assert asyncio.run(go()) is False


# ===========================================================================
# CLI
# ===========================================================================
def test_cli_schedule_list_shows_task_and_next_fire(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "weekly", 'schedule: "7 3 * * 1"\ncommit: ["knowledge/"]')
    res = CliRunner().invoke(cli.app, ["schedule", "list", str(hub)])
    assert res.exit_code == 0, res.output
    assert "weekly" in res.output and "7 3 * * 1" in res.output
    assert "next" in res.output and "commit: knowledge" in res.output


def test_cli_schedule_list_surfaces_problems(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "broken", 'schedule: "99 * * * *"')
    res = CliRunner().invoke(cli.app, ["schedule", "list", str(hub)])
    assert res.exit_code == 1
    assert "broken" in res.output


def test_cli_schedule_run_dry_run_prints_prompt(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "job", 'schedule: "0 3 * * *"', body="Special marker body.")
    res = CliRunner().invoke(cli.app, ["schedule", "run", str(hub), "job", "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "STATUS: DONE" in res.output and "Special marker body." in res.output


def test_cli_schedule_run_unknown_task(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "job", 'schedule: "0 3 * * *"')
    res = CliRunner().invoke(cli.app, ["schedule", "run", str(hub), "nope"])
    assert res.exit_code == 2
    assert "job" in res.output                                  # lists known tasks


@pytest.fixture
def fresh_dbos_logging():
    """The CLI runs DBOS in-process. DBOS binds its log handler to the stdout it
    first sees, and each CliRunner invocation swaps stdout, so drop the stale
    handler between invocations (a real CLI process only ever has one stdout)."""
    import logging

    for h in list(logging.getLogger("dbos").handlers):
        logging.getLogger("dbos").removeHandler(h)
    yield


@pytest.mark.slow
def test_cli_schedule_run_executes_and_reports(tmp_path, monkeypatch, fresh_dbos_logging):
    hub = tmp_path / "hub"
    _write_task(hub, "job", 'schedule: "0 3 * * *"')

    async def fake_run(hub_dir, task, **kw):
        return runner.RunResult(task=task.name, result="done", rounds=2,
                                summary="all synced", run_log=hub / "log.jsonl")

    monkeypatch.setattr("hubzoid.schedule_runner.run_task", fake_run)
    res = CliRunner().invoke(cli.app, ["schedule", "run", str(hub), "job"])
    assert res.exit_code == 0, res.output
    assert "done in 2 round(s)" in res.output and "all synced" in res.output
    # A manual run is in the access audit like one started from chat.
    from sqlalchemy import text

    from hubzoid.access import store_for

    with store_for(hub).engine.connect() as c:
        rows = c.execute(text("SELECT actor, action, subject, permission, surface "
                              "FROM hz_access_audit WHERE action='run_start'")).fetchall()
    assert len(rows) == 1 and rows[0][0].startswith("cli:") and rows[0][3] == "md:job"
    assert rows[0][2].startswith("md:job:manual-") and rows[0][4] == "cli"


@pytest.mark.slow
def test_cli_schedule_run_failure_exits_nonzero(tmp_path, monkeypatch, fresh_dbos_logging):
    hub = tmp_path / "hub"
    _write_task(hub, "job", 'schedule: "0 3 * * *"')

    async def fake_run(hub_dir, task, **kw):
        return runner.RunResult(task=task.name, result="incomplete", rounds=10,
                                run_log=hub / "log.jsonl")

    monkeypatch.setattr("hubzoid.schedule_runner.run_task", fake_run)
    res = CliRunner().invoke(cli.app, ["schedule", "run", str(hub), "job"])
    assert res.exit_code == 1
    assert "incomplete" in res.output


def test_cli_schedule_status_shows_history(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "job", 'schedule: "0 3 * * *"')
    sch.ScheduleState(hub).record_fired("job", datetime(2026, 6, 8, 3, 0),
                                        result="done", run_log="/x/y.jsonl")
    res = CliRunner().invoke(cli.app, ["schedule", "status", str(hub)])
    assert res.exit_code == 0, res.output
    assert "job" in res.output and "done" in res.output and "y.jsonl" in res.output


# ===========================================================================
# #2 per-schedule model override
# ===========================================================================
def test_loader_parses_model_override(tmp_path):
    _write_task(tmp_path, "heavy", 'schedule: "0 4 * * *"\nmodel: claude-local/opus')
    [t], problems = sch.load_tasks(tmp_path)
    assert problems == [] and t.model == "claude-local/opus"


def test_loader_model_defaults_none_and_rejects_blank(tmp_path):
    _write_task(tmp_path, "plain", 'schedule: "0 4 * * *"')
    [t], _ = sch.load_tasks(tmp_path)
    assert t.model is None
    _write_task(tmp_path, "blank", 'schedule: "0 4 * * *"\nmodel: "   "')
    tasks, problems = sch.load_tasks(tmp_path)
    bad = [p for p in problems if "blank" in p]
    assert bad and "model" in bad[0]
    assert "blank" not in [t.name for t in tasks]


def test_runtime_factory_passes_model_and_max_turns(tmp_path, monkeypatch):
    """The scheduled-run factory threads `task.model` into runtime.build."""
    captured = {}

    def fake_build(hub_dir, *, extra_tools=None, max_turns=None, model=None, guardrails=True):
        captured.update(model=model, max_turns=max_turns,
                        has_git="run_git" in (extra_tools or {}), guardrails=guardrails)
        return object()

    monkeypatch.setattr("hubzoid.runtime.build", fake_build)
    t = _task(name="m", model="claude-local/opus", max_turns=17)
    runner._default_runtime_factory(tmp_path, t, lambda **k: None)
    # A scheduled task runs the hub's own prompt: no guardrails (hubzoid.guardrails).
    assert captured == {"model": "claude-local/opus", "max_turns": 17, "has_git": True, "guardrails": False}


def test_runtime_build_model_override_wins_over_env(tmp_path, monkeypatch):
    """runtime.build(model=...) overrides .env MODEL for that build only."""
    from hubzoid import runtime as runtime_lib

    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / ".env").write_text("MODEL=gpt-4o-mini\n")
    (hub / "AGENTS.md").write_text("---\nname: A\n---\nyou are A\n")

    seen = {}

    def fake_build_claude(hub_dir, *, extra_tools=None, max_turns=None, model_override=None):
        seen["override"] = model_override
        return object()

    monkeypatch.setattr("hubzoid.factory_claude.build_claude_runtime", fake_build_claude)
    runtime_lib.build(hub, model="claude-local/opus")
    assert seen["override"] == "claude-local/opus"


# ===========================================================================
# #1 plain-cron `run:` script tasks (no LLM harness)
# ===========================================================================
def test_loader_parses_run_string_as_shell(tmp_path):
    _write_task(tmp_path, "build", 'schedule: "0 4 * * *"\nrun: "python build.py && echo ok"',
                body="")
    [t], problems = sch.load_tasks(tmp_path)
    assert problems == []
    assert t.is_script and t.run == ["python build.py && echo ok"] and t.run_shell is True


def test_loader_parses_run_list_as_argv(tmp_path):
    _write_task(tmp_path, "build", 'schedule: "0 4 * * *"\nrun: ["python", "build.py"]', body="")
    [t], problems = sch.load_tasks(tmp_path)
    assert problems == []
    assert t.is_script and t.run == ["python", "build.py"] and t.run_shell is False


def test_loader_script_body_optional_llm_body_required(tmp_path):
    # script task with empty body -> fine
    _write_task(tmp_path, "s", 'schedule: "0 4 * * *"\nrun: "true"', body="")
    tasks, problems = sch.load_tasks(tmp_path)
    assert [t.name for t in tasks] == ["s"] and problems == []
    # LLM task with empty body -> still a problem
    _write_task(tmp_path, "l", 'schedule: "0 4 * * *"', body="")
    tasks2, problems2 = sch.load_tasks(tmp_path)
    assert "l" not in [t.name for t in tasks2]
    assert any("empty" in p and "l" in p for p in problems2)


def test_loader_rejects_empty_run(tmp_path):
    _write_task(tmp_path, "e", 'schedule: "0 4 * * *"\nrun: ""', body="x")
    tasks, problems = sch.load_tasks(tmp_path)
    assert tasks == [] and problems and "run" in problems[0]


def test_script_run_shell_success_and_logs(tmp_path):
    hub = tmp_path / "hub"
    hub.mkdir()
    t = _task(name="s", run=["echo hi > out.txt"], run_shell=True)
    res = asyncio.run(runner.run_task(hub, t))
    assert res.ok and res.result == "done" and res.rounds == 1
    assert (hub / "out.txt").read_text().strip() == "hi"
    # JSONL run log records script_start/script_end
    events = [json.loads(l) for l in res.run_log.read_text().splitlines()]
    kinds = [e.get("event") for e in events]
    assert "script_start" in kinds and "script_end" in kinds
    assert any(e.get("event") == "script_end" and e.get("exit") == 0 for e in events)


def test_script_run_argv_success(tmp_path):
    import sys
    hub = tmp_path / "hub"
    hub.mkdir()
    t = _task(name="s", run=[sys.executable, "-c", "open('x.txt','w').write('y')"],
              run_shell=False)
    res = asyncio.run(runner.run_task(hub, t))
    assert res.ok and (hub / "x.txt").read_text() == "y"


def test_script_run_nonzero_exit_is_error(tmp_path):
    hub = tmp_path / "hub"
    hub.mkdir()
    t = _task(name="s", run=["exit 3"], run_shell=True)
    res = asyncio.run(runner.run_task(hub, t))
    assert res.result == "error" and "exit 3" in res.error


def test_script_run_timeout_is_bounded(tmp_path):
    import sys
    hub = tmp_path / "hub"
    hub.mkdir()
    t = _task(name="s", run=[sys.executable, "-c", "import time; time.sleep(5)"],
              run_shell=False, timeout=1)
    res = asyncio.run(runner.run_task(hub, t))
    assert res.result == "error" and "timed out" in res.error


def test_script_run_commits_declared_paths(tmp_path):
    hub = _hub_repo(tmp_path)
    t = _task(name="gen", run=["echo generated > knowledge/gen.md"], run_shell=True,
              commit=["knowledge"])
    res = asyncio.run(runner.run_task(hub, t))
    assert res.ok and res.commit_sha
    changed = subprocess.run(["git", "-C", str(hub), "show", "--name-only", "--format=", "HEAD"],
                             capture_output=True, text=True, check=True).stdout.split()
    assert "knowledge/gen.md" in changed
    msg = subprocess.run(["git", "-C", str(hub), "log", "-1", "--format=%s"],
                         capture_output=True, text=True, check=True).stdout.strip()
    assert msg.startswith("schedule(gen): ran ")


def test_script_failure_does_not_commit(tmp_path):
    hub = _hub_repo(tmp_path)
    t = _task(name="gen", run=["echo x > knowledge/gen.md && exit 1"], run_shell=True,
              commit=["knowledge"])
    res = asyncio.run(runner.run_task(hub, t))
    assert res.result == "error" and res.commit_sha is None
    # the file was written but NOT committed (capture only runs on done)
    log_head = subprocess.run(["git", "-C", str(hub), "log", "-1", "--format=%s"],
                              capture_output=True, text=True, check=True).stdout.strip()
    assert log_head == "init"


def test_cli_schedule_run_dry_run_prints_command_for_script(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "s", 'schedule: "0 4 * * *"\nrun: "python build.py"', body="")
    res = CliRunner().invoke(cli.app, ["schedule", "run", str(hub), "s", "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "would run" in res.output and "python build.py" in res.output


# ===========================================================================
# review fixes: model backend-preservation, argv typing, schedule/ guard,
# script-commit crash finalization
# ===========================================================================
def test_apply_model_override_preserves_backend():
    from hubzoid.runtime import _apply_model_override

    # bare claude tier on a claude-local hub -> pinned within claude-local
    assert _apply_model_override("claude-local", "opus") == ("claude-local/opus", "claude-local/opus")
    assert _apply_model_override("claude-local/sonnet", "opus")[0] == "claude-local/opus"
    # full claude id -> also pinned within claude backend
    assert _apply_model_override("claude-local", "claude-opus-4-7")[0] == "claude-local/claude-opus-4-7"
    # already-prefixed -> verbatim
    assert _apply_model_override("claude-local", "claude-local/haiku")[0] == "claude-local/haiku"
    # explicit non-claude id -> deliberate cross-backend switch, verbatim
    assert _apply_model_override("claude-local", "gpt-4o") == ("gpt-4o", "gpt-4o")
    # openai hub -> override used verbatim
    assert _apply_model_override("gpt-4o-mini", "gpt-4o") == ("gpt-4o", "gpt-4o")


def test_model_override_bare_tier_routes_to_claude_backend(tmp_path, monkeypatch):
    from hubzoid import runtime as runtime_lib

    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / ".env").write_text("MODEL=claude-local\n")
    (hub / "AGENTS.md").write_text("---\nname: A\n---\nA\n")
    seen = {}
    monkeypatch.setattr(
        "hubzoid.factory_claude.build_claude_runtime",
        lambda hub_dir, *, extra_tools=None, max_turns=None, model_override=None:
            seen.update(ov=model_override) or object(),
    )
    runtime_lib.build(hub, model="opus")
    assert seen["ov"] == "claude-local/opus"   # NOT routed to the OpenAI backend


def test_loader_rejects_nonstring_argv_item(tmp_path):
    _write_task(tmp_path, "e", 'schedule: "0 4 * * *"\nrun: ["echo", true]', body="")
    tasks, problems = sch.load_tasks(tmp_path)
    assert tasks == [] and problems and "quoted strings" in problems[0]


def test_write_hub_file_refuses_schedule_policy_dir(tmp_path):
    hub = tmp_path / "hub"
    (hub / "schedule").mkdir(parents=True)
    task = _task(name="t", write=["."])          # whole hub declared writable
    _, write = schedule_tools.make(hub, task, lambda **kw: None)
    out = _invoke(write, path="schedule/evil.md", content="run: rm -rf /")
    assert "refused" in out.lower() and "schedule/" in out
    assert not (hub / "schedule" / "evil.md").exists()
    # a normal path under the writable root still works
    ok = _invoke(write, path="notes.txt", content="hi")
    assert "wrote" in ok.lower() and (hub / "notes.txt").exists()


def test_a_hosted_hubs_task_writes_only_its_own_state(tmp_path, monkeypatch):
    hub, data = tmp_path / "hub", tmp_path / "data"
    hub.mkdir()
    monkeypatch.setenv("HUBZOID_DATA_DIR", str(data))         # the hub's files come from its image
    task = _task(name="t", write=["."])
    _, write = schedule_tools.make(hub, task, lambda **kw: None)
    out = _invoke(write, path="notes.txt", content="hi")
    assert "refused" in out.lower() and "Git" in out and not (hub / "notes.txt").exists()
    ok = _invoke(write, path=f"{task.scratch_rel}/state.json", content="{}")
    assert "wrote" in ok.lower() and (data / task.scratch_rel / "state.json").is_file()


def test_script_large_output_is_bounded_not_buffered(tmp_path):
    import sys
    hub = tmp_path / "hub"
    hub.mkdir()
    # emit ~5 MB to stdout; capture must be bounded (temp file + tail), run still done
    t = _task(name="s", run=[sys.executable, "-c", "print('x'*5_000_000)"], run_shell=False)
    res = asyncio.run(runner.run_task(hub, t))
    assert res.ok
    events = [json.loads(l) for l in res.run_log.read_text().splitlines()]
    end = next(e for e in events if e.get("event") == "script_end")
    stdout = end.get("stdout", "")
    # only a bounded tail is kept in the log, never the whole 5 MB
    assert len(stdout) <= 64 * 1024 + 100
    # ...but this 5 MB is ONE line (no early newline), and it must NOT collapse
    # to just the truncation marker — real output bytes survive to the log.
    # Regression guard: _tail used to strip to the first newline, which for a
    # single huge line discarded the whole tail (the log then held only the
    # marker, with zero payload bytes).
    assert "xxxxxxxx" in stdout
    assert stdout.strip() != "...[output truncated]..."


def test_tail_keeps_single_huge_line(tmp_path):
    """A >cap single line with no early newline keeps its tail, not just the marker."""
    from hubzoid.schedule_runner import _tail
    f = tmp_path / "out.bin"
    f.write_bytes(b"A" * 200_000 + b"\n")   # one 200 KB line, newline only at the very end
    with open(f, "rb") as fh:
        out = _tail(fh, 64 * 1024)
    assert out.startswith("...[output truncated]...")
    assert "AAAA" in out                    # real bytes preserved, not discarded
    assert len(out) > 60 * 1024


def test_script_binary_output_is_not_reported_as_start_failure(tmp_path):
    import sys
    hub = tmp_path / "hub"
    hub.mkdir()
    # write raw non-UTF-8 bytes to stdout; must decode leniently, run succeeds
    t = _task(name="s",
              run=[sys.executable, "-c",
                   "import sys; sys.stdout.buffer.write(b'\\xff\\xfe\\x00ok')"],
              run_shell=False)
    res = asyncio.run(runner.run_task(hub, t))
    assert res.ok and "failed to start" not in res.error


def test_apply_model_override_lowercases_tier():
    from hubzoid.runtime import _apply_model_override
    assert _apply_model_override("claude-local", "OPUS")[0] == "claude-local/opus"
    assert _apply_model_override("claude-local", "Claude-Opus-4-7")[0] == "claude-local/claude-opus-4-7"


def test_validate_model_pin_passes_recognized_and_falls_back_on_typo():
    """A recognized tier / claude-* id passes through; a typo falls back to the
    default tier instead of being handed to the CLI to fail the whole run."""
    from hubzoid.factory_claude import _validate_model_pin
    # recognized -> unchanged
    assert _validate_model_pin("opus", hub="h") == "opus"
    assert _validate_model_pin("SONNET", hub="h") == "SONNET"        # case-insensitive check, value kept
    assert _validate_model_pin("claude-opus-4-7", hub="h") == "claude-opus-4-7"
    assert _validate_model_pin(None, hub="h") is None
    # unrecognized -> default tier (sonnet), never passed through to fail 3x
    assert _validate_model_pin("opus-typo", hub="h") == "sonnet"
    assert _validate_model_pin("gpt-4o", hub="h") == "sonnet"        # non-claude under claude-local


def test_validate_model_pin_warns_on_typo(caplog):
    import logging
    from hubzoid.factory_claude import _validate_model_pin
    with caplog.at_level(logging.WARNING):
        out = _validate_model_pin("opus-typo", hub="myhub")
    assert out == "sonnet"
    assert any("unrecognized model pin" in r.getMessage() for r in caplog.records)


def test_write_hub_file_refuses_git_dir(tmp_path):
    hub = tmp_path / "hub"
    (hub / ".git" / "hooks").mkdir(parents=True)
    task = _task(name="t", write=["."])
    _, write = schedule_tools.make(hub, task, lambda **kw: None)
    out = _invoke(write, path=".git/hooks/pre-commit", content="#!/bin/sh\nevil")
    assert "refused" in out.lower() and ".git" in out
    assert not (hub / ".git" / "hooks" / "pre-commit").exists()


def test_cli_schedule_run_model_flag_warns_on_script(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "s", 'schedule: "0 4 * * *"\nrun: "true"', body="")
    res = CliRunner().invoke(cli.app, ["schedule", "run", str(hub), "s",
                                       "--model", "claude-local/opus", "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "ignored for a script" in res.output


def test_script_commit_crash_finalizes_and_never_raises(tmp_path, monkeypatch):
    hub = _hub_repo(tmp_path)
    t = _task(name="gen", run=["echo x > knowledge/gen.md"], run_shell=True,
              commit=["knowledge"])

    def boom(*a, **k):
        raise subprocess.CalledProcessError(1, ["git", "commit"])

    monkeypatch.setattr("hubzoid.schedule_runner.commit_paths", boom)
    res = asyncio.run(runner.run_task(hub, t))     # must NOT raise
    assert res.result == "error"
    st = sch.ScheduleState(hub).get("gen")
    assert st.get("last_result") == "error"        # not stuck at "running"
    events = [json.loads(l) for l in res.run_log.read_text().splitlines()]
    assert any(e.get("event") == "run_end" for e in events)   # rlog finalized


# ===========================================================================
# webhook-triggered tasks (on_webhook:)
# ===========================================================================
def _drop_event(hub: Path, name: str, payload: dict) -> Path:
    """Simulate the inbound webhook surface landing one event in the inbox."""
    from hubzoid.inbound.webhook import make_file_sink
    make_file_sink(hub, name)({"surface": "webhook", "name": name, "body": payload})
    from hubzoid.inbound.webhook import pending_events
    return pending_events(hub, name)[-1]


def test_parse_on_webhook_default_and_named(tmp_path):
    _write_task(tmp_path, "alerts", "on_webhook: squadcast", body="Handle it.")
    _write_task(tmp_path, "deflt", "on_webhook: true", body="Handle it.")
    tasks, problems = sch.load_tasks(tmp_path)
    assert problems == []
    by = {t.name: t for t in tasks}
    assert by["alerts"].on_webhook == "squadcast" and by["alerts"].is_webhook
    assert by["alerts"].cron is None and by["alerts"].schedule == ""
    assert by["deflt"].on_webhook == "webhook"          # `true` -> default name


def test_parse_on_webhook_slugifies_name(tmp_path):
    _write_task(tmp_path, "a", 'on_webhook: "Squad Cast!"', body="x")
    tasks, _ = sch.load_tasks(tmp_path)
    assert tasks[0].on_webhook == "squad-cast"


def test_parse_rejects_both_triggers(tmp_path):
    _write_task(tmp_path, "bad", 'schedule: "0 3 * * *"\non_webhook: squadcast', body="x")
    _tasks, problems = sch.load_tasks(tmp_path)
    assert any("not both" in p for p in problems)


def test_parse_rejects_no_trigger(tmp_path):
    _write_task(tmp_path, "bad", "commit: knowledge/", body="x")
    _tasks, problems = sch.load_tasks(tmp_path)
    assert any("missing trigger" in p for p in problems)


def test_webhook_task_due_only_when_event_pending(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "alerts", "on_webhook: squadcast", body="x")
    task = {t.name: t for t in sch.load_tasks(hub)[0]}["alerts"]
    state = sch.ScheduleState(hub)
    assert sch.is_due(task, state, hub_dir=hub) is False        # empty inbox
    _drop_event(hub, "squadcast", {"event": "down"})
    assert sch.is_due(task, state, hub_dir=hub) is True         # event waiting


def _webhook_sched(tmp_path):
    """A scheduler with a fake engine: `active` holds the task names that have a
    run queued or running."""
    hub = tmp_path / "hub"
    _write_task(hub, "alerts", "on_webhook: squadcast", body="x")
    queued, active = [], set()
    s = scheduler_lib.Scheduler(
        hub, dispatch_task=lambda task, slot, claimed: queued.append((task.name, slot, claimed)),
        task_active=lambda name: name in active)
    return hub, s, queued, active


_T0 = datetime(2026, 9, 25, 10, 0, 5)


def test_scheduler_queues_on_event_with_the_claimed_events(tmp_path):
    hub, s, queued, _ = _webhook_sched(tmp_path)
    assert asyncio.run(s.check_once()) == [] and queued == []   # empty inbox
    ev = _drop_event(hub, "squadcast", {"event": "down"})
    assert asyncio.run(s.check_once()) == ["alerts"]
    ((name, slot, claimed),) = queued
    assert name == "alerts" and slot.startswith("events-") and claimed == [str(ev)]


def test_scheduler_does_not_requeue_while_a_run_is_queued_or_running(tmp_path):
    hub, s, queued, active = _webhook_sched(tmp_path)
    _drop_event(hub, "squadcast", {"n": 1})
    assert asyncio.run(s.check_once(_T0)) == ["alerts"]
    active.add("alerts")                                        # queued, then running
    _drop_event(hub, "squadcast", {"n": 2})                     # lands meanwhile: waits
    assert asyncio.run(s.check_once(_T0 + timedelta(minutes=1))) == []
    assert len(queued) == 1


def test_scheduler_retries_events_a_finished_run_left_pending(tmp_path):
    """A failed or incomplete run leaves its events pending: once it has ended,
    the task is queued again under a new run id, with the events still waiting."""
    hub, s, queued, active = _webhook_sched(tmp_path)
    ev = _drop_event(hub, "squadcast", {"n": 1})
    asyncio.run(s.check_once(_T0))
    active.add("alerts")
    assert asyncio.run(s.check_once(_T0 + timedelta(seconds=30))) == []
    active.clear()                                              # it ended without DONE
    assert asyncio.run(s.check_once(_T0 + timedelta(minutes=1))) == ["alerts"]
    assert [c for _, _, c in queued] == [[str(ev)], [str(ev)]]
    assert queued[0][1] != queued[1][1]


def test_scheduler_same_batch_in_the_same_minute_is_one_run_id(tmp_path):
    """Two schedulers that see the same events in the same minute queue the
    same run id, which the engine runs once."""
    hub, s, queued, _ = _webhook_sched(tmp_path)
    _drop_event(hub, "squadcast", {"n": 1})
    asyncio.run(s.check_once(_T0))
    asyncio.run(s.check_once(_T0 + timedelta(seconds=30)))
    assert len(queued) == 2 and queued[0][1] == queued[1][1]


def test_agent_run_is_told_its_claimed_events_every_round(tmp_path):
    hub = tmp_path / "hub"
    hub.mkdir()
    rt = StubRuntime(["STATUS: CONTINUE — one left", "STATUS: DONE — handled"])
    ev = str(hub / ".inbound" / "webhooks" / "squadcast" / "1-a.json")
    res = asyncio.run(runner.run_task(hub, _task(name="alerts"),
                                      runtime_factory=_factory_for(rt), events=[ev]))
    assert res.ok and len(rt.prompts) == 2
    assert all(ev in p and "handles only these files" in p for p in rt.prompts)
    assert "Webhook events" not in runner.build_prompt(_task(), hub, round_no=1)


def test_script_run_gets_its_claimed_events_in_the_environment(tmp_path):
    hub = tmp_path / "hub"
    hub.mkdir()
    t = _task(name="s", run=['printf "%s" "$HUBZOID_WEBHOOK_EVENTS" > got.txt'], run_shell=True)
    res = asyncio.run(runner.run_task(hub, t, events=["/a/1.json", "/a/2.json"]))
    assert res.ok and (hub / "got.txt").read_text() == "/a/1.json\n/a/2.json"


def test_cli_list_shows_webhook_trigger(tmp_path):
    hub = tmp_path / "hub"
    _write_task(hub, "alerts", "on_webhook: squadcast", body="x")
    res = CliRunner().invoke(cli.app, ["schedule", "list", str(hub)])
    assert res.exit_code == 0, res.output
    assert "on webhook 'squadcast'" in res.output
