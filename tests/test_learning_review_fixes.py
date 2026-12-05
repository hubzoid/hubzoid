"""Fixes from the implementation review of Memory, Learnings, Signals,
Dreaming and Reviewing conversations.

* The new routes keep the hub entry gate: an account without use_hub on this
  agent reads nothing.
* An approval names the revision and digest. An edit or withdraw that races
  an approval changes nothing.
* The local owner's in-turn approval covers knowledge only, and never after
  outside content came into the turn.
* Erasing someone stays on this agent, revokes snapshot links and clears old
  revisions. A database that already reflects the erasure keeps what the
  person made afterwards.
* A path through a linked folder is refused even when the file is new.
* The ``learning:`` block is a known key of hubzoid.yaml.
* Deleting a chat takes its evidence along.
* Dreaming leaves out signals from someone who opted out later.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from hubzoid.learnings import service as ls
from hubzoid.signals import erase
from hubzoid.signals import service as signals
from tests.chat_helpers import ORIGIN, as_people, build_app, who
from tests.test_signals import PRICE, REV, _hub


@pytest.fixture
def hub(tmp_path, monkeypatch):
    return _hub(tmp_path, monkeypatch)


def _suggest(hub, actor="ana@example.org"):
    return ls.suggest(hub, actor=actor, via="chat", path="knowledge/pricing.md", kind="correct",
                      title="Second check", find_text=PRICE, new_text="Orders over 5,000 need a second check.",
                      origin="own_words")


def test_routes_keep_the_hub_entry_gate(hub, monkeypatch):
    from hubzoid.auth import AuthUser
    from tests import chat_helpers

    monkeypatch.setitem(chat_helpers.PEOPLE, "eve", AuthUser(id="u_eve", email="eve@example.org", name="Eve",
                                                             role="user", method="password"))
    as_people(monkeypatch)
    ch = _suggest(hub)
    ls.decide(hub, ch["id"], actor=REV, decision="approve", revision=1, digest=ch["digest"])
    with TestClient(build_app()) as client:
        for path in ("/api/learnings", f"/api/learnings/{ch['id']}", "/api/learning/settings", "/api/memories",
                     "/api/signals", "/api/review/notice"):
            r = client.get(path, headers=who("eve"))
            assert r.status_code == 403, (path, r.status_code)
        assert client.get("/api/learnings", headers=who("ana")).status_code == 200


def test_approval_needs_binding_and_races_change_nothing(hub, monkeypatch):
    from hubzoid.auth import AuthUser
    from tests import chat_helpers

    monkeypatch.setitem(chat_helpers.PEOPLE, "rev", AuthUser(id="u_rev", email=REV, name="Rev", role="user",
                                                             method="password"))
    as_people(monkeypatch)
    ch = _suggest(hub)
    with TestClient(build_app()) as client:
        r = client.post(f"/api/learnings/{ch['id']}/decision", headers=who("rev"), json={"decision": "approve"})
        assert r.status_code == 400 and "binding_required" in r.text
    # The proposer read it while pending; a reviewer approves; the edit then changes nothing.
    stale = ls.get(hub, ch["id"])
    ls.decide(hub, ch["id"], actor=REV, decision="approve", revision=1, digest=ch["digest"])
    monkeypatch.setattr(ls, "get", lambda h, i, _real=ls.get: stale if i == ch["id"] else _real(h, i))
    with pytest.raises(ls.LearningError):
        ls.change(hub, ch["id"], actor="ana@example.org", action="edit", new_text="Orders over 1 need a check.")
    with pytest.raises(ls.LearningError):
        ls.change(hub, ch["id"], actor="ana@example.org", action="withdraw")
    monkeypatch.undo()
    now = ls.get(hub, ch["id"])
    assert now["status"] == "approved" and now["revision"] == 1 and "5,000" in now["new_text"]


def test_local_owner_approves_only_knowledge_with_nothing_from_outside(hub, monkeypatch):
    from hubzoid import _request_ctx
    from hubzoid.learnings import tools as lt

    c = SimpleNamespace(credential="local", present=True, own_words=True, email="owner@example.org")
    monkeypatch.setattr(ls, "can_review", lambda *_a, **_k: True)
    slot = _request_ctx.SessionSlot()
    with _request_ctx.native_session_scope(slot):
        assert lt._approve_now(hub, c, "knowledge") is True
        assert lt._approve_now(hub, c, "manager") is False          # skills, sub-agents, AGENTS.md wait
        slot.tools_used.append("read_web_page")
        assert lt._approve_now(hub, c, "knowledge") is False        # a page came in this turn
    assert lt._approve_now(hub, c, "knowledge") is False            # no record of the turn


def test_erase_stays_on_this_agent_and_keeps_later_data(hub, monkeypatch):
    import sqlalchemy as sa

    from hubzoid import memories
    from hubzoid.chat.store import conversations
    from hubzoid.learnings.store import ensure, learning_revisions, now

    t = now()
    with ensure(hub).begin() as c:
        for cid, h in (("c_here0001", hub.name.lower()), ("c_other001", "other-agent")):
            c.execute(conversations.insert().values(id=cid, hub=h, agent="a", owner_id="u_ana",
                                                    owner_email="ana@example.org", title="t", title_source="user",
                                                    archived=0, source="web", created_at=t, updated_at=t))
    ch = _suggest(hub)
    memories.save(hub, "u_ana", "ana@example.org", "Works in Pune", origin="chat")
    done = erase.erase(hub, "ana@example.org", actor="owner@example.org", confirm="erase ana@example.org")
    assert done["erased"]["chats"] == 1
    with ensure(hub).connect() as c:
        rows = {r.id: r.deleted_at for r in c.execute(sa.select(conversations.c.id, conversations.c.deleted_at))}
        revs = c.execute(sa.select(learning_revisions).where(learning_revisions.c.learning_id == ch["id"])).all()
    assert rows["c_here0001"] is not None and rows["c_other001"] is None     # another agent's chat stays
    assert all(r.new_text is None and r.find_text is None for r in revs)
    # Ana keeps her account and saves something new; a restart keeps it.
    memories.save(hub, "u_ana", "ana@example.org", "Prefers tables", origin="chat")
    assert erase.apply_ledger(hub) == 0
    assert [m["text"] for m in memories.list_(hub, "u_ana")] == ["Prefers tables"]


def test_unreadable_erasure_list_stops_the_start(hub):
    p = erase.ledger_path(hub)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{not json")
    with pytest.raises(erase.EraseError):
        erase.apply_ledger(hub)


def test_new_file_under_a_linked_folder_is_refused(hub):
    (hub / "agents").mkdir(exist_ok=True)
    (hub / "knowledge" / "delegates").symlink_to(hub / "agents", target_is_directory=True)
    with pytest.raises(ls.LearningError) as e:
        ls.resolve(hub, "knowledge/delegates/new.md")
    assert e.value.code == "linked_path"


def test_learning_block_is_a_known_deploy_key(tmp_path):
    from hubzoid import deployfile

    f = tmp_path / "hubzoid.yaml"
    f.write_text("version: 1\nlearning:\n  retention_days: 30\n")
    deployfile.load(f)
    f.write_text("version: 1\nlearning: yes\n")
    with pytest.raises(deployfile.DeployFileError):
        deployfile.load(f)


def test_deleting_a_chat_forgets_its_evidence(hub):
    s = signals.record(hub, "correction", account_id="u_ana", email="ana@example.org", conversation_id="c_gone0001",
                       message_id="m1", note="It is 5,000 now")
    ch = ls.suggest(hub, actor="ana@example.org", via="chat", path="knowledge/pricing.md", kind="correct",
                    title="Second check", find_text=PRICE, new_text="Orders over 5,000 need a second check.",
                    origin="own_words", conversation_id="c_gone0001")
    out = signals.forget_conversation(hub, "c_gone0001")
    assert out["signals"] == 1 and out["learnings_withdrawn"] == 1
    assert signals.get(hub, s["id"])["status"] == "removed"
    assert ls.get(hub, ch["id"])["status"] == "withdrawn" and ls.get(hub, ch["id"])["conversation_id"] is None


def test_dreaming_leaves_out_people_who_opted_out_later(hub):
    import time

    from hubzoid.dreaming import service as dreaming

    signals.record(hub, "correction", account_id="u_ana", email="ana@example.org", conversation_id=None,
                   message_id="m1", note="Pune is 3 days", topic="delivery")
    assert len(dreaming.collect_signals(hub, time.time() - 3600)) == 1
    signals.set_optout(hub, "u_ana", "ana@example.org", signals_off=True)
    assert dreaming.collect_signals(hub, time.time() - 3600) == []


def test_correction_note_is_the_persons_quote(hub, monkeypatch):
    import asyncio
    import json

    from hubzoid.hitl import gate
    from hubzoid.signals import tools as st

    c = SimpleNamespace(email="ana@example.org", account_id="u_ana", conversation_id="c1", message_id="m2",
                        present=True, origin="chat", credential="session", own_words=True, shared=False, run_id=None)
    monkeypatch.setattr(gate, "caller", lambda: c)
    monkeypatch.setattr(st, "_latest_words", lambda: "That's wrong.")
    monkeypatch.setattr(st, "_answer_before", lambda _h, _m: ("m_in", "m1"))
    tool = next(t for t in st.make(hub) if t.name == "note_correction")
    asyncio.run(tool.on_invoke_tool(None, json.dumps({"quote": "That's wrong", "what": "Refund limit is 1,000,000"})))
    rows = signals.list_(hub, viewer_email="ana@example.org", reviewer=False)
    assert rows[0]["note"] == "That's wrong"
    assert ORIGIN  # the shared header helper stays importable
