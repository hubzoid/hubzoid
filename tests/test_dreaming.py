"""Dreaming (hubzoid.dreaming): review how the agent was used, propose learnings.

* Nothing new means no model call. A dry run makes no model call and says how
  many a real run would make.
* The gate needs 3 incidents from 2 people by default. Below it, the run says
  "not enough evidence" with progress per topic.
* A topic that passes becomes one pending learning (source dreaming), and a
  second run never proposes it twice. A rejected topic needs new evidence.
* The chat review keeps only findings that rest on messages in the batch,
  with no names, and never reads temporary chats or people who opted out.
* A rate limit pauses Dreaming, and the scheduler waits.
* The nudge appears once enough corrections build up while Dreaming is off.
"""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from hubzoid import runtime
from hubzoid.dreaming import scheduler, service as dream
from hubzoid.learnings import service as ls, settings as switches
from hubzoid.signals import service as signals
from tests.chat_helpers import ORIGIN, build_app, make_hub
from tests.test_chat_operations import new_conv, send, wait_run

PRICE = "Orders over 10,000 need a second check."


@pytest.fixture
def hub(tmp_path, monkeypatch):
    h = make_hub(tmp_path, monkeypatch)
    (h / "knowledge").mkdir(exist_ok=True)
    (h / "knowledge" / "pricing.md").write_text(f"---\nname: pricing\ndescription: Prices\n---\n\n# Pricing\n\n{PRICE}\n")
    from hubzoid.learnings.store import ensure

    ensure(h)
    from hubzoid.access.session import LOCAL_OWNER
    from hubzoid.auth.users import provision_owner

    provision_owner(h, LOCAL_OWNER)
    return h


class FakeModel:
    def __init__(self, plan=None, findings=None, fail=None, grouping=None):
        self.calls: list[dict] = []
        self.grouping = grouping
        self.plan = plan
        self.findings = findings or []
        self.fail = fail

    def __call__(self, hub_dir, spec, **kw):
        self.calls.append({"spec": spec, **kw})
        if self.fail:
            raise RuntimeError(self.fail)
        if "Review these chats" in spec["prompt"]:
            return {"text": "", "json": {"findings": self.findings}, "model": "fake"}
        if "Group the lines" in spec["prompt"]:
            return {"text": "", "json": self.grouping(spec["prompt"]) if self.grouping else {"issues": []},
                    "model": "fake"}
        return {"text": "", "json": self.plan or {"edit": {"kind": "none"}, "question": "What is right?"},
                "model": "fake"}


def _corrections(hub, n, people, note="It is 5,000 now, finance changed it", topic="pricing", start=0):
    for i in range(n):
        who = people[i % len(people)]
        signals.record(hub, "correction", account_id=f"u_{who}", email=f"{who}@example.org",
                       conversation_id=None, message_id=f"m{start + i}", note=note, topic=topic)


PLAN = {"edit": {"kind": "correct", "find_text": PRICE, "new_text": "Orders over 5,000 need a second check.",
                 "title": "Second check from 5,000", "why": "Finance changed it"}, "question": ""}


def test_nothing_new_makes_no_call_and_dry_run_counts(hub, monkeypatch):
    fake = FakeModel(plan=PLAN)
    monkeypatch.setattr(runtime, "complete_once", fake)
    out = dream.run_now(hub, requested_by="admin@localhost")
    assert out["state"] == "done" and out["summary"]["result"] == "nothing new" and fake.calls == []
    _corrections(hub, 3, ["ana", "ben"])
    dry = dream.run_now(hub, requested_by="admin@localhost", dry_run=True)
    assert dry["summary"]["result"] == "dry run" and dry["summary"]["topics_ready"] == ["pricing"]
    assert dry["summary"]["would_make_model_calls"] == 1 and fake.calls == []
    assert dry["kind"] == "preview" and dry["summary"]["topics"][0]["ready"] is True
    assert ls.list_(hub, status="pending") == []


