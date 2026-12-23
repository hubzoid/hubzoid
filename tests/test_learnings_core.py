"""Learnings: the combined view, suggest and review rules, the six switches,
the activity log and the publisher on a real Git remote."""
from __future__ import annotations

import subprocess

import pytest

from hubzoid.learnings import log as activity, publisher, service as ls, settings as sw, view
from tests.chat_helpers import make_hub

OWNER, ANA, BEN, REV = "owner@example.org", "ana@example.org", "ben@example.org", "rev@example.org"
PRICE = "Orders over 5,000 need one check."


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("HUBZOID_LEARNINGS_PUBLISH_SYNC", "1")
    hub = make_hub(tmp_path, monkeypatch)
    (hub / "knowledge").mkdir(exist_ok=True)
    (hub / "knowledge" / "pricing.md").write_text(f"---\nname: pricing\ndescription: Prices\n---\n\n# Pricing\n\n{PRICE}\n")
    (hub / "skills" / "refunds").mkdir(parents=True, exist_ok=True)
    (hub / "skills" / "refunds" / "SKILL.md").write_text(
        "---\nname: refunds\ndescription: Refund steps\n---\n\n1. Check the order.\n2. Refund in 5 days.\n")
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


def _suggest(hub, **kw):
    args = dict(actor=ANA, via="chat", path="knowledge/pricing.md", kind="correct", title="Second check",
                find_text=PRICE, new_text="Orders over 5,000 need a second check.", origin="own_words")
    args.update(kw)
    return ls.suggest(hub, **args)


# -- view --------------------------------------------------------------------------------------
def test_view_states_for_each_kind():
    it = lambda i, k, f=None, n=None: view.Item(i, "k.md", k, f, n, 1)  # noqa: E731
    out, st = view.apply("A rule.\nB rule.\n", [it(1, "correct", "A rule.", "A2 rule."), it(2, "remove", "B rule."),
                                                 it(3, "add", None, "C rule.")])
    assert out == "A2 rule.\n\nC rule.\n" and set(st.values()) == {view.LIVE}
    _, st = view.apply("A2 rule.\n\nC rule.\n", [it(1, "correct", "A rule.", "A2 rule."), it(2, "remove", "B rule."),
                                                  it(3, "add", None, "C rule.")])
    assert set(st.values()) == {view.PUBLISHED}
    _, st = view.apply("Something else.", [it(1, "correct", "A rule.", "A2 rule.")])
    assert st[1] == view.NEEDS_REVIEW
    _, st = view.apply("x x", [it(1, "correct", "x", "y")])
    assert st[1] == view.NEEDS_REVIEW            # appears twice: never guessed


def test_view_chain_is_superseded_not_needs_review():
    a = view.Item(1, "k.md", "correct", "4pm", "5pm", 1)
    b = view.Item(2, "k.md", "correct", "5pm", "6pm", 1)
    _, st = view.apply("Closes at 6pm.", [a, b])
    assert st == {1: view.SUPERSEDED, 2: view.PUBLISHED}
    add = view.Item(3, "k.md", "add", None, "South closes at 4pm Fridays.", 1)
    fix = view.Item(4, "k.md", "correct", "4pm Fridays", "5pm Fridays", 1)
    out, st = view.apply("# Notes\n\nSouth closes at 5pm Fridays.\n", [add, fix])
    assert out.count("South closes") == 1 and st[3] == view.SUPERSEDED


def test_frontmatter_is_never_touched():
    raw = "---\nname: a\nmodel: x\n---\n\nmodel: x is mentioned here.\n"
    out, st = view.full_file(raw, [view.Item(1, "a.md", "correct", "model: x is", "model: y is", 1)])
    assert out.startswith("---\nname: a\nmodel: x\n---") and "model: y is mentioned" in out


# -- suggest and review ------------------------------------------------------------------------
def test_suggest_then_approve_applies_on_next_read_through_the_loaders(hub):
    ch = _suggest(hub)
    assert ch["status"] == "pending"
    from hubzoid.loaders import knowledge as kl

    assert PRICE in {d.name: d for d in kl.load_all(hub)}["pricing"].body
    done = ls.decide(hub, ch["id"], actor=REV, decision="approve", revision=1, digest=ch["digest"])
    assert done["status"] == "approved"
    body = {d.name: d for d in kl.load_all(hub)}["pricing"].body
    assert "second check" in body and PRICE not in body
    assert PRICE in (hub / "knowledge" / "pricing.md").read_text()      # the file is not touched by approval
    kinds = [e["action"] for e in activity.history(hub, kind="learning")]
    assert kinds[:2] == ["approved", "suggested"]


