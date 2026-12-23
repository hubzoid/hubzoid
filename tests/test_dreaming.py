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
    def __init__(self, plan=None, findings=None, fail=None):
        self.calls: list[dict] = []
        self.plan = plan
        self.findings = findings or []
        self.fail = fail

    def __call__(self, hub_dir, spec, **kw):
        self.calls.append({"spec": spec, **kw})
        if self.fail:
            raise RuntimeError(self.fail)
        if "Review these chats" in spec["prompt"]:
            return {"text": "", "json": {"findings": self.findings}, "model": "fake"}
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
    _corrections(hub, 2, ["ana", "ben"])
    low = dream.run_now(hub, requested_by="admin@localhost")
    assert low["summary"]["result"] == "not enough evidence"
    assert any("seen twice" in p and "needs 3 times" in p for p in low["summary"]["progress"]) and fake.calls == []
    # HUB-216: the same as numbers for the page's bars, and the kind of run.
    [topic] = low["summary"]["topics"]
    assert {k: topic[k] for k in ("topic", "seen", "people", "need_seen", "need_people", "ready")} == \
        {"topic": "pricing", "seen": 2, "people": 2, "need_seen": 3, "need_people": 2, "ready": False}
    assert low["kind"] == "manual" and low["chats_read"] == 0
    _corrections(hub, 1, ["ana"], start=10)
    out = dream.run_now(hub, requested_by="admin@localhost", since_days=30)
    assert out["state"] == "done", out
    [p] = out["summary"]["proposed"]
    ch = ls.get(hub, p["learning_id"])
    assert ch["source"] == "dreaming" and ch["status"] == "pending" and ch["path"] == "knowledge/pricing.md"
    assert ch["proposed_by"] == "hubzoid-dreaming" and ch["why"].startswith("Seen 3 times by 2 people.")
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
    for i, who in enumerate(["ana", "ben", "ana"]):
        signals.record(hub, "rating_down", account_id=f"u_{who}", email=f"{who}@example.org",
                       conversation_id=None, message_id=f"r{i}", topic="pricing")
    out = dream.run_now(hub, requested_by="admin@localhost")
    assert out["summary"]["questions"] and fake.calls == []    # no team words: a question, no model call
    fake.plan = PLAN
    res = dream.answer_question(hub, "pricing", "The limit is 5,000 since March.", actor="admin@localhost")
    assert ls.get(hub, res["learning_id"])["status"] == "pending"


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
        # people who opted out are never read
        owner = client.app.state.chat.store.get_conversation(cid)["owner_id"]
        signals.set_optout(hub, owner, "admin@localhost", signals_off=True)
        assert dream.chats_to_review(hub, 0, limit=10) == []
        # the API: a reviewer sees status; the chat's owner may review their own chat
        st = client.get("/api/dreaming", headers=ORIGIN).json()
        assert st["on"] is False and st["last_run"]["scope"] == "own_chat"
        dry = client.post("/api/dreaming/run", headers=ORIGIN, json={"dry_run": True}).json()
        assert dry["dry_run"] is True and dry["model_calls"] == 0


def test_gate_sentence_names_people_for_a_two_from_one_setting(hub, monkeypatch):
    """A hub set to 2 corrections from 1 person keeps the full sentence: the short
    one is only for the one-person rule (Codex review of HUB-216)."""
    import dataclasses

    from hubzoid.learnings import settings as switches

    real = switches.limits
    monkeypatch.setattr(switches, "limits", lambda h: dataclasses.replace(real(h), min_incidents=2, min_people=1))
    _corrections(hub, 2, ["ana", "ben"])
    incs = [{"at": time.time(), "accounts": {"ana"}, "conversation_id": None},
            {"at": time.time(), "accounts": {"ben"}, "conversation_id": None}]
    ok, line = dream.gate(hub, "pricing", incs)
    assert ok and line == "pricing: seen twice by 2 people, needs twice by 1 person"