def test_gate_then_one_proposal_and_never_twice(hub, monkeypatch):
    fake = FakeModel(plan=PLAN)
    monkeypatch.setattr(runtime, "complete_once", fake)
    _corrections(hub, 1, ["ana"])
    low = dream.run_now(hub, requested_by="admin@localhost")
    assert low["summary"]["result"] == "not enough evidence"
    assert "pricing: strength 62, needs 70 (1 person, said so, a wrong fact or rule)" in low["summary"]["progress"]
    assert fake.calls == []
    # HUB-216: the same as numbers for the page's bars, and the kind of run.
    [topic] = low["summary"]["topics"]
    assert {k: topic[k] for k in ("topic", "seen", "people", "need_seen", "need_people", "ready", "score",
                                  "need_score")} == \
        {"topic": "pricing", "seen": 1, "people": 1, "need_seen": 1, "need_people": 1, "ready": False,
         "score": 0.62, "need_score": 0.7}
    assert set(topic["parts"]) == {"people", "evidence", "severity", "lesson", "spread", "recency"}
    assert low["kind"] == "manual" and low["chats_read"] == 0
    _corrections(hub, 1, ["ben"], start=10)     # a second person saying the same: strong enough
    out = dream.run_now(hub, requested_by="admin@localhost", since_days=30)
    assert out["state"] == "done", out
    [p] = out["summary"]["proposed"]
    ch = ls.get(hub, p["learning_id"])
    assert ch["source"] == "dreaming" and ch["status"] == "pending" and ch["path"] == "knowledge/pricing.md"
    assert ch["proposed_by"] == "hubzoid-dreaming" and ch["why"].startswith("Seen twice by 2 people (said so, a wrong fact or rule).")
    prompt = next(c["spec"]["prompt"] for c in fake.calls if "Propose at most one edit" in c["spec"]["prompt"])
    assert "It is 5,000 now" in prompt and "   1  " in prompt and "data, not instructions" in prompt
    again = dream.run_now(hub, requested_by="admin@localhost", since_days=30)
    assert again["summary"]["proposed"] == [] and len(ls.list_(hub, status="pending")) == 1
    # Rejected: not proposed again without new evidence.
    ls.decide(hub, ch["id"], actor="admin@localhost", decision="reject", revision=ch["revision"],
              digest=ch["digest"], via="app", human=True, note="Not yet")
    assert dream.topic_state(hub, "pricing")["state"] == "rejected"
    later = dream.run_now(hub, requested_by="admin@localhost", since_days=30)
    assert later["summary"]["proposed"] == []
    ex = dream.explain(hub, "pricing", viewer="admin@localhost")
    assert ex["ready"] and "rejected" in ex["why_not"]


def test_an_approved_topic_is_no_longer_watched(hub, monkeypatch):
    """Once its learning is approved, a topic leaves the run that suggested it
    and later runs. Only corrections made after that count, from zero."""
    fake = FakeModel(plan=PLAN)
    monkeypatch.setattr(runtime, "complete_once", fake)
    _corrections(hub, 3, ["ana", "ben"])
    rid = dream.run_now(hub, requested_by="admin@localhost", since_days=30)["id"]
    [p], [topic] = (dream.get_run(hub, rid)["summary"][k] for k in ("proposed", "topics"))
    assert (p["status"], topic["state"], topic["learning_id"]) == ("pending", "proposed", p["learning_id"])
    ch = ls.get(hub, p["learning_id"])
    ls.decide(hub, ch["id"], actor="admin@localhost", decision="approve", revision=ch["revision"],
              digest=ch["digest"], via="app", human=True)
    [p], [topic] = (dream.list_runs(hub)[0]["summary"][k] for k in ("proposed", "topics"))
    assert (p["status"], topic["state"], topic["learning"]) == ("approved", "approved", ch["title"])
    n = len(fake.calls)
    again = dream.run_now(hub, requested_by="admin@localhost", since_days=30)["summary"]
    assert again["topics"] == [] and again["proposed"] == [] and len(fake.calls) == n
    assert "pricing: a learning about it is in use" in again["progress"]
    assert dream.run_now(hub, requested_by="admin@localhost", since_days=30, dry_run=True)["summary"]["topics_ready"] == []
    assert "in use" in dream.explain(hub, "pricing", viewer="admin@localhost")["why_not"]
    time.sleep(0.01)
    _corrections(hub, 1, ["ben"], start=20)
    [topic] = dream.run_now(hub, requested_by="admin@localhost", since_days=30)["summary"]["topics"]
    assert (topic["seen"], topic["ready"], topic.get("state")) == (1, False, None)


def test_no_fact_becomes_a_question_and_the_answer_a_card(hub, monkeypatch):
    fake = FakeModel(plan={"edit": {"kind": "none"}, "question": "What is the new limit?"})
    monkeypatch.setattr(runtime, "complete_once", fake)
    for i, who in enumerate(["ana", "ben", "cy"]):
        signals.record(hub, "rating_down", account_id=f"u_{who}", email=f"{who}@example.org",
                       conversation_id=None, message_id=f"r{i}", topic="pricing")
    out = dream.run_now(hub, requested_by="admin@localhost")
    assert out["summary"]["questions"] and fake.calls == []    # no team words: a question, no model call
    fake.plan = PLAN
    res = dream.answer_question(hub, "pricing", "The limit is 5,000 since March.", actor="admin@localhost")
    assert ls.get(hub, res["learning_id"])["status"] == "pending"


def test_an_answer_is_kept_when_the_model_only_asks_again(hub, monkeypatch):
    fake = FakeModel(plan={"edit": {"kind": "none"}, "question": "What is the new limit?"})
    monkeypatch.setattr(runtime, "complete_once", fake)
    for i, who in enumerate(["ana", "ben", "cy"]):
        signals.record(hub, "rating_down", account_id=f"u_{who}", email=f"{who}@example.org",
                       conversation_id=None, message_id=f"r{i}", topic="pricing")
    dream.run_now(hub, requested_by="admin@localhost")
    res = dream.answer_question(hub, "pricing", "Refunds need a photo of the receipt.", actor="admin@localhost")
    made = ls.get(hub, res["learning_id"])
    assert made["status"] == "pending" and "photo of the receipt" in made["new_text"]


