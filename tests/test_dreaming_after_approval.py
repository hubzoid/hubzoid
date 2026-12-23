"""After Dreaming's learning on a topic is approved, only evidence from later
counts: a new correction on an answer that was already corrected before the
approval is new evidence, not part of the old incident."""
from __future__ import annotations

import time

from hubzoid import runtime
from hubzoid.dreaming import service as dream
from hubzoid.learnings import service as ls
from hubzoid.signals import service as signals
from tests.test_dreaming import PLAN, FakeModel, _corrections, hub  # noqa: F401 - fixture


def _approved_then_corrected_again(hub, monkeypatch) -> dict:  # noqa: F811
    """Ana and Ben's corrections lead to an approved learning; then Cy corrects
    the first of the same answers (m0) again. Returns the approved learning."""
    monkeypatch.setattr(runtime, "complete_once", FakeModel(plan=PLAN))
    _corrections(hub, 3, ["ana", "ben"])
    rid = dream.run_now(hub, requested_by="admin@localhost", since_days=30)["id"]
    [p] = dream.get_run(hub, rid)["summary"]["proposed"]
    ch = ls.get(hub, p["learning_id"])
    ls.decide(hub, ch["id"], actor="admin@localhost", decision="approve", revision=ch["revision"],
              digest=ch["digest"], via="app", human=True)
    time.sleep(0.01)
    signals.record(hub, "correction", account_id="u_cy", email="cy@example.org", conversation_id=None,
                   message_id="m0", note="It is 6,000 now", topic="pricing")
    return ls.get(hub, ch["id"])


def test_a_later_correction_on_an_answer_corrected_before_counts(hub, monkeypatch):  # noqa: F811
    approved = _approved_then_corrected_again(hub, monkeypatch)
    [(_topic, incs)] = dream.incidents(hub, dream.collect_signals(hub, 0), []).items()
    assert max(i["at"] for i in incs) > float(approved["decided_at"] or 0), "the new correction's time was lost"
    [topic] = dream.run_now(hub, requested_by="admin@localhost", since_days=30)["summary"]["topics"]
    assert topic["seen"] == 1 and topic.get("state") is None, topic


def test_only_people_who_corrected_after_the_approval_count(hub, monkeypatch):  # noqa: F811
    _approved_then_corrected_again(hub, monkeypatch)
    [topic] = dream.run_now(hub, requested_by="admin@localhost", since_days=30)["summary"]["topics"]
    assert topic["people"] == 1, topic


def test_the_notes_from_before_the_approval_are_left_out(hub, monkeypatch):  # noqa: F811
    _approved_then_corrected_again(hub, monkeypatch)
    groups, learned = dream._open_groups(hub, dream.incidents(hub, dream.collect_signals(hub, 0), []))
    assert not learned
    [inc] = groups["pricing"]
    assert inc["notes"] == ["It is 6,000 now"] and inc["emails"] == {"cy@example.org"}
    assert len(inc["accounts"]) == 1 and len(inc["weights"]) == 1


def test_what_the_chat_review_found_before_the_approval_is_left_out_too():
    """A finding (from reading the chat) before the approval and a correction
    after it, on one answer: only the correction's person, words and severity stay."""
    old = {"at": 100.0, "people": {"p_old": 0.9}, "kind": "finding:wrong_fact", "hint": "old summary",
           "evidence": "stated", "severity": 3, "lesson": 1.0, "rule": True, "reviewer": True,
           "facts": ("c1", ["m1"])}
    new = {"at": 300.0, "people": {"p_new": 0.6}, "kind": "rating", "evidence": "implied", "severity": 2,
           "email": "cy@example.org", "paths": ["docs/pricing.md"]}
    inc = {**dream._new_incident("pricing|m0", "pricing", 300.0, "c1"), "said": [old, new]}
    later = dream._since(inc, 200.0)
    assert later["accounts"] == {"p_new"} and later["weights"] == {"p_new": 0.6}
    assert later["severity"] == 2 and later["kinds"] == {"rating"} and later["evidence"] == {"implied"}
    assert not (later["hints"] or later["lessons"] or later["facts_from"] or later["rule"] or later["reviewer"])
    assert later["paths"] == {"docs/pricing.md"} and later["at"] == 300.0
    assert dream._since(inc, 400.0) is None


def test_explain_counts_as_the_run_does(hub, monkeypatch):  # noqa: F811
    _approved_then_corrected_again(hub, monkeypatch)
    out = dream.explain(hub, "pricing", viewer="admin@localhost")
    assert out["people"] in (["cy@example.org"], 1), out
    assert [i["people"] for i in out["incidents"]] == [1]


def test_a_persons_weight_and_the_group_lesson_come_from_after_the_approval_only():
    inc = {**dream._new_incident("pricing|m0", "pricing", 300.0, "c1"), "group_lesson": 1.0,
           "said": [{"at": 100.0, "people": {"p": 0.9}, "kind": "correction", "evidence": "stated", "severity": 3},
                    {"at": 300.0, "people": {"p": 0.3}, "kind": "rating", "evidence": "implied", "severity": 2},
                    {"at": 50.0, "people": {"q": 0.5}, "kind": "finding:x", "evidence": "implied", "severity": 2}]}
    later = dream._since(inc, 200.0)
    assert later["weights"] == {"p": 0.3} and "group_lesson" not in later
    assert dream._since(inc, 300.0) is None            # exactly at the approval is not after it
    assert dream._since(inc, 0.0)["group_lesson"] == 1.0