def test_skill_learning_needs_a_manager(hub):
    ch = _suggest(hub, path="skills/refunds/SKILL.md", find_text="2. Refund in 5 days.",
                  new_text="2. Refund in 3 days.", title="Faster refunds")
    assert ch["level"] == "manager"
    with pytest.raises(ls.LearningError) as nope:
        ls.decide(hub, ch["id"], actor=REV, decision="approve")
    assert nope.value.code == "permission_denied"
    assert any(e["refused"] for e in activity.history(hub))
    ls.decide(hub, ch["id"], actor=OWNER, decision="approve")
    from hubzoid.loaders import skills as sl

    assert "Refund in 3 days" in {s.spec.name: s for s in sl.load_hub(hub)}["refunds"].body


def test_api_key_cannot_decide_and_digest_must_match(hub):
    ch = _suggest(hub)
    with pytest.raises(ls.LearningError) as key:
        ls.decide(hub, ch["id"], actor=OWNER, decision="approve", human=False)
    assert key.value.code == "human_action_required"
    with pytest.raises(ls.LearningError) as dg:
        ls.decide(hub, ch["id"], actor=OWNER, decision="approve", digest="sha256:nope")
    assert dg.value.code == "digest_mismatch"


@pytest.mark.parametrize("kw,code", [
    (dict(present=False), "unattended"),
    (dict(path="hitl.yaml"), "locked_path"),
    (dict(path="tools_local/x.md"), "locked_path"),
    (dict(path="knowledge/../AGENTS.md"), "invalid_path"),
    (dict(new_text="Use key sk-ant-abcdefghijklmnopqrstuvwxyz123"), "secret_in_text"),
    (dict(new_text="Hidden\u200b text"), "invisible_characters"),
    (dict(find_text="Not in the file."), "passage_not_found"),
    (dict(new_text="---\nmodel: x"), "frontmatter"),
])
def test_refusals(hub, kw, code):
    with pytest.raises(ls.LearningError) as exc:
        _suggest(hub, **kw)
    assert exc.value.code == code


def test_link_to_another_file_is_refused(hub):
    (hub / "knowledge" / "sneaky.md").symlink_to(hub / "AGENTS.md")
    with pytest.raises(ls.LearningError) as exc:
        _suggest(hub, path="knowledge/sneaky.md", kind="add", find_text=None, new_text="x")
    assert exc.value.code in ("linked_path", "invalid_path")


def test_a_note_is_read_once_until_it_changes_however_many_learnings_name_it(hub):
    """Listing learnings shows each one's state from its file: the file is
    read again only when it changes, and a change shows at once."""
    from tests.api_budget import Meter

    for i in range(6):
        ch = _suggest(hub, kind="add", find_text=None, new_text=f"Rule {i} applies.", title=f"Rule {i}")
        ls.decide(hub, ch["id"], actor=REV, decision="approve", revision=1, digest=ch["digest"])
    items = ls.list_(hub)
    path = str(hub / "knowledge" / "pricing.md")
    with Meter() as m:
        m.start()
        first = [ls.public(hub, c, viewer=REV, full=False)["files"] for c in items]
        assert m.stop()[1] <= 2          # the read wall's look at the file, and the file
        m.start()
        assert [ls.public(hub, c, viewer=REV, full=False)["files"] for c in items] == first
        assert m.stop()[1] == 0
    assert set(first) != {"in_files"}
    text = open(path).read()
    with open(path, "w") as fh:
        fh.write(text + "".join(f"\nRule {i} applies.\n" for i in range(6)))
    assert {ls.public(hub, c, viewer=REV, full=False)["files"] for c in items} == {"in_files"}
    # A note that becomes a link into restricted/ is refused, never served from before.
    (hub / "restricted").mkdir(exist_ok=True)
    (hub / "restricted" / "secret.md").write_text(text)
    (hub / "knowledge" / "pricing.md").unlink()
    (hub / "knowledge" / "pricing.md").symlink_to(hub / "restricted" / "secret.md")
    assert ls.file_body(hub, "knowledge/pricing.md") is None


def test_personal_data_is_flagged_and_off_switch_refuses(hub):
    ch = _suggest(hub, kind="add", find_text=None, new_text="Call the desk on +44 20 7946 0958.", title="Desk")
    assert any(f["kind"] == "personal_data" for f in ch["flags"])
    sw.set_(hub, "learnings", False, actor=OWNER, via="test")
    with pytest.raises(ls.LearningError) as off:
        _suggest(hub, kind="add", find_text=None, new_text="Another rule.", title="x")
    assert off.value.code == "learnings_off"


def test_joining_matching_suggestions(hub):
    a = _suggest(hub)
    b = _suggest(hub, actor=OWNER)
    assert b["id"] == a["id"] and b.get("joined")


def test_new_topic_note_is_virtual_until_published(hub):
    ch = _suggest(hub, path="knowledge/_learned/warehouse.md", kind="add", find_text=None,
                  new_text="The South warehouse closes at 4pm on Fridays.", title="Warehouse hours")
    ls.decide(hub, ch["id"], actor=REV, decision="approve")
    from hubzoid.loaders import knowledge as kl

    docs = {d.name: d for d in kl.load_all(hub)}
    assert "4pm on Fridays" in docs["learned/warehouse"].body