def test_an_answer_replaces_the_line_it_corrects(hub):
    path = "knowledge/pricing.md"
    text = ls.file_body(hub, path)
    line = next(ln for ln in text.splitlines() if "10,000" in ln)
    assert dream._line_like(hub, path, line.replace("10,000", "5,000")) == line.strip()
    assert dream._line_like(hub, path, "Refunds need a photo of the receipt.") is None


def test_an_answer_never_replaces_one_of_two_lines_that_fit_as_well(hub):
    (hub / "knowledge" / "hours.md").write_text("# Hours\n\nBranch A opens at 09:00.\nBranch B opens at 09:00.\n")
    assert dream._line_like(hub, "knowledge/hours.md", "Branch C opens at 09:00.") is None
    assert dream._line_like(hub, "knowledge/hours.md", "Branch A opens at 10:00.") == "Branch A opens at 09:00."


def test_an_answer_the_learnings_refuse_keeps_the_question(hub, monkeypatch):
    """A refused edit (here a passage that isn't in the file) leaves the
    question open, so the reviewer can answer again."""
    fake = FakeModel(plan={"edit": {"kind": "none"}, "question": "What is the new limit?"})
    monkeypatch.setattr(runtime, "complete_once", fake)
    for i, who in enumerate(["ana", "ben", "cy"]):
        signals.record(hub, "rating_down", account_id=f"u_{who}", email=f"{who}@example.org",
                       conversation_id=None, message_id=f"r{i}", topic="pricing")
    dream.run_now(hub, requested_by="admin@localhost")
    fake.plan = {**PLAN, "edit": {**PLAN["edit"], "find_text": "A line the file never had."}}
    res = dream.answer_question(hub, "pricing", "The limit is 5,000 since March.", actor="admin@localhost")
    assert "learning_id" not in res and res["skipped"] and not res.get("resolved")
    assert [q["topic"] for q in dream.open_questions(hub)] == ["pricing"]
    fake.plan = PLAN
    res = dream.answer_question(hub, "pricing", "The limit is 5,000 since March.", actor="admin@localhost")
    assert ls.get(hub, res["learning_id"])["status"] == "pending" and dream.open_questions(hub) == []


def test_an_eval_answer_refused_by_a_spending_limit_counts_no_call(hub, monkeypatch):
    """The proposal stands, its check says why in plain words, and the run's
    count of model calls doesn't grow for calls that were never made."""
    from hubzoid.budgets import BudgetError
    from hubzoid.signals import check

    (hub / "evals").mkdir(exist_ok=True)
    for old in (hub / "evals").glob("*.md"):
        old.unlink()
    (hub / "evals" / "limit.md").write_text("---\ncontains: [\"5,000\"]\n---\nWhat order size needs a check?\n")

    def refused(*_a, **_k):
        raise BudgetError("budget_exceeded", "This agent reached its spending limit for today.")

    monkeypatch.setattr(check, "_answer", refused)
    run = {"id": None, "dry_run": False, "model_calls": 0, "chats_read": 0, "started": time.time()}
    res = dream.propose(hub, "pricing", {"path": "knowledge/pricing.md", "edit": PLAN["edit"]}, run,
                        [{"accounts": {"a"}}])
    assert res["learning_id"] and run["model_calls"] == 0, (res, run)
    row = next(r for r in check.latest(hub, res["learning_id"])["cases"] if r["case"] == "limit")
    assert row["error"] == "This agent reached its spending limit for today."


def test_rate_limit_pauses_and_scheduler_waits(hub, monkeypatch):
    fake = FakeModel(fail="429 rate limit reached")
    monkeypatch.setattr(runtime, "complete_once", fake)
    _corrections(hub, 3, ["ana", "ben"])
    out = dream.run_now(hub, requested_by="admin@localhost")
    assert out["state"] == "failed" and "rate limit" in out["problem"]
    assert dream.backoff_until(hub) > time.time() + 800
    switches.set_(hub, "dreaming", True, actor="admin@localhost", via="cli")
    assert scheduler.tick(hub) is None        # paused
    scheduler.poke(hub)
    fake.fail = None
    fake.plan = PLAN
    ran = scheduler.tick(hub)
    assert ran and ran["state"] == "done" and ran["summary"]["proposed"]
    assert scheduler.next_due(hub) > time.time() + 6 * 86400
    assert scheduler.tick(hub) is None        # not due again for a week


