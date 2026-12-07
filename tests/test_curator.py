"""Tests for #3: the curator `remember` tool + disk-live knowledge reads.

Covers:
  * tools/curator.py   — remember goes through hub changes (tests/test_hub_changes.py)
  * tools/knowledge.py — read_knowledge / list_knowledge re-scan disk each call
  * access gating      — the curator tool is denied to anonymous / non-group
                         callers and allowed to the `curator` group
  * factory wiring     — _add_curator_tool guards it and lets a hub tool win
"""
from __future__ import annotations

import pytest

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path

from agents import function_tool
from agents.tool_context import ToolContext

from hubzoid import access
from hubzoid.access import Identity, identity_scope
from hubzoid.tools import curator as curator_mod
from hubzoid.tools import knowledge as knowledge_mod


def _invoke(tool, **kwargs) -> str:
    args = json.dumps(kwargs)
    ctx = ToolContext(context=None, tool_name=tool.name,
                      tool_call_id="test", tool_arguments=args)
    return asyncio.run(tool.on_invoke_tool(ctx, args))


@dataclass
class _Ctx:
    hub_dir: Path
    knowledge: list = field(default_factory=list)


def _remember(hub: Path, name: str = "remember"):
    from hubzoid.learnings import tools as learning_tools

    return {t.name: t for t in learning_tools.make(hub)}[name]


def test_knowledge_loader_isolates_bad_file(tmp_path):
    kdir = tmp_path / "knowledge"
    kdir.mkdir()
    (kdir / "good.md").write_text("---\nname: good\n---\n\nfine\n")
    (kdir / "bad.md").write_text("---\ndescription: broken: yaml: here\n---\n\nx\n")
    from hubzoid.loaders import knowledge as kloader
    docs = {d.name: d for d in kloader.load_all(tmp_path)}
    assert "good" in docs                       # good doc survives the bad one


# ---------------------------------------------------------------------------
# read_knowledge / list_knowledge are disk-live
# ---------------------------------------------------------------------------
def test_read_knowledge_is_disk_live(tmp_path):
    ctx = _Ctx(hub_dir=tmp_path, knowledge=[])   # snapshot is EMPTY
    tools = {t.name: t for t in knowledge_mod.make(ctx)}
    # A file written after build is still found (no rebuild).
    kdir = tmp_path / "knowledge"
    kdir.mkdir()
    (kdir / "fresh.md").write_text("---\nname: fresh\n---\n\nlive body\n")
    assert "fresh" in _invoke(tools["list_knowledge"])
    assert _invoke(tools["read_knowledge"], name="fresh").strip() == "live body"


def test_remember_then_read_knowledge_sees_it(tmp_path):
    """remember is the old name of save_learning: a learning waits for review,
    then the next read uses it (the combined view), before any file is written."""
    ctx = _Ctx(hub_dir=tmp_path, knowledge=[])
    ktools = {t.name: t for t in knowledge_mod.make(ctx)}
    access.store_for(tmp_path).grant("u", tmp_path.name, "manage_access", actor="t")
    with identity_scope(Identity.make("u", [], surface="owui")):
        out = json.loads(_invoke(_remember(tmp_path), topic="new fact", text="the sky is blue"))
    assert out["learning"]["status"] == "pending"
    assert "learned/new-fact" not in _invoke(ktools["list_knowledge"])
    from hubzoid.learnings import service as ls

    ls.decide(tmp_path, out["learning"]["id"], actor="u", decision="approve")
    assert "learned/new-fact" in _invoke(ktools["list_knowledge"])
    assert _invoke(ktools["read_knowledge"], name="learned/new-fact").strip() == "the sky is blue"
    assert not (tmp_path / "knowledge" / "_learned").exists()     # in the database until published


def test_remember_description_requires_explicit_user_request(tmp_path):
    desc = _remember(tmp_path, "save_learning").description
    assert "ONLY when a person explicitly asks" in desc and "save_memory" in desc
    assert "ONLY when" in _remember(tmp_path).description


# ---------------------------------------------------------------------------
# who may suggest
# ---------------------------------------------------------------------------
def test_people_given_suggest_learnings_may_suggest_nobody_else(tmp_path):
    tool = _remember(tmp_path)
    assert "nobody is signed in" in _invoke(tool, topic="t", text="c")
    with identity_scope(Identity.make("u", ["curator"], surface="owui")):
        assert "Nothing saved" in _invoke(tool, topic="t", text="c")           # no access to the agent
    gs = access.store_for(tmp_path)
    gs.grant("u", tmp_path.name, "use_hub", actor="t")
    gs.grant("u", tmp_path.name, "curator", actor="t")
    with identity_scope(Identity.make("u", [], surface="slack")):
        assert "Nothing saved" in _invoke(tool, topic="t", text="c")           # curator alone no longer suggests
    gs.grant("u", tmp_path.name, "suggest_learnings", actor="t")
    with identity_scope(Identity.make("u", [], surface="slack")):
        out = json.loads(_invoke(tool, topic="t", text="c"))
    assert out["learning"]["status"] == "pending"                              # also from Slack


def test_factory_adds_learning_tools_shown_only_to_people_who_may_suggest(tmp_path):
    from hubzoid.factory import _add_curator_tool

    reg: dict = {}
    _add_curator_tool(_Ctx(hub_dir=tmp_path), reg, access)
    assert {"remember", "save_learning", "search_learnings", "change_learning", "save_memory"} <= set(reg)
    assert reg["remember"].is_enabled(None, None) is False              # anonymous
    access.store_for(tmp_path).grant("boss", tmp_path.name, "manage_access", actor="t")
    with identity_scope(Identity.make("boss", [], surface="owui")):
        assert reg["remember"].is_enabled(None, None) is True
    with identity_scope(Identity.make("nobody", [], surface="owui")):
        assert reg["remember"].is_enabled(None, None) is False
    from hubzoid.learnings import settings as sw

    sw.set_(tmp_path, "learnings", False, actor="boss", via="test")
    with identity_scope(Identity.make("boss", [], surface="owui")):
        assert reg["save_learning"].is_enabled(None, None) is False     # the switch hides it

    @function_tool
    def remember(topic: str) -> str:
        """hub's own"""
        return "hub-remember"

    reg2 = {"remember": remember}
    _add_curator_tool(_Ctx(hub_dir=tmp_path), reg2, access)
    assert reg2["remember"] is remember                                  # hub wins


@pytest.fixture(autouse=True)
def _in_app_editing_on(monkeypatch):
    """These tests change agent files from the browser: Beta, off by default
    (hubzoid.editing). The switch is on for them."""
    monkeypatch.setenv("HUBZOID_IN_APP_EDITING", "true")


def test_a_teammate_without_suggest_learnings_still_gets_personal_offers(tmp_path):
    """offer_to_keep serves "keep this for me" too: shown to anyone signed in.
    A team offer is refused by offers.make without Suggest learnings."""
    from hubzoid.factory import _add_curator_tool
    from hubzoid.signals import offers

    reg: dict = {}
    _add_curator_tool(_Ctx(hub_dir=tmp_path), reg, access)
    access.store_for(tmp_path).grant("ana", tmp_path.name, "use_hub", actor="t")
    with identity_scope(Identity.make("ana", [], surface="owui")):
        assert reg["offer_to_keep"].is_enabled(None, None) is True
        assert reg["save_learning"].is_enabled(None, None) is False
    with pytest.raises(offers.OfferError) as e:
        offers.make(tmp_path, account_id="a1", email="ana", conversation_id=None, message_id=None,
                    target="everyone", text="Basic costs 5,000.", moment="correction")
    assert e.value.status == 403