def test_edit_and_retire_of_an_approved_learning(hub):
    ch = _suggest(hub)
    ls.decide(hub, ch["id"], actor=REV, decision="approve")
    ed = ls.change(hub, ch["id"], actor=ANA, action="edit", new_text="Orders over 5,000 need two checks.")
    assert ed["status"] == "pending" and ed["undoes"] == ch["id"]
    # HUB-216: rows show a tag for the kind of change, not a "Edit: " text prefix
    shown = ls.public(hub, ed, full=False)
    assert (shown["title"], shown["change"], shown["label"]) == ("Edit: Second check", "edit", "Second check")
    ls.decide(hub, ed["id"], actor=REV, decision="approve")
    cur = ls.get(hub, ch["id"])
    assert cur["revision"] == 2 and "two checks" in cur["new_text"]
    assert [r["revision"] for r in ls.revisions(hub, ch["id"])] == [1, 2]
    rt = ls.change(hub, ch["id"], actor=ANA, action="retire")
    assert ls.public(hub, rt, full=False)["change"] == "retire"
    ls.decide(hub, rt["id"], actor=REV, decision="approve")
    assert ls.get(hub, ch["id"])["status"] == "retired"
    from hubzoid.loaders import knowledge as kl

    assert PRICE in {d.name: d for d in kl.load_all(hub)}["pricing"].body


def test_long_titles_are_cut_at_a_word():
    from hubzoid.learnings import checks

    cut = checks.clip("Orders over five thousand need a second check by finance", 30)
    assert cut == "Orders over five thousand…" and len(cut) <= 30
    assert checks.clip("short", 30) == "short"
    assert checks.change_of("Retire: Edit: Prices") == ("retire", "Prices")


def test_titles_are_short_plain_headlines():
    """HUB-216: a learning saved without a title takes the first heading or
    line of its text, and an older title that is the start of the text is
    shown made again from it. Nothing stored changes."""
    from hubzoid.learnings import checks

    text = ("Some context first.\n\n## Reporting a price: 0 is not the same as not set\n\n"
            "The `price` field on an **event.inventory** reads 0.0 when nobody filled it in.")
    assert checks.title_from(text) == "Reporting a price: 0 is not the same as not set"
    assert checks.title_from("- **Use** [the form](https://x.example) for refunds\nmore") == "Use the form for refunds"
    long = checks.title_from("word " * 40)
    assert len(long) <= checks.SHORT_TITLE and long.endswith("word…")
    old = checks.clip("## Reporting a price: 0 is not the same as not set\nThe `price` field reads 0.0.")
    assert checks.display_title(old, "## Reporting a price: 0 is not the same as not set\nThe `price` field reads 0.0.") \
        == "Reporting a price: 0 is not the same as not set"
    assert checks.display_title("Second check for **big** orders") == "Second check for big orders"
    # Never half a word, even with no space where the cut falls; markdown fully gone; never empty.
    ident = "Use the " + "very_long_identifier_" + "a" * 70 + " for exports"
    assert checks.title_from(ident).rstrip("…").split()[-1] in ident.split()
    assert checks.title_from("Use " + "x" * 120) == "Use " + "x" * 120
    assert checks.title_from("## Pricing ##") == "Pricing"
    assert checks.title_from("See [the form][refunds] now") == "See the form now"
    assert checks.title_from("Use [the form](https://x.example/a_(b)) here") == "Use the form here"
    assert checks.display_title("**", "## Refunds\n\nWithin 7 days.") == "Refunds"
    assert checks.display_title("**") == "Learning"


def test_old_raw_title_is_shown_clean(hub):
    text = "## Pricing rule\n\nOrders over 5,000 need a second check by finance."
    ch = _suggest(hub, kind="add", title=text[:300], find_text=None, new_text=text)
    shown = ls.public(hub, ch, full=False)
    assert shown["title"].startswith("## Pricing rule") and shown["label"] == "Pricing rule"


def test_expiry_after_the_limit(hub, monkeypatch):
    ch = _suggest(hub)
    import hubzoid.learnings.service as mod

    monkeypatch.setattr(mod, "now", lambda: ch["created_at"] + 31 * 86400)
    assert [x["id"] for x in ls.expire(hub)] == [ch["id"]]
    assert ls.get(hub, ch["id"])["status"] == "expired"


# -- switches ----------------------------------------------------------------------------------
def test_switch_defaults_and_log(hub):
    assert sw.get_all(hub) == {"memory": True, "learnings": True, "offers": True, "signals": True,
                               "publishing": True, "dreaming": False}
    sw.set_(hub, "dreaming", True, actor=OWNER, via="api")
    ev = activity.history(hub, kind="setting")[0]
    assert ev["target"] == "dreaming" and ev["detail"] == {"before": False, "after": True}
    with pytest.raises(sw.SettingsError):
        sw.set_(hub, "nope", True, actor=OWNER, via="api")