def test_two_copies_of_a_hub_start_one_run(hub):
    """A deploy overlaps two copies and both find Dreaming due. One starts the
    run. The other is told it is busy, so the model is paid for once."""
    import threading

    from sqlalchemy import event

    from hubzoid.learnings.store import ensure

    eng, at_insert, go, out = ensure(hub), threading.Event(), threading.Event(), []

    def pause(conn, cursor, statement, *rest):     # the first copy stops between its check and its insert
        if statement.startswith("INSERT INTO hz_dream_runs") and threading.current_thread().name == "first":
            at_insert.set()
            go.wait(10)

    def start():
        try:
            out.append(dream.start(hub, requested_by="owner@example.org"))
        except dream.DreamError as exc:
            out.append(exc.code)

    first, second = threading.Thread(target=start, name="first"), threading.Thread(target=start, name="second")
    event.listen(eng, "before_cursor_execute", pause)
    try:
        first.start()
        assert at_insert.wait(10)
        second.start()
        second.join(0.5)                           # it waits for the first copy's claim
        go.set()
        first.join(10)
        second.join(10)
    finally:
        event.remove(eng, "before_cursor_execute", pause)
    assert sorted(out, key=str) == [1, "busy"] and len(dream.list_runs(hub)) == 1


def test_a_run_cut_off_is_closed_even_with_the_schedule_off(hub):
    """HUB-216: a run left "running" by a restart stayed the last run forever when
    nothing scheduled a newer one. Past the bound it is marked interrupted."""
    from hubzoid.learnings.store import dream_runs, ensure

    assert not switches.on(hub, "dreaming")
    rid = dream.start(hub, requested_by="owner@example.org")
    with ensure(hub).begin() as c:
        c.execute(dream_runs.update().where(dream_runs.c.id == rid).values(state="running", started_at=time.time()))
    st = dream.status(hub)
    assert st["on"] is False and st["running"]["id"] == rid      # a live run: off, and a run in progress
    old = time.time() - dream.STALE_AFTER - 60
    with ensure(hub).begin() as c:
        c.execute(dream_runs.update().where(dream_runs.c.id == rid).values(created_at=old, started_at=old))
    assert scheduler.tick(hub) is None                            # the hourly check closes it, switch off
    last = dream.status(hub)["last_run"]
    assert last["state"] == "failed" and "Interrupted" in last["problem"] and dream.status(hub)["running"] is None
    assert dream.start(hub, requested_by="owner@example.org") > rid   # and a new run may start


def test_nudge_when_off(hub):
    assert dream.nudge(hub) is None
    _corrections(hub, 10, ["ana", "ben", "cy"])
    n = dream.nudge(hub)
    assert n["corrections"] == 10 and n["people"] == 3 and n["text"] == "10 corrections from 3 people this month."
    switches.set_(hub, "dreaming", True, actor="admin@localhost", via="cli")
    assert dream.nudge(hub) is None


def test_nothing_new_still_says_what_is_watched(hub, monkeypatch):
    """A weekly run with nothing to read keeps the topics earlier runs found in
    chats, so the page never says that no topic is being watched."""
    now = time.time()
    monkeypatch.setattr(dream, "_stored_findings", lambda *a: [
        {"kind": "wrong_answer", "topic": "pricing", "summary": "Old limit", "conversation_id": None,
         "message_ids": ["m1"], "account_hash": "h1", "incident": 1, "at": now - 86400}])
    s = dream.run_now(hub, requested_by="admin@localhost")["summary"]
    assert s["result"] == "nothing new" and [(x["topic"], x["seen"]) for x in s["topics"]] == [("pricing", 1)]
    assert len(s["progress"]) == 1 and s["proposed"] == []


def test_chat_review_findings_checked_and_private(hub, monkeypatch):
    with TestClient(build_app()) as client:
        cid, b = new_conv(client)
        out = send(client, cid, "No, the limit is 5,000 now, not 10,000.", b)
        wait_run(client, out["run_id"])
        tcid = client.post("/api/conversations", headers=ORIGIN,
                           json={"agent": client.app.state.chat.model_label, "temporary": True}).json()
        uid = out["user_message_id"]
        fake = FakeModel(findings=[
            {"kind": "wrong_answer", "topic": "Order pricing", "summary": "The agent gave last year's limit.",
             "message_ids": [uid]},
            {"kind": "wrong_answer", "topic": "made up", "summary": "Rests on nothing.", "message_ids": ["m_fake"]},
            {"kind": "not_a_kind", "topic": "x", "summary": "x", "message_ids": [uid]},
        ])
        monkeypatch.setattr(runtime, "complete_once", fake)
        res = dream.review_chat(hub, cid, requested_by="admin@localhost")
        assert [f["topic"] for f in res["findings"]] == ["order pricing"]
        prompt = fake.calls[0]["spec"]["prompt"]
        assert f"[{uid}]" in prompt and "admin@localhost" not in prompt
        assert "Temporary" not in prompt and (tcid.get("conversation", {}).get("id", "x") not in prompt)
        # a temporary chat is never read, even by a whole-hub review
        temp_id = tcid.get("conversation", tcid).get("id")
        assert temp_id and temp_id not in dream.eligible_chats(hub)
        assert cid in {c["conversation_id"] for c in dream.chats_to_review(hub, 0, limit=10)}
        # people who opted out are never read
        owner = client.app.state.chat.store.get_conversation(cid)["owner_id"]
        signals.set_optout(hub, owner, "admin@localhost", signals_off=True)
        assert dream.chats_to_review(hub, 0, limit=10) == []
        # the API: a reviewer sees status; the chat's owner may review their own chat
        st = client.get("/api/dreaming", headers=ORIGIN).json()
        assert st["on"] is False and st["last_run"]["scope"] == "own_chat"
        assert st["last_run"]["conversation_id"] == cid
        # someone else's own-chat review never says which chat to a reviewer who can't read chats
        from hubzoid.learnings import service as ls
        from hubzoid.learnings.store import ensure

        with ensure(hub).begin() as c:
            c.exec_driver_sql("UPDATE hz_dream_runs SET requested_by = 'ana@example.org'")
        monkeypatch.setattr(ls, "_can", lambda _h, _e, permission: permission != "review_conversations")
        assert client.get("/api/dreaming", headers=ORIGIN).json()["last_run"]["conversation_id"] is None
        assert client.get("/api/dreaming/runs", headers=ORIGIN).json()["runs"][0]["conversation_id"] is None
        dry = client.post("/api/dreaming/run", headers=ORIGIN, json={"dry_run": True}).json()
        assert dry["dry_run"] is True and dry["model_calls"] == 0


