"""Signals, offers, Based on, the eval check and erasure (hubzoid.signals).

* A rating becomes a signal and taking the rating back removes it. A
  regenerate records a signal on the answer it replaced.
* A correction needs the person's own words. An offer is made only with
  someone present, the switch on and the person not muted. A teammate's tap
  suggests a learning, a reviewer's tap approves it.
* "Based on" lists what an answer read and says when the file changed since.
* Retention keeps only what kind and when.
* The eval check runs safe cases before and after, skips the rest with a
  reason, and runs a changed case once more.
* Erasing a person goes after a preview, and a restored older backup is
  erased again when the hub starts.
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from hubzoid.learnings import service as ls
from hubzoid.signals import check, erase, offers, retention, service
from tests.chat_helpers import ORIGIN, as_people, build_app, make_hub, who
from tests.test_chat_operations import new_conv, op, send, wait_run

REV = "rev@example.org"
PRICE = "Orders over 10,000 need a second check."


def _hub(tmp_path, monkeypatch):
    hub = make_hub(tmp_path, monkeypatch)
    (hub / "knowledge").mkdir(exist_ok=True)
    (hub / "knowledge" / "pricing.md").write_text(
        f"---\nname: pricing\ndescription: Prices\n---\n\n# Pricing\n\n{PRICE}\n")
    from hubzoid import access
    from hubzoid.learnings.store import ensure

    ensure(hub)
    gs = access.store_for(hub)
    for email in ("ana@example.org", "ben@example.org", REV):
        gs.grant(email, hub.name, "use_hub", actor="t")
    gs.grant(REV, hub.name, "review_learnings", actor="t")
    gs.grant("ana@example.org", hub.name, "suggest_learnings", actor="t")
    return hub


@pytest.fixture
def hub(tmp_path, monkeypatch):
    return _hub(tmp_path, monkeypatch)


def _answered(client, text="hello"):
    cid, b = new_conv(client)
    out = send(client, cid, text, b)
    wait_run(client, out["run_id"])
    return cid, out


def test_rating_and_regenerate_signals(hub):
    with TestClient(build_app()) as client:
        cid, out = _answered(client)
        aid = out["assistant_message_id"]
        url = f"/api/conversations/{cid}/messages/{aid}/feedback"
        assert client.put(url, headers=ORIGIN, json={"expected_revision": "absent", "rating": "negative",
                                                     "comment": "Wrong price"}).status_code == 200
        got = client.get("/api/signals", headers=ORIGIN).json()["signals"]
        assert [(s["kind"], s["message_id"], s["note"]) for s in got] == [("rating_down", aid, "Wrong price")]
        # Changing the rating replaces the signal, deleting it removes it.
        assert client.put(url, headers=ORIGIN, json={"expected_revision": 1, "rating": "positive"}).status_code == 200
        assert [s["kind"] for s in client.get("/api/signals", headers=ORIGIN).json()["signals"]] == ["rating_up"]
        assert client.request("DELETE", url, headers=ORIGIN, json={"expected_revision": 2}).status_code == 204
        assert client.get("/api/signals", headers=ORIGIN).json()["signals"] == []

        regen = op(client, cid, {"kind": "regenerate", "target_message_id": out["user_message_id"]}).json()
        wait_run(client, regen["run_id"])
        got = client.get("/api/signals?kind=regenerate", headers=ORIGIN).json()["signals"]
        assert len(got) == 1 and got[0]["message_id"] == aid

        # Switch off: nothing is recorded.
        from hubzoid.learnings import settings as switches

        switches.set_(hub, "signals", False, actor="admin@localhost", via="cli")
        assert service.record(hub, "correction", account_id="u", email="a@x.org", conversation_id=cid,
                              message_id=aid) is None


def test_optout_and_removal_rules(hub):
    s = service.record(hub, "correction", account_id="u_ana", email="ana@example.org", conversation_id="c1",
                       message_id="m1", note="It is 5,000 now")
    assert s["note"] == "It is 5,000 now"
    with pytest.raises(service.SignalError) as e:
        service.remove(hub, s["id"], actor="ben@example.org")
    assert e.value.code == "permission_denied"
    service.remove(hub, s["id"], actor="ana@example.org")
    assert service.list_(hub, viewer_email="ana@example.org", reviewer=False) == []
    service.set_optout(hub, "u_ana", "ana@example.org", signals_off=True)
    assert service.record(hub, "correction", account_id="u_ana", email="ana@example.org", conversation_id="c1",
                          message_id="m1") is None
    # a note holding a secret is dropped, the signal kept
    t = service.record(hub, "rating_down", account_id="u_ben", email="ben@example.org", conversation_id="c2",
                       message_id="m2", note="key sk-ant-api03-" + "a" * 40)
    assert t is not None and t["note"] is None
    # a teammate sees only their own; a reviewer sees everyone's, but without review_conversations
    # (and not a manager) no chat link, no name and no note
    assert service.list_(hub, viewer_email="ana@example.org", reviewer=False) == []
    rev = service.list_(hub, viewer_email=REV, reviewer=True)
    assert rev[0]["kind"] == "rating_down"
    assert rev[0]["email"] is None and rev[0]["conversation_id"] is None and rev[0]["note"] is None


def _call(tools, name, args):
    ft = next(t for t in tools if t.name == name)
    return asyncio.run(ft.on_invoke_tool(None, json.dumps(args)))


def _caller(email, account, present=True, **kw):
    return SimpleNamespace(email=email, account_id=account, conversation_id="c_corr", message_id="m_reply",
                           present=present, origin="chat", credential="session", own_words=True, shared=False,
                           run_id=None, **kw)


def test_correction_offer_teammate_then_reviewer(hub, monkeypatch):
    from hubzoid.hitl import gate
    from hubzoid.signals import tools as st

    tools = st.make(hub)
    monkeypatch.setattr(st, "_answer_before", lambda _h, _m: ("m_in", "m_answer"))
    monkeypatch.setattr(st, "_latest_words", lambda: "No, it's 5,000 now, finance changed it.")
    ana = _caller("ana@example.org", "u_ana")
    monkeypatch.setattr(gate, "caller", lambda: ana)
    keep = {"for": "everyone", "file": "knowledge/pricing.md", "replace": PRICE,
            "text": "Orders over 5,000 need a second check.", "why": "Finance changed it"}
    refused = _call(tools, "note_correction", {"quote": "it was always 5,000", "what": "price"})
    assert refused.startswith("Not recorded")
    out = _call(tools, "note_correction", {"quote": "it's 5,000 now", "what": "The limit is 5,000", "keep": keep})
    assert "Correction noted" in out and "Nothing is saved yet" in out
    sig = service.list_(hub, viewer_email="ana@example.org", reviewer=False)[0]
    assert sig["kind"] == "correction" and sig["message_id"] == "m_answer"
    o = offers.get(hub, 1)
    assert o["target"] == "everyone" and o["status"] == "offered"
    with pytest.raises(offers.OfferError):  # a different text than was shown
        offers.accept(hub, o["id"], account_id="u_ana", email="ana@example.org", digest="sha256:nope")
    with pytest.raises(offers.OfferError):  # not their offer
        offers.accept(hub, o["id"], account_id="u_ben", email="ben@example.org", digest=o["digest"])
    got = offers.accept(hub, o["id"], account_id="u_ana", email="ana@example.org", digest=o["digest"])
    assert got["learning"]["status"] == "pending"

    # The reviewer makes the same kind of correction in their own words, with
    # nothing from outside the hub in the turn, and taps once: approved at once.
    from hubzoid import _request_ctx
    from hubzoid.learnings import service as ls

    rev = _caller(REV, "u_rev")
    monkeypatch.setattr(gate, "caller", lambda: rev)
    monkeypatch.setattr(st, "_latest_words", lambda: "Correct: VIP orders over 2,000 need a manager.")
    keep2 = {"for": "everyone", "file": "knowledge/pricing.md", "text": "VIP orders over 2,000 need a manager."}
    slot = _request_ctx.SessionSlot()
    with _request_ctx.native_session_scope(slot):
        _call(tools, "note_correction", {"quote": "VIP orders over 2,000", "what": "VIP rule", "keep": keep2})
    o2 = [x for x in (offers.get(hub, i) for i in (2, 3)) if x][0]
    assert o2["origin"] == "own_words"
    got2 = offers.accept(hub, o2["id"], account_id="u_rev", email=REV, digest=o2["digest"])
    assert got2["learning"]["status"] == "approved"
    # A double tap saves once.
    with pytest.raises(offers.OfferError):
        offers.accept(hub, o2["id"], account_id="u_rev", email=REV, digest=o2["digest"])
    # After a web page came into the turn, the reviewer's tap only suggests.
    keep3 = {"for": "everyone", "file": "knowledge/pricing.md", "text": "Gift orders ship free."}
    monkeypatch.setattr(st, "_latest_words", lambda: "Correct: gift orders ship free.")
    slot = _request_ctx.SessionSlot()
    slot.tools_used.append("fetch_page")
    with _request_ctx.native_session_scope(slot):
        _call(tools, "note_correction", {"quote": "gift orders ship free", "what": "gift", "keep": keep3})
    o3 = max((offers.get(hub, i) for i in range(1, 8) if offers.get(hub, i)), key=lambda x: x["id"])
    assert o3["origin"] == "context"
    got3 = offers.accept(hub, o3["id"], account_id="u_rev", email=REV, digest=o3["digest"])
    assert got3["learning"]["status"] == "pending" and ls.get(hub, got3["learning"]["id"])["status"] == "pending"
    from hubzoid.learnings import view

    assert "VIP orders over 2,000" in view.body(hub, "knowledge/pricing.md",
                                                 (hub / "knowledge" / "pricing.md").read_text())


def test_no_offer_when_muted_absent_or_switched_off(hub, monkeypatch):
    from hubzoid.hitl import gate
    from hubzoid.learnings import settings as switches
    from hubzoid.signals import tools as st

    tools = st.make(hub)
    keep = {"for": "me", "text": "I like answers as tables."}
    absent = _caller("ana@example.org", "u_ana", present=False)
    monkeypatch.setattr(gate, "caller", lambda: absent)
    assert "nobody is in the chat" in _call(tools, "offer_to_keep", {"moment": "preference", **keep})
    service.set_optout(hub, "u_ana", "ana@example.org", offers_off=True)
    ana = _caller("ana@example.org", "u_ana")
    monkeypatch.setattr(gate, "caller", lambda: ana)
    assert "turned offers off" in _call(tools, "offer_to_keep", {"moment": "preference", **keep})
    ben = _caller("ben@example.org", "u_ben")
    monkeypatch.setattr(gate, "caller", lambda: ben)
    switches.set_(hub, "offers", False, actor="admin@localhost", via="cli")
    assert "offers are off" in _call(tools, "offer_to_keep", {"moment": "preference", **keep})
    switches.set_(hub, "offers", True, actor="admin@localhost", via="cli")
    out = _call(tools, "offer_to_keep", {"moment": "preference", **keep})
    assert "Nothing is saved yet" in out
    o = offers.get(hub, 1)
    m = offers.accept(hub, o["id"], account_id="u_ben", email="ben@example.org", digest=o["digest"])
    assert m["memory"]["text"] == "I like answers as tables."


def test_based_on_and_retention(hub):
    import hashlib

    from hubzoid.learnings import view

    body = view.body(hub, "knowledge/pricing.md", ls.file_body(hub, "knowledge/pricing.md"))
    sha = hashlib.sha256(body.strip().encode()).hexdigest()
    service.save_reads(hub, conversation_id="c1", message_id="m1", account_id="u_ana",
                       reads=[{"path": "knowledge/pricing.md", "sha": sha, "learnings": []}])
    assert service.based_on(hub, "m1")[0] == {"path": "knowledge/pricing.md", "learnings": [], "changed_since": False}
    (hub / "knowledge" / "pricing.md").write_text("---\nname: pricing\ndescription: Prices\n---\n\nNew text.\n")
    view.invalidate(hub)
    assert service.based_on(hub, "m1")[0]["changed_since"] is True
    s = service.record(hub, "correction", account_id="u_ana", email="ana@example.org", conversation_id="c1",
                       message_id="m1", note="It is wrong")
    assert s["targets"][0]["path"] == "knowledge/pricing.md"
    done = retention.purge(hub, at=time.time() + 200 * 86400)
    assert done["signals"] == 1 and done["reads"] == 1
    from hubzoid.learnings.store import ensure, signals
    import sqlalchemy as sa

    with ensure(hub).connect() as c:
        row = c.execute(sa.select(signals)).first()
    assert row.kind == "correction" and row.note is None and row.email is None and row.status == "purged"


def test_this_is_wrong_points_at_one_passage_the_answer_read(hub):
    with TestClient(build_app()) as client:
        cid, out = _answered(client)
        mid = out["assistant_message_id"]
        service.save_reads(hub, conversation_id=cid, message_id=mid, account_id="u_admin",
                           reads=[{"path": "knowledge/pricing.md", "sha": "x", "learnings": []},
                                  {"path": "knowledge/other.md", "sha": "y", "learnings": []}])
        r = client.post(f"/api/messages/{mid}/wrong", headers=ORIGIN, json={"path": "knowledge/pricing.md"})
        assert r.status_code == 200 and r.json()["recorded"] is True
        sig = r.json()["signal"]
        assert sig["kind"] == "correction" and sig["topic"] == "pricing"
        assert [t["path"] for t in sig["targets"]] == ["knowledge/pricing.md"]
        # A file the answer never read is refused, and so is a message nobody can read.
        bad = client.post(f"/api/messages/{mid}/wrong", headers=ORIGIN, json={"path": "knowledge/secret.md"})
        assert bad.status_code == 400 and bad.json()["detail"]["code"] == "not_read"
        assert client.post("/api/messages/m_nope/wrong", headers=ORIGIN, json={"path": "x"}).status_code == 404


def test_eval_check_before_after_skips_and_confirms(hub):
    ev = hub / "evals"
    ev.mkdir(exist_ok=True)
    for old in ev.glob("*.md"):
        old.unlink()
    (ev / "limit.md").write_text("---\ncontains: [\"5,000\"]\n---\nWhat order size needs a second check?\n")
    (ev / "tools.md").write_text("---\nexpect_tools: [read_knowledge]\n---\nLook it up.\n")
    (ev / "nothing.md").write_text("Say hello.\n")
    ch = ls.suggest(hub, actor="ana@example.org", via="app", path="knowledge/pricing.md", kind="correct",
                    title="limit", find_text=PRICE, new_text="Orders over 5,000 need a second check.", why="x",
                    present=True, origin="own_words")
    calls = []

    def answer(system, reference, prompt):
        calls.append(reference)
        return "Over 5,000." if "5,000" in reference else "Over 10,000."

    out = check.run(hub, ch["id"], actor=REV, answer=answer)
    row = next(r for r in out["cases"] if r["case"] == "limit")
    assert row["before"]["passed"] is False and row["after"]["passed"] is True
    assert row["changed"] and row["runs"] == 2 and row["confirmed"] is True
    reasons = {s["case"]: s["reason"] for s in out["skipped"]}
    assert "tool" in reasons["tools"] and "nothing to grade" in reasons["nothing"]
    assert out["summary"]["better"] == 1 and len(calls) == 4
    card = ls.public(hub, ls.get(hub, ch["id"]), viewer=REV)
    assert card["eval_checks"].startswith("Eval check: 1 ran, 1 better") and card["eval_check"]["cases"]


def test_erase_preview_then_erase_and_restore_reapplies(tmp_path, monkeypatch):
    hub = _hub(tmp_path, monkeypatch)
    from hubzoid import access
    from hubzoid.auth import AuthUser
    from tests import chat_helpers

    access.store_for(hub).grant("owner@example.org", hub.name, "manage_access", actor="t")
    monkeypatch.setitem(chat_helpers.PEOPLE, "owner", AuthUser(id="u_owner", email="owner@example.org", name="Owner",
                                                               role="admin", method="password"))
    as_people(monkeypatch)
    OWNER = who("owner")
    from hubzoid import backup, memories

    with TestClient(build_app()) as client:
        ana = who("ana")
        cid, b = new_conv(client, ana)
        sent = send(client, cid, "Our supplier is Rao Boxes.", b, ana)
        wait_run(client, sent["run_id"], ana)
        memories.save(hub, "u_ana", "ana@example.org", "I work in packaging.", origin="chat")
        service.record(hub, "correction", account_id="u_ana", email="ana@example.org", conversation_id=cid,
                       message_id=sent["assistant_message_id"], note="no")
        arch = tmp_path / "before.tar.gz"
        backup.backup(hub, arch, wait=5, settle=0)

        r = client.post("/api/review/erase", headers=ana, json={"email": "ana@example.org"})
        assert r.status_code == 403
        pr = client.post("/api/review/erase", headers=OWNER, json={"email": "ana@example.org"})
        assert pr.status_code == 200, pr.text
        p = pr.json()["preview"]
        assert p["goes"]["chats"] == 1 and p["goes"]["memories"] == 1 and p["goes"]["signals"] == 1
        bad = client.post("/api/review/erase", headers=OWNER, json={"email": "ana@example.org", "confirm": "yes"})
        assert bad.status_code == 400 and bad.json()["detail"]["code"] == "confirm_required"
        done = client.post("/api/review/erase", headers=OWNER,
                           json={"email": "ana@example.org", "confirm": p["confirm"]}).json()
        assert done["erased"]["memories"] == 1
        assert memories.list_(hub, "u_ana") == []
        assert client.get(f"/api/conversations/{cid}", headers=ana).status_code == 404
        hist = client.get("/api/learnings/history", headers=OWNER).json()["items"]
        assert any(h["action"] == "person_erased" for h in hist)
    ledger = erase.read_ledger(erase.ledger_path(hub))
    assert [e["email"] for e in ledger] == ["ana@example.org"] and "text" not in json.dumps(ledger)

    from hubzoid import db

    def fresh():   # a restore is followed by a restart: no pooled connection to the old file
        for e in list(db._engines.values()):
            e.dispose()

    fresh()
    backup.restore(arch)
    fresh()
    # The older database brought Ana's data back; the newer erasure list stayed.
    assert erase.read_ledger(erase.ledger_path(hub))
    assert memories.list_(hub, "u_ana")
    assert erase.apply_ledger(hub) == 1
    assert memories.list_(hub, "u_ana") == []
    assert erase.apply_ledger(hub) == 0


def test_a_correction_turn_still_counts_as_own_words():
    """The correction and offer tools only record what the person said, so the
    owner's offer can still say Add. A web page or other outside tool can't."""
    from hubzoid import _request_ctx
    from hubzoid.learnings.tools import _outside_this_turn

    slot = _request_ctx.SessionSlot()
    with _request_ctx.native_session_scope(slot):
        slot.tools_used += ["read_knowledge", "note_correction", "offer_to_keep"]
        assert _outside_this_turn() is False
        slot.tools_used.append("web_fetch")
        assert _outside_this_turn() is True


def test_line_states_show_what_is_true_now(tmp_path):
    """Lines read again when a chat reopens: an undone note and a removed
    correction say so, and only the person's own rows come back."""
    from hubzoid import memories
    from hubzoid.signals import service

    hub = tmp_path / "hub"
    hub.mkdir()
    (hub / "hubzoid.yaml").write_text("name: hub\n")
    m = memories.save(hub, "u_ana", "ana@example.org", "Prefers tables.", origin="chat")
    memories.delete(hub, "u_ana", "ana@example.org", m["id"])
    other = memories.save(hub, "u_ben", "ben@example.org", "Likes tea.", origin="chat")
    out = service.line_states(hub, account_id="u_ana", email="ana@example.org",
                              memory_ids=[m["id"], other["id"]], signal_ids=[], offer_ids=[])
    assert out["memories"] == {m["id"]: "deleted"}