def test_limits_come_from_the_deployment_file_with_a_per_hub_override(tmp_path):
    """GitHub #201: in a deployment of several hubs the learning block lives in the
    deployment folder's hubzoid.yaml, and learning.hubs changes it for one hub."""
    for name in ("hub-a", "hub-b"):
        (tmp_path / "team" / name).mkdir(parents=True)
        (tmp_path / "team" / name / "AGENTS.md").write_text(f"---\nname: {name}\n---\nbody")
    (tmp_path / "hubzoid.yaml").write_text(
        "version: 1\nhubs: [team/hub-a, team/hub-b]\nlearning:\n  dreaming: {schedule: daily, max_chats: 50}\n"
        "  hubs:\n    team/hub-a:\n      locked: [knowledge/legal]\n      dreaming: {min_people: 3}\n")
    a, b = sw.limits(tmp_path / "team" / "hub-a"), sw.limits(tmp_path / "team" / "hub-b")
    assert (a.dreaming_schedule, a.max_chats, a.min_people, a.locked) == ("daily", 50, 3, ["knowledge/legal"])
    assert (b.dreaming_schedule, b.max_chats, b.min_people, b.locked) == ("daily", 50, 1, [])
    from hubzoid import deployfile

    deployfile.load(tmp_path / "hubzoid.yaml")   # the new shape is a valid deployment file
    (tmp_path / "hubzoid.yaml").write_text("version: 1\nhubs: [team/hub-a]\nlearning:\n  hubs:\n    team/nope: {}\n")
    with pytest.raises(deployfile.DeployFileError, match="not one of the hubs"):
        deployfile.load(tmp_path / "hubzoid.yaml")


def test_log_export_keeps_spreadsheet_formulas_inert(hub):
    import csv
    import io

    activity.record(hub, actor="=HYPERLINK(\"http://x\")", via="api", action="suggest", kind="learning",
                    target="+cmd|' /C calc'!A0", detail={"note": "@SUM(1)"})
    rows = list(csv.reader(io.StringIO(activity.export_csv(hub))))
    last = dict(zip(rows[0], rows[-1]))
    assert last["actor"].startswith("'=") and last["target"].startswith("'+")
    assert last["action"] == "suggest" and last["via"] == "api"


def test_what_people_do_with_their_own_memory_is_not_in_the_history(hub):
    activity.record(hub, actor="ana@example.org", via="chat", action="memory_saved", kind="memory", target=7)
    activity.record(hub, actor="rev@example.org", via="app", action="approved", kind="learning", target=1)
    assert [r["action"] for r in activity.history(hub)] == ["approved"]
    assert activity.history(hub, kind="memory") == []
    assert "memory_saved" not in activity.export_csv(hub) and "approved" in activity.export_csv(hub)