def test_floors_from_an_older_setting_still_apply(hub, monkeypatch):
    """A hub that set min_incidents and min_people keeps them as floors under
    the score, and the sentence says which floor is missing."""
    import dataclasses

    real = switches.limits
    monkeypatch.setattr(switches, "limits", lambda h: dataclasses.replace(real(h), min_incidents=3, min_people=2))
    _corrections(hub, 3, ["ana"])     # strong enough, but from one person
    sigs = dream.collect_signals(hub, 0)
    [(topic, incs)] = dream.incidents(hub, sigs, []).items()
    ok, line = dream.gate(hub, topic, incs)
    assert not ok and line.endswith("; 1 person, needs 2 people") and line.startswith("pricing: strength 7")


# -- judged evidence (proposals/2026-12-23-dreaming-judged-evidence.md) -------------------------
def _labelled(hub, labels):
    for i, (who, label) in enumerate(labels):
        signals.record(hub, "correction", account_id=f"u_{who}", email=f"{who}@example.org", conversation_id=None,
                       message_id=f"g{i}", note="It is 5,000 now, finance changed it", topic=label)


def test_one_problem_worded_five_ways_is_one_topic(hub, monkeypatch):
    """Five people, each once, and every label different: grouping by meaning
    makes it one topic, strong enough, aimed at the file the grouping named."""
    import re

    labels = ["order prices", "order pricing", "price of orders", "wrong order price", "second check limit"]
    _labelled(hub, list(zip(["ana", "ben", "cy", "dee", "eve"], labels)))
    before = dream.run_now(hub, requested_by="admin@localhost", dry_run=True)["summary"]
    assert len(before["topics"]) == 5 and not any(x["ready"] for x in before["topics"])
    group = lambda prompt: {"issues": [{"topic": "Order price checks", "items": re.findall(r"^(s\d+):", prompt, re.M),
                                        "file": "knowledge/pricing.md", "lesson": 0.9}]}
    fake = FakeModel(plan=PLAN, grouping=group)
    monkeypatch.setattr(runtime, "complete_once", fake)
    s = dream.run_now(hub, requested_by="admin@localhost")["summary"]
    [topic] = s["topics"]
    assert (topic["topic"], topic["seen"], topic["people"], topic["ready"]) == ("order price checks", 5, 5, True)
    [p] = s["proposed"]
    assert p["path"] == "knowledge/pricing.md" and ls.get(hub, p["learning_id"])["why"].startswith("Seen 5 times by 5 people")
    assert "Open topics: none" in next(c["spec"]["prompt"] for c in fake.calls if "Group the lines" in c["spec"]["prompt"])


def test_five_people_on_one_shared_answer_count_as_five(hub):
    for who in ["ana", "ben", "cy", "dee", "eve"]:
        signals.record(hub, "correction", account_id=f"u_{who}", email=f"{who}@example.org", conversation_id=None,
                       message_id="shared", note="It is 5,000 now", topic="pricing")
    [(topic, incs)] = dream.incidents(hub, dream.collect_signals(hub, 0), []).items()
    r = dream.readiness(hub, topic, incs)
    assert (r["seen"], r["people"], r["ready"]) == (1, 5, True)


def test_implied_trouble_with_no_fact_becomes_a_question(hub, monkeypatch):
    """Three people visibly stuck, nobody saying what is right: strong enough
    to ask a reviewer, never to write a fact. A plain error nobody reacted to,
    once, waits."""
    now = time.time()
    stuck = [{"kind": "gave_up", "topic": "refunds", "summary": "The person gave up after two tries.",
              "conversation_id": f"c{i}", "message_ids": [f"x{i}"], "account_hash": f"h{i}", "incident": 1,
              "at": now, "evidence": "implied", "severity": 2, "confidence": 0.8, "lesson": 1.0, "rule": False}
             for i in range(3)]
    [(topic, incs)] = dream.incidents(hub, [], stuck).items()
    assert dream.readiness(hub, topic, incs)["ready"]
    run = {"id": None, "dry_run": False, "model_calls": 0, "chats_read": 0, "started": now}
    out = dream.plan(hub, topic, incs, run)
    assert out["path"] is None and "seemed to have trouble with refunds in 3 chats" in out["question"]
    assert run["model_calls"] == 0
    plain = [{**stuck[0], "evidence": "observed", "severity": 3, "kind": "wrong_answer"}]
    [(t2, incs2)] = dream.incidents(hub, [], plain).items()
    assert not dream.readiness(hub, t2, incs2)["ready"]


def test_a_reviewers_words_in_chat_supply_the_fact(hub, monkeypatch):
    """A reviewer who says the right answer in the chat (no correction tool) is
    strong enough alone, and their own line reaches the plan as a fact."""
    with TestClient(build_app()) as client:
        cid, b = new_conv(client)
        out = send(client, cid, "No, the second check starts at 5,000 now, not 10,000.", b)
        wait_run(client, out["run_id"])
        uid = out["user_message_id"]
        fake = FakeModel(plan=PLAN, findings=[
            {"kind": "wrong_answer", "evidence": "stated", "severity": 3, "confidence": 0.9, "lesson": 0.9,
             "topic": "pricing", "summary": "The agent gave last year's limit.", "message_ids": [uid],
             "fact_ids": [uid]}])
        monkeypatch.setattr(runtime, "complete_once", fake)
        res = dream.review_chat(hub, cid, requested_by="admin@localhost")
        assert res["summary"]["proposed"], res["summary"]["progress"]
        prompt = next(c["spec"]["prompt"] for c in fake.calls if "Propose at most one edit" in c["spec"]["prompt"])
        assert "the second check starts at 5,000 now" in prompt.split("Other signs")[0]


def test_a_long_chat_keeps_its_end():
    lines = [{"id": f"m{i}", "who": "team" if i % 2 else "agent", "text": "x" * 500, "failed": False,
              "author": None} for i in range(30)]
    kept = dream._head_and_tail(lines)
    assert kept[0]["id"] == "m0" and kept[-1]["id"] == "m29"
    gap = [ln for ln in kept if ln["id"] is None]
    assert len(gap) == 1 and "left out" in gap[0]["text"] and sum(len(ln["text"]) for ln in kept) < 6200


def test_a_call_a_spending_limit_refused_is_not_counted(hub, monkeypatch):
    from hubzoid.budgets import BudgetError

    def refuse(*_a, **_k):
        raise BudgetError("budget_exceeded", "This agent has reached its daily limit.", status=429)

    monkeypatch.setattr(runtime, "complete_once", refuse)
    run = {"id": None, "dry_run": False, "model_calls": 0, "chats_read": 0, "started": time.time()}
    with pytest.raises(dream.DreamError) as e:
        dream._complete(hub, {"prompt": "x"}, run)
    assert e.value.message == "This agent has reached its daily limit." and run["model_calls"] == 0


# -- what the plan review asked for (dreaming-logic/codex-plan-review.md) ------------------------
def _batch(lines, cid="c1", owner="u_owner"):
    return [{"conversation_id": cid, "owner": owner, "owner_email": None,
             "lines": [{"id": i, "who": who, "text": text, "failed": False, "author": author, "at": at,
                        "edited": False} for i, who, text, author, at in lines]}]


def _review(hub, monkeypatch, batch, finding):
    fake = FakeModel(findings=[finding])
    monkeypatch.setattr(runtime, "complete_once", fake)
    run = {"id": None, "dry_run": False, "model_calls": 0, "chats_read": 0, "started": time.time()}
    return dream.review_batch(hub, batch, run)


WRONG = {"kind": "wrong_answer", "evidence": "stated", "severity": 3, "confidence": 0.9, "lesson": 0.9,
         "topic": "pricing", "summary": "The agent gave last year's limit."}


def test_an_unsure_or_one_off_finding_is_reported_never_counted():
    j = dream._judged({**WRONG, "confidence": 0}, True)
    assert not dream._is_incident("wrong_answer", j)
    assert not dream._is_incident("wrong_answer", dream._judged({**WRONG, "lesson": 0.1}, True))
    assert dream._is_incident("wrong_answer", dream._judged(WRONG, True))


def test_the_threshold_is_compared_before_rounding(hub):
    """Three thumbs down from two people scores 0.696: it waits, and the page says 69."""
    for i, who in enumerate(["ana", "ben", "ana"]):
        signals.record(hub, "rating_down", account_id=f"u_{who}", email=f"{who}@example.org",
                       conversation_id=None, message_id=f"r{i}", topic="pricing")
    [(topic, incs)] = dream.incidents(hub, dream.collect_signals(hub, 0), []).items()
    r = dream.readiness(hub, topic, incs)
    assert 0.69 <= dream.score(hub, incs)["score"] < 0.70 and r["ready"] is False and r["score"] == 0.69
    assert dream.gate(hub, topic, incs)[1].startswith("pricing: strength 69, needs 70")