# -- publisher ---------------------------------------------------------------------------------
@pytest.fixture
def remote(hub, tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    _git(hub, "init", "-q", "-b", "main")
    _git(hub, "add", "-A")
    _git(hub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "start")
    _git(hub, "remote", "add", "origin", str(bare))
    _git(hub, "push", "-q", "-u", "origin", "main")
    return bare


@pytest.mark.slow
def test_publish_pushes_one_commit_by_hubzoid_and_fast_forwards(hub, remote, tmp_path):
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    (other / "README2.md").write_text("Another commit landed.\n")
    _git(other, "add", "-A")
    _git(other, "-c", "user.name=o", "-c", "user.email=o@o", "commit", "-qm", "other")
    _git(other, "push", "-q")
    ch = _suggest(hub)
    ls.decide(hub, ch["id"], actor=REV, decision="approve")     # queues and (sync) publishes
    last = publisher.last_finished(hub)
    assert last["state"] == "pushed", last
    log = subprocess.run(["git", "--git-dir", str(remote), "log", "-1", "--format=%an|%B"], capture_output=True,
                         text=True).stdout
    assert log.startswith("Hubzoid|Hubzoid: publish 1 approved learning") and ANA not in log and REV not in log
    files = subprocess.run(["git", "--git-dir", str(remote), "show", "--name-only", "--format=", "HEAD"],
                           capture_output=True, text=True).stdout.split()
    assert files == ["knowledge/pricing.md"]
    assert "second check" in (hub / "knowledge" / "pricing.md").read_text()      # fast-forwarded
    assert (hub / "README2.md").exists()
    assert ls.status_line(hub, ls.get(hub, ch["id"]))["files"] == "in_files"


@pytest.mark.slow
def test_no_repository_keeps_learnings_in_the_agent_without_a_blocked_attempt(hub):
    ch = _suggest(hub)
    ls.decide(hub, ch["id"], actor=REV, decision="approve")
    # Nowhere to save to is a choice, not a problem: nothing is attempted or Blocked.
    assert publisher.last_finished(hub) is None
    assert publisher.blocked(hub) is False
    assert ls.status_line(hub, ls.get(hub, ch["id"]))["files"] == "kept"
    st = publisher.status(hub)
    assert st["kept"] is True and st["stuck"] is False and st["mode"] == "none"
    # Asked for by hand, the attempt says why.
    assert publisher.run_now(hub, actor=REV)["state"] == "blocked"
    assert ls.status_line(hub, ls.get(hub, ch["id"]))["files"] == "kept"
    from hubzoid.loaders import knowledge as kl

    assert "second check" in {d.name: d for d in kl.load_all(hub)}["pricing"].body


@pytest.mark.slow
def test_publish_local_commit_with_no_remote(hub):
    _git(hub, "init", "-q", "-b", "main")
    _git(hub, "add", "-A")
    _git(hub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "start")
    ch = _suggest(hub)
    ls.decide(hub, ch["id"], actor=REV, decision="approve")
    assert publisher.last_finished(hub)["state"] == "committed"
    assert _git(hub, "log", "-1", "--format=%an").strip() == "Hubzoid"
    assert "second check" in (hub / "knowledge" / "pricing.md").read_text()


@pytest.mark.slow
def test_scheduled_task_writes_old_text_back_learning_goes_to_review_not_rewritten(hub, remote):
    ch = _suggest(hub)
    ls.decide(hub, ch["id"], actor=REV, decision="approve")
    p = hub / "knowledge" / "pricing.md"
    p.write_text(p.read_text().replace("need a second check.", "are reviewed weekly."))
    _git(hub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "task")
    _git(hub, "push", "-q")
    view.invalidate(hub)
    assert ls.status_line(hub, ls.get(hub, ch["id"]))["files"] == "needs_review"
    out = publisher.run_now(hub, actor=OWNER)
    assert out["state"] == "nothing" and "needs review" in (out["problem"] or "")


@pytest.mark.slow
def test_publish_branch_for_a_protected_main(hub, remote):
    (hub / "hubzoid.yaml").write_text("learning:\n  publish_branch: hubzoid-learnings\n")
    _git(hub, "add", "-A")
    _git(hub, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "settings")
    _git(hub, "push", "-q")
    ch = _suggest(hub)
    ls.decide(hub, ch["id"], actor=REV, decision="approve")
    assert publisher.last_finished(hub)["state"] == "pushed"
    show = subprocess.run(["git", "--git-dir", str(remote), "show", "hubzoid-learnings:knowledge/pricing.md"],
                          capture_output=True, text=True).stdout
    assert "second check" in show
    main = subprocess.run(["git", "--git-dir", str(remote), "show", "main:knowledge/pricing.md"],
                          capture_output=True, text=True).stdout
    assert PRICE in main
    ch2 = _suggest(hub, kind="add", find_text=None, new_text="Refunds over 1,000 need a note.", title="Refund note")
    ls.decide(hub, ch2["id"], actor=REV, decision="approve")
    assert publisher.last_finished(hub)["state"] == "pushed"     # no force: a merge on the old tip


@pytest.mark.slow
def test_token_never_on_command_line(hub, remote, monkeypatch):
    monkeypatch.setenv("HUBZOID_LEARNINGS_TOKEN", "tok-should-not-leak-123")
    seen = []
    real = subprocess.run

    def spy(args, *a, **k):
        seen.append(" ".join(map(str, args)))
        return real(args, *a, **k)

    monkeypatch.setattr(publisher.subprocess, "run", spy)
    ch = _suggest(hub)
    ls.decide(hub, ch["id"], actor=REV, decision="approve")
    assert seen and not any("tok-should-not-leak" in s for s in seen)
    assert "tok-should-not-leak" not in str(publisher.attempts(hub))


# -- hub changes through the publisher --------------------------------------------------------
NEW_SKILL = "---\nname: returns\ndescription: Returns steps\n---\n\n1. Ask for the order number.\n"


def _propose_skill(hub):
    from hubzoid.hub_changes import service as hc

    return hc.propose(hub, title="Add a returns skill", edits=[{"path": "skills/returns/SKILL.md",
                                                                "content": NEW_SKILL}],
                      actor=OWNER, via="chat", reason="Asked in chat", present=False)


@pytest.mark.slow
def test_approved_hub_change_is_queued_and_pushed_by_the_publisher(hub, remote):
    from hubzoid.hub_changes import service as hc

    ch = _propose_skill(hub)
    assert ch["status"] == "pending"
    out = hc.decide(hub, ch["id"], actor=OWNER, decision="approve")
    assert out["status"] in ("queued", "applied")
    done = hc.get(hub, ch["id"])
    assert done["status"] == "applied" and done["publish_state"] == "pushed" and done["commit_sha"]
    log = subprocess.run(["git", "--git-dir", str(remote), "log", "-1", "--format=%an|%B"], capture_output=True,
                         text=True).stdout
    assert log.startswith("Hubzoid|Hubzoid: publish 1 approved hub change") and f"Hubzoid-Hub-change: {ch['id']}@" in log
    assert (hub / "skills" / "returns" / "SKILL.md").read_text() == NEW_SKILL    # fast-forwarded

    # Undo of a created file removes it, through its own reviewed change.
    undo = hc.undo(hub, ch["id"], actor=OWNER)
    assert undo["status"] == "pending" and "/dev/null" in hc.diff(hc.get(hub, undo["id"]))
    hc.decide(hub, undo["id"], actor=OWNER, decision="approve")
    assert hc.get(hub, undo["id"])["status"] == "applied"
    assert not (hub / "skills" / "returns" / "SKILL.md").exists()
    files = subprocess.run(["git", "--git-dir", str(remote), "show", "--name-status", "--format=", "HEAD"],
                           capture_output=True, text=True).stdout
    assert files.strip() == "D\tskills/returns/SKILL.md"


@pytest.mark.slow
def test_cancel_before_publish_writes_nothing(hub, remote, monkeypatch):
    from hubzoid.hub_changes import service as hc

    monkeypatch.setattr(publisher, "queue", lambda *a, **k: None)   # hold the publisher
    ch = _propose_skill(hub)
    assert hc.decide(hub, ch["id"], actor=OWNER, decision="approve")["status"] == "queued"
    assert not (hub / "skills" / "returns").exists()
    with pytest.raises(hc.ChangeError):
        hc.cancel(hub, ch["id"], actor=ANA)                          # not a manager
    assert hc.cancel(hub, ch["id"], actor=OWNER)["status"] == "cancelled"
    monkeypatch.undo()
    monkeypatch.setenv("HUBZOID_LEARNINGS_PUBLISH_SYNC", "1")
    publisher.run_now(hub, actor=OWNER)
    assert not (hub / "skills" / "returns").exists()
    assert "returns" not in subprocess.run(["git", "--git-dir", str(remote), "log", "--all", "--name-only",
                                            "--format="], capture_output=True, text=True).stdout


@pytest.mark.slow
def test_hub_change_without_a_repository_is_written_here_as_before(hub):
    from hubzoid.hub_changes import service as hc

    ch = _propose_skill(hub)
    out = hc.decide(hub, ch["id"], actor=OWNER, decision="approve")
    assert out["status"] == "applied"
    assert (hub / "skills" / "returns" / "SKILL.md").read_text() == NEW_SKILL


def test_read_file_notice_and_mcp_instructions_follow_learnings(hub):
    from hubzoid import mcp_server
    from hubzoid.tools import files

    ch = _suggest(hub)
    ls.decide(hub, ch["id"], actor=REV, decision="approve")
    note = files._learnings_notice(hub, hub / "knowledge" / "pricing.md",
                                   (hub / "knowledge" / "pricing.md").read_text())
    assert f"#{ch['id']}" in note and "not written into it yet" in note
    assert files._learnings_notice(hub, hub / "skills" / "refunds" / "SKILL.md", "x") == ""

    mcp, _n = mcp_server.build_server(hub)
    before = mcp.instructions
    rule = (hub / "AGENTS.md").read_text().strip().splitlines()[-1]
    m = ls.suggest(hub, actor=OWNER, via="chat", path="AGENTS.md", kind="add", title="Tone",
                   new_text="Always answer in British English.", origin="own_words")
    ls.decide(hub, m["id"], actor=OWNER, decision="approve")
    view.invalidate(hub)
    assert "British English" in mcp.instructions and "British English" not in (before or "")
    assert rule


def test_a_note_is_found_by_its_name_folder_or_learning(hub):
    """The suggest form takes a note's name. It finds the note on disk, one an
    approved learning made (not in the files yet), or one in a named folder, and
    refuses a name two notes share, naming their folders, never a path."""
    (hub / "knowledge" / "Sales").mkdir(parents=True, exist_ok=True)
    (hub / "knowledge" / "Sales" / "returns.md").write_text("# Returns\n\nSales returns.\n")
    (hub / "knowledge" / "Ops").mkdir(parents=True, exist_ok=True)
    (hub / "knowledge" / "Ops" / "returns.md").write_text("# Returns\n\nOps returns.\n")
    with pytest.raises(ls.LearningError) as e:
        ls.resolve_note(hub, "Returns")
    assert e.value.code == "ambiguous_note" and ".md" not in str(e.value) and "Ops" in str(e.value)
    assert ls.resolve_note(hub, "Ops/returns") == "knowledge/Ops/returns.md"
    assert ls.resolve_note(hub, "brand new note") == "knowledge/brand-new-note.md"
    assert ls.resolve_note(hub, "knowledge/x.md") == "knowledge/x.md"           # a path stays a path
    from hubzoid.learnings import view as v

    real = v.virtual_files
    try:
        v.virtual_files = lambda _h: {"knowledge/_learned/holidays.md": "x"}
        assert ls.resolve_note(hub, "Holidays") == "knowledge/_learned/holidays.md"
    finally:
        v.virtual_files = real


def test_cleaning_a_title_keeps_what_it_says():
    """Markdown marks go only in pairs; an operator, a file pattern, code or a
    comparison keeps every character, and a made title always fits."""
    from hubzoid.learnings import checks

    for text in ("price * 0.8 * qty", "*.csv and *.txt files", "> 5,000 needs a check", "__init__.py holds it",
                 "2**3 is 8", "arr[0][1] is a cell", "order_line_id is the key"):
        assert checks.title_from(text) == text
    assert checks.title_from("Edit `__init__.py`, not `a*b`") == "Edit __init__.py, not a*b"
    assert checks.title_from("> **Use** *the* _form_ ~~now~~") == "Use the form now"
    assert checks.title_from("***Always*** ask") == "Always ask"
    assert checks.display_title("**Refunds take 7") == "Refunds take 7"     # cut inside bold
    for n in (298, 299, 300, 301):
        assert len(checks.title_from("x" * n + " then more")) <= checks.MAX_TITLE


# -- what a learning does to its file, as a reviewer sees it -------------------------------------
def _signs(hub, lid):
    c = ls.public(hub, ls.get(hub, lid))["changes"]
    return [(r["sign"], r["text"]) for r in c["rows"] if r["sign"] in "+-"], c["file"]


def _approve(hub, ch):
    return ls.decide(hub, ch["id"], actor=REV, decision="approve", revision=ch["revision"], digest=ch["digest"])


def test_stop_is_a_clean_undo_of_a_new_note(hub):
    car = _suggest(hub, path="knowledge/car.md", kind="add", title="Car", find_text=None, new_text="The car is red.")
    assert _signs(hub, car["id"]) == ([("+", "The car is red.")], "new")
    _approve(hub, car)
    assert "The car is red." in view.virtual_files(hub)["knowledge/car.md"]
    stop = ls.change(hub, car["id"], actor=ANA, action="retire")
    assert _signs(hub, stop["id"]) == ([("-", "The car is red.")], "removed")
    _approve(hub, stop)
    assert view.virtual_files(hub) == {} and view.approved_for(hub, "knowledge/car.md") == []
    assert _signs(hub, stop["id"]) == ([("-", "The car is red.")], "removed")       # and after it was approved


def test_an_edit_shows_the_text_in_use_and_a_stop_brings_back_the_old_line(hub):
    new = "Orders over 5,000 need a second check."
    ch = _suggest(hub)
    assert _signs(hub, ch["id"]) == ([("-", PRICE), ("+", new)], "same")
    _approve(hub, ch)
    third = "Orders over 7,000 need a second check."
    ed = ls.change(hub, ch["id"], actor=ANA, action="edit", new_text=third)
    assert _signs(hub, ed["id"])[0] == [("-", new), ("+", third)]     # from the learning in use, not the first text
    _approve(hub, ed)
    assert _signs(hub, ed["id"])[0] == [("-", new), ("+", third)]
    stop = ls.change(hub, ch["id"], actor=ANA, action="retire")
    c = ls.public(hub, stop)["changes"]
    assert [(r["sign"], r["line"], r["text"]) for r in c["rows"]] == [
        (" ", 6, "# Pricing"), (" ", 7, ""), ("-", 8, third), ("+", 8, PRICE)]
    raw = (hub / "knowledge" / "pricing.md").read_text().split("\n")
    assert raw[7] == PRICE and raw[5] == "# Pricing"                    # the file's own line numbers
    _approve(hub, stop)
    assert view.body(hub, hub / "knowledge" / "pricing.md", f"# Pricing\n\n{PRICE}\n") == f"# Pricing\n\n{PRICE}\n"


def test_a_title_never_says_what_an_edit_took_out(hub):
    ch = _suggest(hub, kind="add", title="Quotes are valid for 30 days", find_text=None, new_text="A quote is valid for 30 days.")
    _approve(hub, ch)
    _approve(hub, ls.change(hub, ch["id"], actor=ANA, action="edit", new_text="A quote is valid for 45 days."))
    assert ls.public(hub, ls.get(hub, ch["id"]))["label"] == "A quote is valid for 45 days."
    ch = _suggest(hub, title="Second check")                 # a title the edit doesn't touch stays
    _approve(hub, ch)
    _approve(hub, ls.change(hub, ch["id"], actor=ANA, action="edit", new_text="Orders over 7,000 need a second check."))
    assert ls.public(hub, ls.get(hub, ch["id"]))["label"] == "Second check"


def test_history_keeps_the_lines_of_each_step(hub):
    from hubzoid.learnings import log as activity

    ch = _suggest(hub, kind="add", title="Quotes are valid for 30 days", find_text=None, new_text="A quote is valid for 30 days.")
    _approve(hub, ch)
    _approve(hub, ls.change(hub, ch["id"], actor=ANA, action="edit", new_text="A quote is valid for 45 days."))
    _approve(hub, ls.change(hub, ch["id"], actor=ANA, action="retire"))
    rows = ls.with_lines(hub, activity.history(hub, kind="learning"))[::-1]
    old, new = "A quote is valid for 30 days.", "A quote is valid for 45 days."
    want = [(None, [("+", old)])] * 2 + [("edit", [("-", old), ("+", new)])] * 2 + [("retire", [("-", new)])] * 2
    assert [(r["change"], [(x["sign"], x["text"]) for x in r["lines"]]) for r in rows] == want
    assert rows[1]["title"] == "Quotes are valid for 30 days" and rows[1]["path"] == ch["path"]
    _approve(hub, _suggest(hub))      # one that replaces a passage of the file
    assert [x["sign"] for x in ls.with_lines(hub, activity.history(hub, kind="learning"))[0]["lines"]] == ["-", "+"]


def test_history_keeps_a_waiting_edits_earlier_text(hub):
    from hubzoid.learnings import log as activity

    ch = _suggest(hub, kind="add", title="Quotes", find_text=None, new_text="A quote is valid for 30 days.")
    _approve(hub, ch)
    ed = ls.change(hub, ch["id"], actor=ANA, action="edit", new_text="A quote is valid for 45 days.")
    ls.change(hub, ed["id"], actor=ANA, action="edit", new_text="A quote is valid for 60 days.")
    later, first = ls.with_lines(hub, activity.history(hub, kind="learning"))[:2]
    assert [x["text"] for x in first["lines"]] == ["A quote is valid for 30 days.", "A quote is valid for 45 days."]
    assert later["lines"][-1]["text"] == "A quote is valid for 60 days."


def test_changes_of_a_learning_whose_text_is_in_the_file(hub):
    ch = _suggest(hub, kind="add", title="VAT", find_text=None, new_text="Prices are without VAT.")
    _approve(hub, ch)
    note = hub / "knowledge" / "pricing.md"
    note.write_text(note.read_text() + "\nPrices are without VAT.\n")      # published
    ed = ls.change(hub, ch["id"], actor=ANA, action="edit", new_text="Prices include VAT.")
    assert _signs(hub, ed["id"])[0] == [("-", "Prices are without VAT."), ("+", "Prices include VAT.")]
    ls.change(hub, ed["id"], actor=ANA, action="withdraw")
    stop = ls.change(hub, ch["id"], actor=ANA, action="retire")
    assert _signs(hub, stop["id"]) == ([("-", "Prices are without VAT.")], "same")
    _approve(hub, stop)
    assert _signs(hub, stop["id"]) == ([("-", "Prices are without VAT.")], "same")
    assert view.body(hub, note, "# Pricing\n\nPrices are without VAT.\n").strip() == "# Pricing"


def test_changes_say_when_a_learning_no_longer_fits(hub):
    ch = _suggest(hub)
    note = hub / "knowledge" / "pricing.md"
    note.write_text(note.read_text().replace(PRICE, "Ask finance."))
    c = ls.public(hub, ls.get(hub, ch["id"]))["changes"]
    assert c["fits"] is False and c["rows"] == []


def test_try_it_on_a_stop_answers_without_the_learning(hub, monkeypatch):
    from hubzoid import runtime
    from hubzoid.learnings import try_it

    asked = {}
    monkeypatch.setattr(runtime, "complete_once", lambda _hub, spec, **_: asked.update(spec) or {"text": "ok"})
    car = _suggest(hub, path="knowledge/car.md", kind="add", title="Car", find_text=None, new_text="The car is red.")
    try_it.preview(hub, car["id"], "What colour?", viewer=REV)
    assert "The car is red." in asked["prompt"]
    _approve(hub, car)
    stop = ls.change(hub, car["id"], actor=ANA, action="retire")
    try_it.preview(hub, stop["id"], "What colour?", viewer=REV)
    assert "The car is red." not in asked["prompt"]


def test_changes_never_seem_to_skip_a_line(hub):
    """Text added at the end of a file goes after a blank line. That line is
    shown, so the numbers run on; so it is when the text is taken out again."""
    ch = _suggest(hub, kind="add", find_text=None, new_text="Shipping is free over 75.", title="Shipping")
    rows = lambda x: [(r["sign"], r["line"], r["text"]) for r in ls.public(hub, x)["changes"]["rows"]]  # noqa: E731
    around = [(" ", 6, "# Pricing"), (" ", 7, ""), (" ", 8, PRICE), (" ", 9, "")]
    assert rows(ls.get(hub, ch["id"])) == [*around, ("+", 10, "Shipping is free over 75.")]
    assert ls.public(hub, ls.get(hub, ch["id"]))["changes"]["added"] == 1
    ls.decide(hub, ch["id"], actor=REV, decision="approve", revision=ch["revision"], digest=ch["digest"])
    stop = ls.change(hub, ch["id"], actor=ANA, action="retire")
    assert rows(stop) == [*around, ("-", 10, "Shipping is free over 75.")]