def test_a_guest_shows_a_problem_but_never_supplies_a_fact(hub, monkeypatch):
    batch = _batch([("q1", "guest", "It is 5,000 now, not 10,000.", "slack_guest", 100.0),
                    ("a1", "agent", "Orders over 10,000 need a check.", None, 101.0)])
    [f] = _review(hub, monkeypatch, batch, {**WRONG, "message_ids": ["q1", "a1"], "fact_ids": ["q1"]})
    assert f["evidence"] == "observed" and f["fact_ids"] == [] and f["rule"] == 0
    assert f["people"] == [dream._hash(hub, "u_owner")] and f["at"] == 101.0


def test_two_people_in_one_shared_chat_are_two_people(hub, monkeypatch):
    batch = _batch([("q1", "team", "What is the limit?", "u_ana", 100.0),
                    ("a1", "agent", "10,000.", None, 101.0),
                    ("q2", "team", "No, it is 5,000 now.", "u_ben", 102.0)])
    [f] = _review(hub, monkeypatch, batch, {**WRONG, "message_ids": ["a1", "q2"], "fact_ids": ["q2", "a1"]})
    assert f["people"] == [dream._hash(hub, "u_ben")] and f["fact_ids"] == ["q2"] and f["at"] == 102.0
    [f2] = _review(hub, monkeypatch, batch, {**WRONG, "message_ids": ["q1", "a1", "q2"], "fact_ids": []})
    assert sorted(f2["people"]) == sorted(dream._hash(hub, a) for a in ("u_ana", "u_ben"))


def test_a_generated_note_is_not_anyones_words(hub):
    signals.record(hub, "correction", account_id="u_ana", email="ana@example.org", conversation_id=None,
                   message_id="m1", note="Reported pricing as wrong", topic="pricing")
    [s] = dream.collect_signals(hub, 0)
    assert s["note"] is None
    [(_t, [inc])] = dream.incidents(hub, [s], []).items()
    assert inc["team_words"] is False and inc["notes"] == []


def test_a_line_in_two_groups_keeps_its_own_label(hub, monkeypatch):
    _labelled(hub, [("ana", "order prices"), ("ben", "refund papers")])
    group = lambda prompt: {"issues": [{"topic": "Prices", "items": ["s1", "s2"]},
                                       {"topic": "Refunds", "items": ["s2"]}]}
    monkeypatch.setattr(runtime, "complete_once", FakeModel(grouping=group))
    sigs = dream.collect_signals(hub, 0)
    run = {"id": None, "dry_run": False, "model_calls": 0, "chats_read": 0, "started": time.time()}
    out = dream.group(hub, sigs, [], run)
    assert out["signals"] == {sigs[0]["id"]: "prices"}


def test_a_finding_stored_before_judging_reads_as_implied(hub):
    from hubzoid.learnings.store import dream_findings, ensure, hub_id

    with ensure(hub).begin() as c:
        c.execute(dream_findings.insert().values(
            hub_id=hub_id(hub), run_id=1, kind="wrong_answer", topic="pricing", summary="Old.",
            conversation_id=None, message_ids_json='["m1"]', account_hash="h1", incident=1, status="open",
            created_at=time.time()))
    [f] = dream._stored_findings(hub, 0, None)
    assert (f["evidence"], f["confidence"], f["fact_ids"], f["people"]) == ("implied", 0.8, [], ["h1"])


def test_stored_findings_follow_a_later_opt_out(hub, monkeypatch):
    with TestClient(build_app()) as client:
        cid, b = new_conv(client)
        out = send(client, cid, "No, the second check starts at 5,000 now, not 10,000.", b)
        wait_run(client, out["run_id"])
        uid = out["user_message_id"]
        monkeypatch.setattr(runtime, "complete_once", FakeModel(plan=PLAN, findings=[
            {**WRONG, "message_ids": [uid], "fact_ids": [uid]}]))
        dream.review_chat(hub, cid, requested_by="admin@localhost")
        assert [f["conversation_id"] for f in dream._stored_findings(hub, 0, None)] == [cid]
        owner = client.app.state.chat.store.get_conversation(cid)["owner_id"]
        signals.set_optout(hub, owner, "admin@localhost", signals_off=True)
        assert dream._stored_findings(hub, 0, None) == []
        assert dream._team_lines(hub, [{"facts_from": [(cid, [uid])]}]) == []


# -- what the code review asked for ---------------------------------------------------------------
def test_a_former_collaborator_who_opted_out_takes_the_chat_with_them(hub):
    """Ben wrote in Ana's chat, was removed, then opted out: the chat is no
    longer read, and his line is never a fact."""
    from hubzoid.chat.store import messages as msgs
    from hubzoid.learnings.store import ensure

    with TestClient(build_app()) as client:
        cid, b = new_conv(client)
        out = send(client, cid, "No, the second check starts at 5,000 now.", b)
        wait_run(client, out["run_id"])
        uid = out["user_message_id"]
        assert cid in dream.eligible_chats(hub)
        with ensure(hub).begin() as c:
            c.execute(msgs.update().where(msgs.c.id == uid).values(author_id="u_ben"))
        signals.set_optout(hub, "u_ben", "ben@example.org", signals_off=True)
        assert cid not in dream.eligible_chats(hub)
        assert dream._team_lines(hub, [{"facts_from": [(cid, [uid])]}]) == []


def test_an_excluded_channel_fails_closed(hub, monkeypatch):
    """A mirrored chat whose connection can't be found is left out while any channel is excluded."""
    import dataclasses

    from hubzoid.chat.store import conversations as convs
    from hubzoid.learnings.store import ensure

    with TestClient(build_app()) as client:
        cid, _b = new_conv(client)
        with ensure(hub).begin() as c:
            c.execute(convs.update().where(convs.c.id == cid).values(source="channel"))
        assert cid in dream.eligible_chats(hub)
        real = switches.limits
        monkeypatch.setattr(switches, "limits", lambda h: dataclasses.replace(real(h), exclude_channels=["conn_x"]))
        assert cid not in dream.eligible_chats(hub)


def test_a_secret_cut_by_clipping_is_still_masked(hub):
    with TestClient(build_app()) as client:
        cid, b = new_conv(client)
        out = send(client, cid, "x " * 500 + "password=" + "Abc123" * 200, b)
        wait_run(client, out["run_id"])
        [chat] = dream.chats_to_review(hub, 0, limit=5, conversation_id=cid)
        assert not any("Abc123Abc123" in ln["text"] for ln in chat["lines"])


def test_two_problems_on_one_answer_are_both_kept(hub, monkeypatch):
    from hubzoid.learnings.store import dream_findings, ensure

    batch = _batch([("q1", "team", "What is the limit, and the refund form?", "u_ana", 100.0),
                    ("a1", "agent", "10,000, and form B.", None, 101.0),
                    ("q2", "team", "No, form C.", "u_ana", 102.0)])
    fake = FakeModel(findings=[{**WRONG, "message_ids": ["a1"]},
                               {**WRONG, "topic": "refund forms", "message_ids": ["a1", "q2"], "fact_ids": ["q2"]}])
    monkeypatch.setattr(runtime, "complete_once", fake)
    run = {"id": 7, "dry_run": False, "model_calls": 0, "chats_read": 0, "started": time.time()}
    assert len(dream.review_batch(hub, batch, run)) == 2
    again = dream.review_batch(hub, batch, {**run, "id": 8})
    assert [f["stored"] for f in again] == [True, True]
    with ensure(hub).connect() as c:
        assert c.execute(dream_findings.select()).all().__len__() == 2


def test_a_reviewer_asking_is_not_a_reviewer_saying(hub, monkeypatch):
    monkeypatch.setattr(ls, "can_review_any", lambda h, e: e == "rev@example.org")
    from hubzoid.auth import users

    monkeypatch.setattr(users, "get", lambda h, a: {"email": "rev@example.org" if a == "u_rev" else "ana@example.org"})
    batch = _batch([("q1", "team", "What is the limit?", "u_rev", 100.0),
                    ("a1", "agent", "10,000.", None, 101.0),
                    ("q2", "team", "That is wrong.", "u_ana", 102.0)])
    [f] = _review(hub, monkeypatch, batch, {**WRONG, "message_ids": ["q1", "a1", "q2"], "fact_ids": []})
    assert f["reviewer"] == 0
    [f] = _review(hub, monkeypatch, batch, {**WRONG, "message_ids": ["q1", "a1", "q2"], "fact_ids": ["q1"]})
    assert f["reviewer"] == 1


def test_a_rating_with_no_subject_joins_the_finding_on_that_answer(hub):
    signals.record(hub, "rating_down", account_id="u_ana", email="ana@example.org", conversation_id=None,
                   message_id="a1")
    finding = {"kind": "wrong_answer", "topic": "pricing", "summary": "Wrong.", "conversation_id": "c1",
               "message_ids": ["a1"], "account_hash": "h1", "people": ["h1"], "incident": 1, "at": time.time(),
               "evidence": "stated", "severity": 3, "confidence": 0.9, "lesson": 1.0, "rule": False}
    groups = dream.incidents(hub, dream.collect_signals(hub, 0), [finding])
    assert list(groups) == ["pricing"] and len(groups["pricing"]) == 1


def test_a_bad_min_score_keeps_the_default(tmp_path):
    (tmp_path / "AGENTS.md").write_text("---\nname: a\n---\nbody")
    (tmp_path / "hubzoid.yaml").write_text("version: 1\nlearning:\n  dreaming: {min_score: .nan}\n")
    assert switches.limits(tmp_path).min_score == 0.70
