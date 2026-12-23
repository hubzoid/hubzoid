"""Learnings: what the team teaches the agent, reviewed once, used everywhere.

The life of one learning:

  suggested (pending) -> approved by a reviewer -> live on the next turn through
  the combined view (``view``) -> written into the hub's files by the publisher.

Rules enforced here, never in a prompt, so chat, the app, the API, the CLI and
MCP give the same answer:

* People granted Suggest learnings may suggest, while Learnings is on, and so
  can every reviewer and manager. ``learning.suggest: everyone`` opens it to
  anyone who uses the agent. An unattended run never suggests.
* A learning about ``knowledge/`` is approved by a reviewer: someone who
  manages the agent or holds Review learnings. A learning about AGENTS.md,
  ``skills/``, ``agents/`` or ``prompts/`` changes how the agent acts, so only
  someone who manages it approves.
* An approval is a person's own: never an API key. It is tied to the whole
  learning (file, passages, revision and digest) and to the right the reviewer
  holds at that moment.
* Every refusal is logged with the credential's reference.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import sqlalchemy as sa

from . import checks, log as activity, settings as switches, view
from .store import ensure, hub_id, learning_revisions, learnings, now

logger = logging.getLogger(__name__)

REVIEW_PERMISSION = "review_learnings"
SUGGEST_PERMISSION = "suggest_learnings"
MANAGE_PERMISSION = "manage_access"
CURATOR_PERMISSION = "curator"
USE_HUB = "use_hub"
OPEN = ("pending",)


class LearningError(ValueError):
    def __init__(self, message: str, *, code: str = "invalid_learning", status: int = 400, **extra):
        super().__init__(message)
        self.message, self.code, self.status, self.extra = message, code, status, extra


def _wrap(exc: checks.CheckError) -> LearningError:
    return LearningError(exc.message, code=exc.code, status=exc.status, **exc.extra)


# -- who ---------------------------------------------------------------------------------
def _can(hub_dir: Path, email: str, permission: str) -> bool:
    from ..access import store_for

    try:
        return bool(email) and store_for(Path(hub_dir)).can(email, Path(hub_dir).name, permission)
    except Exception:  # noqa: BLE001 - fail closed
        logger.exception("learnings: access check failed")
        return False


def is_manager(hub_dir: Path, email: str) -> bool:
    return _can(hub_dir, email, MANAGE_PERMISSION)


def can_review(hub_dir: Path, email: str, level: str = "knowledge") -> bool:
    if is_manager(hub_dir, email):
        return True
    return level == "knowledge" and _can(hub_dir, email, REVIEW_PERMISSION)


def can_review_any(hub_dir: Path, email: str) -> bool:
    return can_review(hub_dir, email, "knowledge")


def can_suggest(hub_dir: Path, email: str) -> bool:
    if not email:
        return False
    if can_review_any(hub_dir, email) or _can(hub_dir, email, SUGGEST_PERMISSION):
        return True
    # learning.suggest: everyone opens suggesting to anyone who uses the agent.
    return switches.limits(hub_dir).suggest == "everyone" and _can(hub_dir, email, USE_HUB)


# -- rows --------------------------------------------------------------------------------
def digest_of(path: str, kind: str, find_text: str | None, new_text: str | None, revision: int) -> str:
    blob = json.dumps({"path": path, "kind": kind, "find": find_text or "", "new": new_text or "",
                       "revision": int(revision)}, sort_keys=True, ensure_ascii=False)
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _row(r) -> dict:
    d = dict(r._mapping)
    d["flags"] = json.loads(d.pop("flags_json") or "[]")
    return d


def get(hub_dir: Path, lid: int) -> dict | None:
    with ensure(hub_dir).connect() as c:
        r = c.execute(sa.select(learnings).where(learnings.c.hub_id == hub_id(hub_dir),
                                                 learnings.c.id == int(lid))).first()
    return _row(r) if r is not None else None


def list_(hub_dir: Path, *, status: str | None = None, source: str | None = None, path: str | None = None,
          limit: int = 200) -> list[dict]:
    q = sa.select(learnings).where(learnings.c.hub_id == hub_id(hub_dir))
    if status == "open":
        q = q.where(learnings.c.status.in_(OPEN))
    elif status:
        q = q.where(learnings.c.status == status)
    if source:
        q = q.where(learnings.c.source == source)
    if path:
        q = q.where(learnings.c.path == path)
    q = q.order_by(learnings.c.id.desc()).limit(max(1, min(int(limit), 1000)))
    with ensure(hub_dir).connect() as c:
        return [_row(r) for r in c.execute(q).all()]


def with_targets(hub_dir: Path, items: list[dict]) -> dict[int, dict]:
    """``items`` by id, with every learning an edit or stop among them changes,
    read even when the list was filtered or cut before it."""
    rows = {c["id"]: c for c in items}
    while True:
        missing = {c["undoes"] for c in rows.values() if c.get("undoes")} - rows.keys()
        if not missing:
            return rows
        with ensure(hub_dir).connect() as c:
            found = [_row(r) for r in c.execute(sa.select(learnings).where(
                learnings.c.hub_id == hub_id(hub_dir), learnings.c.id.in_(sorted(missing)))).all()]
        rows.update({r["id"]: r for r in found})
        for gone in missing - rows.keys():   # never in practice: a learning is not deleted
            rows[gone] = {"id": gone, "undoes": None, "status": None, "proposed_by": None}


def target_of(rows: dict[int, dict], ch: dict) -> dict | None:
    """The learning an edit or stop finally changes, or None for a learning itself."""
    cur, seen = ch, {ch["id"]}
    while cur.get("undoes") and cur["undoes"] in rows and cur["undoes"] not in seen:
        cur = rows[cur["undoes"]]
        seen.add(cur["id"])
    return cur if cur["id"] != ch["id"] else None


def visible(hub_dir: Path, email: str, *, status: str | None = None, source: str | None = None) -> list[dict]:
    """The learnings ``email`` sees, newest first: all of them for a reviewer,
    else their own and the ones in use. A full list also holds the learning
    behind each edit or stop in it. Someone else's edit or stop comes only with
    its learning: an approved edit of a learning that has since stopped is not
    a learning in use. Each edit and stop carries ``target_status``."""
    items = list_(hub_dir, status=status, source=source)
    rows = with_targets(hub_dir, items)
    if not (status or source):
        items = sorted((r for r in rows.values() if r["status"]), key=lambda r: -r["id"])
    if not can_review_any(hub_dir, email):
        def shown(c: dict) -> bool:
            return c["proposed_by"] == email or c["status"] == "approved"

        items = [c for c in items if shown(c) and (
            c["proposed_by"] == email or not c.get("undoes") or shown(target_of(rows, c) or c))]
    for c in items:
        target = target_of(rows, c)
        c["target_status"] = target["status"] if target else None
    return items


def revisions(hub_dir: Path, lid: int) -> list[dict]:
    with ensure(hub_dir).connect() as c:
        rows = c.execute(sa.select(learning_revisions).where(learning_revisions.c.learning_id == int(lid))
                         .order_by(learning_revisions.c.revision)).all()
    return [dict(r._mapping) for r in rows]


# -- the file as the agent sees it -------------------------------------------------------
def _raw(hub_dir: Path, rel: str) -> str | None:
    from ..hub_changes import service as hc

    try:
        data = hc.read_shown(hub_dir, rel)
    except hc.ChangeError:
        return None
    return None if data is None else data.decode("utf-8", errors="replace")


def resolve(hub_dir: Path, rel: str) -> str:
    """``rel`` when it names the file itself. A path that reaches another file
    through a link is refused, so the review level always follows the real file."""
    import os

    from ..hub_changes import service as hc

    try:
        target = hc._disk(hub_dir, rel)
    except hc.ChangeError as exc:
        raise LearningError(exc.message, code="invalid_path")
    root = Path(hub_dir).resolve()
    plain = Path(os.path.abspath(root / rel))
    linked = target.exists() and target.resolve() != plain
    # A file that doesn't exist yet may sit under a linked folder: check each folder on the way.
    walk = root
    for part in Path(rel).parts[:-1]:
        walk = walk / part
        if walk.is_symlink():
            linked = True
            break
    if linked:
        raise LearningError("That file is a link. Pick the real file.", code="linked_path")
    return rel


def file_body(hub_dir: Path, rel: str) -> str | None:
    raw = _raw(hub_dir, rel)
    if raw is None:
        return None
    return view.split_frontmatter(raw)[1]


def state(hub_dir: Path, ch: dict) -> str:
    """live | published | needs_review for an approved learning, or what an
    approval would make it for a pending one."""
    rel = ch["path"]
    body = file_body(hub_dir, rel)
    item = view.Item(ch["id"], rel, ch["kind"], ch.get("find_text"), ch.get("new_text"), ch["revision"],
                     ch.get("title") or "")
    if body is None:
        if ch["kind"] == "add" and rel.startswith("knowledge/"):
            return view.LIVE   # a new topic: only in the database until published
        return view.NEEDS_REVIEW
    others = [i for i in view.approved_for(hub_dir, rel) if i.id != ch["id"]]
    before = [i for i in others if i.id < ch["id"]] if ch["status"] == "approved" else others
    _, st = view.apply(body, [*before, item])
    return st.get(ch["id"], view.NEEDS_REVIEW)


def in_files(hub_dir: Path, ch: dict, st: str | None = None, *, fresh: bool = True) -> bool:
    """The learning's text is in the hub's files: the copy here shows it, or (a hub
    built into an image) a publish recorded that it reached the repository."""
    from . import publisher

    st = st or state(hub_dir, ch)
    return st in (view.PUBLISHED, view.SUPERSEDED) or publisher.is_saved(hub_dir, ch, fresh=fresh)


def status_line(hub_dir: Path, ch: dict) -> dict:
    """The two status lines a person sees: the decision, and the files."""
    files = None
    if ch["status"] == "approved" and not ch.get("joined_into"):
        from . import publisher

        st = state(hub_dir, ch)
        if in_files(hub_dir, ch, st, fresh=False):
            files = "in_files"
        elif st == view.NEEDS_REVIEW:
            files = "needs_review"
        elif publisher.kept(hub_dir):
            files = "kept"
        else:
            files = "blocked" if publisher.blocked(hub_dir) else "waiting"
    return {"decision": ch["status"], "files": files}


def _title_is_old(hub_dir: Path, ch: dict, title: str) -> bool:
    """True when an edit took a word out of the text that the title still says:
    "Quotes are valid for 30 days" over a text that now says 45."""
    def words(text: str | None) -> set[str]:
        return set(re.findall(r"\w+", str(text or "").lower()))

    first = next(iter(revisions(hub_dir, ch["id"])), None) if ch.get("id") and ch.get("new_text") else None
    return bool(first and (words(title) & words(first.get("new_text"))) - words(ch["new_text"]))


def public(hub_dir: Path, ch: dict, *, viewer: str = "", full: bool = True) -> dict:
    out = {k: ch.get(k) for k in ("id", "path", "kind", "title", "find_text", "new_text", "why", "level", "status",
                                  "revision", "digest", "proposed_by", "proposed_via", "source", "origin",
                                  "conversation_id", "decided_by", "decided_at", "note", "end_date", "undoes",
                                  "joined_into", "dream_run", "created_at", "updated_at")}
    out["flags"] = ch.get("flags") or []
    # The title keeps its "Retire: " / "Edit: " prefix (approval reads it); a row shows a tag and the rest,
    # as a short plain headline (an older title that is the start of its text is made again from the text).
    out["change"], rest = checks.change_of(ch.get("title") or "")
    out["label"] = checks.display_title(rest, ch.get("new_text") or ch.get("find_text"))
    if out["change"] is None and int(ch.get("revision") or 1) > 1 and _title_is_old(hub_dir, ch, rest):
        out["label"] = checks.title_from(ch.get("new_text")) or out["label"]
    out.update(status_line(hub_dir, ch))
    # An edit or stop also says how the learning it changes stands now.
    if ch.get("undoes") and "target_status" not in ch:
        target = target_of(with_targets(hub_dir, [ch]), ch)
        ch = {**ch, "target_status": target["status"] if target else None}
    out["target_status"] = ch.get("target_status")
    if viewer:
        # Pending: approve or reject. Approved: stop using it. The level rule is the same.
        out["can_review"] = ch["status"] in ("pending", "approved") and can_review(hub_dir, viewer, ch["level"])
        out["mine"] = viewer == ch["proposed_by"]
    if full:
        out["reaches"] = "Everyone using this agent gets it from their next message."
        from ..signals import check as eval_check

        result = eval_check.latest(hub_dir, ch["id"]) if ch.get("id") else None
        out["eval_checks"] = eval_check.line(result, ch.get("revision"))
        out["eval_check"] = result
        e = effect(hub_dir, ch)
        out["diff"] = preview_diff(hub_dir, ch, e)
        out["changes"] = changes(hub_dir, ch, e)
    return out


@dataclass(frozen=True)
class Effect:
    """A file's text as the agent reads it without and with a learning."""
    path: str
    before: str
    after: str
    fits: bool          # False: the file has changed, so the learning no longer applies
    on_disk: bool       # False: the note exists only as learnings
    first_line: int     # the file's line number of the text's first line


def effect(hub_dir: Path, ch: dict) -> Effect:
    """What a learning does to its file, as the agent reads it.

    A new learning is the file without it and with it. A change to another
    learning is worked out on that learning, the way an approval applies it
    (`_apply_to_target`): an edit replaces its text, and a stop takes it out
    again, so an earlier text comes back. Nothing is added by a stop."""
    rel = ch["path"]
    raw = _raw(hub_dir, rel)
    front, body = view.split_frontmatter(raw) if raw is not None else ("", "")
    lead = len(body) - len(body.lstrip("\n"))

    def item(c: dict, **kw) -> view.Item:
        return view.Item(kw.get("id", c["id"]), rel, c["kind"], c.get("find_text"), c.get("new_text"), c["revision"])

    target = get(hub_dir, ch["undoes"]) if ch.get("undoes") else None
    in_use = {i.id: i for i in view.approved_for(hub_dir, rel)}
    rest = [i for i in in_use.values() if i.id != ch["id"] and (target is None or i.id != target["id"])]
    key = ch["id"]
    if target is None:
        old, new = [], [item(ch)]
    else:
        pending = ch["status"] == "pending"
        old = [in_use.get(target["id"]) or item(target)] if not pending or target["status"] == "approved" else []
        if checks.change_of(ch.get("title") or "")[0] == "retire":
            # Its text is in the file: the stop is the opposite change. Else leaving it out is the whole stop.
            undo = in_files(hub_dir, target) if pending else not ch.get("joined_into")
            new = [item(ch)] if undo else []
        else:
            key = target["id"]
            new = [item(ch, id=key)] if old else []
            if ch["status"] == "approved":     # folded into the learning: its revision before this edit
                was = [r for r in revisions(hub_dir, key) if (r.get("at") or 0) < (ch.get("decided_at") or 0)]
                if was:
                    kind = "add" if not was[-1]["find_text"] else "correct" if was[-1]["new_text"] else "remove"
                    old = [item({**target, **was[-1], "id": key, "kind": kind})]
    before, _ = view.apply(body, [*rest, *old])
    after, states = view.apply(body, [*rest, *new])
    return Effect(rel, before, after, fits=(not new and bool(old)) or states.get(key, view.NEEDS_REVIEW) != view.NEEDS_REVIEW,
                  on_disk=raw is not None, first_line=front.count("\n") + lead + 1)


def preview_diff(hub_dir: Path, ch: dict, e: Effect | None = None) -> str:
    """A unified diff of the file before and after this learning, as the agent sees it."""
    import difflib

    e = e or effect(hub_dir, ch)
    return "".join(difflib.unified_diff(e.before.splitlines(keepends=True), e.after.splitlines(keepends=True),
                                        fromfile=f"a/{e.path}", tofile=f"b/{e.path}"))


def changes(hub_dir: Path, ch: dict, e: Effect | None = None) -> dict:
    """The same difference as rows to show: ``sign`` is "+", "-", " " (a line
    around the change) or "@" (lines left out), with the file's line number.
    A blank line at the edge of a change is spacing: it is left out, or shown as
    a line around the change where the numbers would seem to skip one."""
    import difflib

    def lines(sign: str, first: int, texts: list[str], *, before: bool = False, after: bool = False) -> list[dict]:
        full = [i for i, x in enumerate(texts) if x.strip()]
        if not full:
            return []
        start, end = 0 if before else full[0], len(texts) if after else full[-1] + 1
        return [{"sign": sign if full[0] <= i <= full[-1] else " ", "line": first + i, "text": texts[i]}
                for i in range(start, end)]

    e = e or effect(hub_dir, ch)
    a, b = (t.strip("\n").split("\n") if t.strip() else [] for t in (e.before, e.after))
    rows: list[dict] = []
    for group in difflib.SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(3):
        if rows:
            rows.append({"sign": "@", "line": None, "text": ""})
        for tag, a1, a2, b1, b2 in group:
            if tag == "equal":
                rows += [{"sign": " ", "line": e.first_line + b1 + i, "text": x} for i, x in enumerate(b[b1:b2])]
                continue
            rows += lines("-", e.first_line + a1, a[a1:a2], before=tag == "delete")
            rows += lines("+", e.first_line + b1, b[b1:b2], before=tag == "insert", after=tag == "insert")
    n = {s: sum(r["sign"] == s and bool(r["text"].strip()) for r in rows) for s in "+-"}
    return {"path": e.path, "rows": rows, "fits": e.fits, "on_disk": e.on_disk, "added": n["+"], "removed": n["-"],
            # A note that exists only as learnings starts with the first one and goes with the last.
            "file": "same" if e.on_disk or bool(a) == bool(b) else "new" if b else "removed"}


def with_lines(hub_dir: Path, rows: list[dict]) -> list[dict]:
    """The history, with what each event was about: a learning's title and file,
    and the lines it took out and put in as they stood then (``lines``), so a
    later edit never rewrites an earlier row. A setting gets its name."""
    ids = {int(r["target"]) for r in rows if r["kind"] == "learning" and str(r["target"] or "").isdigit()}
    if ids:
        with ensure(hub_dir).connect() as c:
            def load(want) -> dict[int, dict]:
                q = sa.select(learnings).where(learnings.c.id.in_(want), learnings.c.hub_id == hub_id(hub_dir))
                return {x.id: _row(x) for x in c.execute(q)}

            chs = load(ids)
            chs.update(load({ch["undoes"] for ch in chs.values() if ch.get("undoes")} - set(chs)))
            revs: dict[int, list] = {}
            for x in c.execute(sa.select(learning_revisions).where(learning_revisions.c.learning_id.in_(chs))
                               .order_by(learning_revisions.c.revision)):
                revs.setdefault(x.learning_id, []).append(x)
    for r in rows:
        if r["kind"] == "setting" and r["target"] in switches.SWITCHES:
            r["title"] = switches.SWITCHES[r["target"]][1]
        ch = chs.get(int(r["target"])) if ids and r["kind"] == "learning" and str(r["target"] or "").isdigit() else None
        if ch is None:
            continue
        change, title = checks.change_of(ch.get("title") or "")
        target = chs.get(ch["undoes"]) if ch.get("undoes") else None
        mine = revs.get(ch["id"], [])
        rev = 1 if r["action"] == "suggested" else (r["detail"] or {}).get("revision") or ch["revision"]
        now_ = next((x for x in mine if x.revision == rev), None)   # its text at this event, not its latest
        if target:
            # An edit or a stop is about the text in use when it was decided (or now, while it waits).
            was = [x for x in revs.get(target["id"], []) if x.at < (ch.get("decided_at") or float("inf"))]
            old, back = (was[-1].new_text, was[-1].find_text) if was else (target["new_text"], target["find_text"])
            new = back if change == "retire" else (now_.new_text if now_ else ch["new_text"])
        else:
            old, new = (now_.find_text, now_.new_text) if now_ else (ch["find_text"], ch["new_text"])
            if r["action"] == "edited":
                old = next((x.new_text for x in mine if x.revision == rev - 1), old)
        r.update(title=checks.display_title(title, new or old), path=ch["path"], change=change, lines=_lines(old, new))
    return rows


def _lines(old: str | None, new: str | None) -> list[dict]:
    """The lines that differ between two texts, the ones taken out first."""
    import difflib

    a, b = ([x for x in (t or "").split("\n") if x.strip()] for t in (old, new))
    out: list[dict] = []
    for tag, a1, a2, b1, b2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            out += [{"sign": "-", "line": None, "text": x} for x in a[a1:a2]]
            out += [{"sign": "+", "line": None, "text": x} for x in b[b1:b2]]
    return out


# -- suggest -----------------------------------------------------------------------------
def resolve_note(hub_dir: Path, name: str) -> str:
    """A note named the way a person names it ("pricing", "Delivery times", or
    "Sales/pricing" with its folder) as its file: the existing knowledge note
    with that name (on disk, or made by an approved learning and not yet in the
    files), else a new one at ``knowledge/<name>.md``. A path is returned as
    given (the usual checks apply). Two notes with the same name are refused,
    naming their folders, so the person can add one."""
    raw = str(name or "").strip()
    if not raw or "\\" in raw or raw.lower().endswith(".md") or raw.startswith(checks.KNOWLEDGE_ROOT + "/"):
        return raw
    from .tools import _slug

    root = Path(hub_dir) / checks.KNOWLEDGE_ROOT
    notes = {p.relative_to(hub_dir).as_posix() for p in root.rglob("*.md") if ".." not in p.parts} \
        if root.is_dir() else set()
    try:
        notes |= {rel for rel in view.virtual_files(hub_dir) if rel.startswith(checks.KNOWLEDGE_ROOT + "/")}
    except Exception:  # noqa: BLE001 - the files alone still answer
        logger.warning("learnings: could not read notes made by learnings", exc_info=True)
    folder, _, stem = raw.rpartition("/")
    slug = _slug(stem)
    if not slug or ".." in folder.split("/"):
        return raw
    want = "/".join(x for x in (checks.KNOWLEDGE_ROOT, folder.strip("/")) if x)
    found = sorted(n for n in notes if _slug(PurePosixPath(n).stem) == slug
                   and (not folder or PurePosixPath(n).parent.as_posix().lower() == want.lower()))
    if len(found) > 1:
        where = [PurePosixPath(n).parent.as_posix().removeprefix(checks.KNOWLEDGE_ROOT).strip("/") or "the top"
                 for n in found]
        raise LearningError(f"More than one note is called {stem}: in {', '.join(where)}. Add the folder, for "
                            f"example {where[0] if where[0] != 'the top' else where[-1]}/{stem}.",
                            code="ambiguous_note")
    if found:
        return found[0]
    return f"{want}/{slug}.md"


def _refuse(hub_dir, actor, via, credential, action, target, message, code, status=403):
    activity.refused(hub_dir, actor=actor, via=via, action=action, kind="learning", target=target,
                     credential=credential, reason=code)
    raise LearningError(message, code=code, status=status)


def suggest(hub_dir: Path, *, actor: str, via: str, path: str, kind: str, title: str,
            find_text: str | None = None, new_text: str | None = None, why: str | None = None,
            present: bool = True, origin: str = "unknown", conversation_id: str | None = None,
            message_id: str | None = None, source: str = "person", end_date: float | None = None,
            credential: str = "", approve_now: bool = False, dream_run: int | None = None,
            undoes: int | None = None) -> dict:
    """Save a suggested learning (pending). ``approve_now`` is the local owner's
    own message: approved in the same step, under the same checks."""
    hub_dir = Path(hub_dir)
    actor = (actor or "").strip().lower()
    if not switches.on(hub_dir, "learnings"):
        _refuse(hub_dir, actor, via, credential, "suggest", None,
                "Learnings are off for this agent.",
                "learnings_off")
    if source != "dreaming":
        if not actor:
            raise LearningError("Sign in first.", code="not_signed_in", status=401)
        if not present:
            _refuse(hub_dir, actor, via, credential, "suggest", None,
                    "Nothing was saved: an unattended run never suggests a learning. Put it in your answer for a "
                    "person to suggest.", "unattended")
        if not can_suggest(hub_dir, actor):
            _refuse(hub_dir, actor, via, credential, "suggest", None,
                    "You can't suggest learnings for this agent. A manager can give you Suggest learnings.", "permission_denied")
    lim = switches.limits(hub_dir)
    try:
        f = checks.validate(path=path, kind=kind, title=title, find_text=find_text, new_text=new_text, why=why,
                            max_text=lim.max_text, locked=lim.locked)
    except checks.CheckError as exc:
        activity.refused(hub_dir, actor=actor, via=via, action="suggest", kind="learning", credential=credential,
                         reason=exc.code)
        raise _wrap(exc)
    rel = resolve(hub_dir, f["path"])
    body = file_body(hub_dir, rel)
    if body is None:
        if not (f["kind"] == "add" and rel.startswith("knowledge/")):
            raise LearningError(f"{rel} doesn't exist. Pick an existing file, or leave the file empty to add a new note.", code="no_such_file", status=404)
        current = view.virtual_files(hub_dir).get(rel)
        current_body = view.split_frontmatter(current)[1] if current else ""
    else:
        current_body, _ = view.apply(body, view.approved_for(hub_dir, rel))
    # Search before save: the same text already in the file or waiting.
    if f["kind"] in ("add", "correct") and f["new_text"] and f["new_text"].strip() in current_body:
        raise LearningError("The agent already knows this.",
                            code="already_known", status=409)
    if f["kind"] in ("correct", "remove"):
        n = current_body.count(f["find_text"].strip("\n"))
        if n != 1:
            raise LearningError(
                "The passage to change must appear exactly once in the file as the agent reads it now"
                + (" (it isn't there)." if n == 0 else f" (it appears {n} times). Quote a longer passage."),
                code="passage_not_found" if n == 0 else "passage_not_unique", status=409)
    if origin == "outside":
        f["flags"].append({"kind": "outside_content", "detail": "A web page or file was open in this chat"})
    if origin == "unknown":
        f["flags"].append({"kind": "origin_unknown", "detail": "Source unknown"})
    if actor and source != "dreaming":
        try:
            from .. import memories

            if memories.overlaps(hub_dir, actor, f["new_text"] or ""):
                f["private_warning"] = "This looks personal. A learning is shared with the whole team."
        except Exception:  # noqa: BLE001 - the warning is a courtesy
            pass
    eng = ensure(hub_dir)
    hid = hub_id(hub_dir)
    t = now()
    with eng.begin() as c:
        # Joining: the same learning already waiting adds a voice, not a second card.
        same = c.execute(sa.select(learnings).where(
            learnings.c.hub_id == hid, learnings.c.status == "pending", learnings.c.path == rel,
            learnings.c.kind == f["kind"], learnings.c.find_text.is_(f["find_text"]) if f["find_text"] is None
            else learnings.c.find_text == f["find_text"], learnings.c.new_text == f["new_text"])).first()
        if same is not None and not approve_now:
            activity.record(hub_dir, actor=actor, via=via, credential=credential, action="joined", kind="learning",
                            target=same.id, conn=c)
            out = _row(same)
            out["joined"] = True
            return out
        dg = digest_of(rel, f["kind"], f["find_text"], f["new_text"], 1)
        lid = c.execute(learnings.insert().values(
            hub_id=hid, path=rel, kind=f["kind"], title=f["title"], find_text=f["find_text"], new_text=f["new_text"],
            why=f["why"], level=f["level"], status="pending", revision=1, digest=dg,
            proposed_by=actor or "hubzoid-dreaming", proposed_via=via, source=source, origin=origin,
            conversation_id=conversation_id, message_id=message_id, end_date=end_date,
            flags_json=json.dumps(f["flags"]), undoes=undoes, dream_run=dream_run, created_at=t,
            updated_at=t)).inserted_primary_key[0]
        c.execute(learning_revisions.insert().values(learning_id=lid, revision=1, find_text=f["find_text"],
                                                     new_text=f["new_text"], why=f["why"],
                                                     by=actor or "hubzoid-dreaming", at=t))
        activity.record(hub_dir, actor=actor or "hubzoid-dreaming", via=via, credential=credential,
                        action="suggested", kind="learning", target=lid,
                        detail={"path": rel, "level": f["level"], "source": source}, conn=c)
    ch = get(hub_dir, lid)
    if f.get("private_warning"):
        ch["private_warning"] = f["private_warning"]
    if approve_now:
        ch = decide(hub_dir, lid, actor=actor, decision="approve", revision=1, digest=dg, via=via,
                    credential=credential, human=True, note="Approved by the local owner's own message.")
    else:
        _notify_reviewers(hub_dir, ch)
    return ch


# -- decide ------------------------------------------------------------------------------
def decide(hub_dir: Path, lid: int, *, actor: str, decision: str, revision=None, digest: str | None = None,
           note: str | None = None, via: str = "app", credential: str = "", human: bool = True,
           target_revision=None) -> dict:
    """``target_revision``: for a stop or an edit, the revision of the learning
    it changes that the person had on screen; a newer one is refused."""
    hub_dir = Path(hub_dir)
    actor = (actor or "").strip().lower()
    ch = get(hub_dir, lid)
    if ch is None:
        raise LearningError("Learning not found.", code="not_found", status=404)
    if decision not in ("approve", "reject"):
        raise LearningError("Choose approve or reject.", code="invalid_decision")
    if not human:
        _refuse(hub_dir, actor, via, credential, f"{decision}_refused", lid,
                "A person must decide this in Hubzoid: an API key or an assistant can't approve.",
                "human_action_required")
    if not can_review(hub_dir, actor, ch["level"]):
        who = "a manager of this agent" if ch["level"] == "manager" else "a reviewer"
        _refuse(hub_dir, actor, via, credential, f"{decision}_refused", lid,
                f"Only {who} can decide this.", "permission_denied")
    if ch["status"] != "pending":
        raise LearningError(f"Someone already decided this. It is {ch['status']}.", code="already_decided", status=409,
                            learning=public(hub_dir, ch, viewer=actor, full=False))
    if revision is not None and int(revision) != ch["revision"]:
        raise LearningError("This changed since you opened it. Read it again.", code="revision_conflict",
                            status=409)
    if digest is not None and digest != ch["digest"]:
        raise LearningError("This changed since you opened it. Read it again.", code="digest_mismatch",
                            status=409)
    if note:
        try:
            note = checks.clean_text(note, field="note", max_len=2000)
        except checks.CheckError as exc:
            raise _wrap(exc)
    t = now()
    target_published = False
    if decision == "approve" and ch.get("undoes"):
        tgt = get(hub_dir, ch["undoes"])
        target_published = bool(tgt) and in_files(hub_dir, tgt)
    if decision == "reject":
        with ensure(hub_dir).begin() as c:
            n = c.execute(learnings.update().where(learnings.c.id == ch["id"], learnings.c.status == "pending",
                                                   learnings.c.revision == ch["revision"])
                          .values(status="rejected", decided_by=actor, decided_at=t, note=note, updated_at=t)).rowcount
            if n != 1:
                raise LearningError("This changed since you opened it. Read it again.", code="revision_conflict", status=409)
            activity.record(hub_dir, actor=actor, via=via, credential=credential, action="rejected", kind="learning",
                            target=ch["id"], conn=c)
        out = get(hub_dir, ch["id"])
        _notify_outcome(hub_dir, out)
        return out
    # Approve: the checks again, with today's settings, and against today's file.
    lim = switches.limits(hub_dir)
    try:
        checks.validate(path=ch["path"], kind=ch["kind"], title=ch["title"], find_text=ch["find_text"],
                        new_text=ch["new_text"], why=ch["why"], max_text=lim.max_text, locked=lim.locked)
    except checks.CheckError as exc:
        activity.refused(hub_dir, actor=actor, via=via, action="approve_refused", kind="learning", target=ch["id"],
                         credential=credential, reason=exc.code)
        raise _wrap(exc)
    resolve(hub_dir, ch["path"])
    target = get(hub_dir, ch["undoes"]) if ch.get("undoes") else None
    if target is not None and target_revision is not None and int(target_revision) != target["revision"]:
        raise LearningError("This changed since you opened it. Read it again.", code="revision_conflict", status=409)
    if target is None and state(hub_dir, ch) == view.NEEDS_REVIEW:
        raise LearningError("The file has changed, so this no longer fits. Reject it or suggest it again.", code="needs_review", status=409)
    with ensure(hub_dir).begin() as c:
        n = c.execute(learnings.update().where(learnings.c.id == ch["id"], learnings.c.status == "pending",
                                               learnings.c.revision == ch["revision"])
                      .values(status="approved", decided_by=actor, decided_at=t, note=note, updated_at=t)).rowcount
        if n != 1:
            raise LearningError("This changed since you opened it. Read it again.", code="revision_conflict", status=409)
        if target is not None:
            _apply_to_target(hub_dir, c, ch, target, actor, t, target_published)
        activity.record(hub_dir, actor=actor, via=via, credential=credential, action="approved", kind="learning",
                        target=ch["id"], detail={"revision": ch["revision"], "digest": ch["digest"],
                                                 "level": ch["level"]}, conn=c)
    view.invalidate(hub_dir)
    out = get(hub_dir, ch["id"])
    _notify_outcome(hub_dir, out)
    _after_approval(hub_dir, out)
    return out


def _apply_to_target(hub_dir: Path, c, ch: dict, target: dict, actor: str, t: float,
                     target_published: bool) -> None:
    """An approved edit becomes a new revision of the learning it edits. An
    approved retire stops the learning and, if its text reached the file, the
    retire itself (an opposite learning) takes it back out. ``target`` was read
    before this transaction, so an edit approved in between refuses it."""
    def update_target(**values) -> None:
        if c.execute(learnings.update().where(learnings.c.id == target["id"],
                                              learnings.c.revision == target["revision"]).values(**values)).rowcount != 1:
            raise LearningError("This changed since you opened it. Read it again.", code="revision_conflict", status=409)

    if ch["title"].startswith("Retire: "):
        update_target(status="retired", updated_at=t, decided_by=actor, decided_at=t)
        if not target_published:
            # Its text never reached the file: stopping it is the whole change.
            c.execute(learnings.update().where(learnings.c.id == ch["id"]).values(joined_into=target["id"]))
        return
    # Edit: fold into the target as a new revision; the edit row is kept for history.
    rev = target["revision"] + 1
    dg = digest_of(target["path"], ch["kind"], ch["find_text"], ch["new_text"], rev)
    update_target(kind=ch["kind"], find_text=ch["find_text"], new_text=ch["new_text"], why=ch["why"] or target["why"],
                  revision=rev, digest=dg, updated_at=t)
    c.execute(learning_revisions.insert().values(learning_id=target["id"], revision=rev, find_text=ch["find_text"],
                                                 new_text=ch["new_text"], why=ch["why"], by=actor, at=t))
    c.execute(learnings.update().where(learnings.c.id == ch["id"]).values(joined_into=target["id"]))


def _after_approval(hub_dir: Path, ch: dict) -> None:
    try:
        from . import publisher

        if switches.on(hub_dir, "publishing"):
            publisher.queue(hub_dir, requested_by=ch.get("decided_by") or "")
    except Exception:  # noqa: BLE001 - publishing never blocks an approval
        logger.exception("learnings: could not queue a publish")


# -- change an existing learning ---------------------------------------------------------
def change(hub_dir: Path, lid: int, *, actor: str, action: str, new_text: str | None = None,
           find_text: str | None = None, why: str | None = None, via: str = "app", present: bool = True,
           credential: str = "", approve_now: bool = False, origin: str = "unknown",
           conversation_id: str | None = None) -> dict:
    """``edit``, ``retire`` (also ``reverse``) or ``withdraw``. An edit or retire of
    an approved learning is itself a suggestion that a reviewer approves."""
    hub_dir = Path(hub_dir)
    actor = (actor or "").strip().lower()
    ch = get(hub_dir, lid)
    if ch is None:
        raise LearningError("Learning not found.", code="not_found", status=404)
    if action == "reverse":
        action = "retire"
    if action == "withdraw":
        if ch["status"] != "pending" or ch["proposed_by"] != actor:
            raise LearningError("Only the person who suggested it can withdraw it.",
                                code="permission_denied", status=403)
        with ensure(hub_dir).begin() as c:
            n = c.execute(learnings.update().where(learnings.c.id == ch["id"], learnings.c.status == "pending")
                          .values(status="withdrawn", updated_at=now())).rowcount
            if n != 1:
                raise LearningError("Too late to withdraw. It was already decided.", code="already_decided",
                                    status=409)
            activity.record(hub_dir, actor=actor, via=via, credential=credential, action="withdrawn",
                            kind="learning", target=ch["id"], conn=c)
        return get(hub_dir, ch["id"])
    if action == "edit" and ch["status"] == "pending":
        if ch["proposed_by"] != actor and not can_review(hub_dir, actor, ch["level"]):
            raise LearningError("Only the person who suggested it or a reviewer can edit it.",
                                code="permission_denied", status=403)
        lim = switches.limits(hub_dir)
        try:
            f = checks.validate(path=ch["path"], kind=ch["kind"], title=ch["title"],
                                find_text=find_text if find_text is not None else ch["find_text"],
                                new_text=new_text if new_text is not None else ch["new_text"],
                                why=why if why is not None else ch["why"], max_text=lim.max_text, locked=lim.locked)
        except checks.CheckError as exc:
            raise _wrap(exc)
        rev = ch["revision"] + 1
        t = now()
        with ensure(hub_dir).begin() as c:
            n = c.execute(learnings.update().where(learnings.c.id == ch["id"], learnings.c.revision == ch["revision"],
                                                   learnings.c.status == "pending")
                          .values(find_text=f["find_text"], new_text=f["new_text"], why=f["why"], revision=rev,
                                  digest=digest_of(ch["path"], ch["kind"], f["find_text"], f["new_text"], rev),
                                  flags_json=json.dumps(f["flags"]), updated_at=t)).rowcount
            if n != 1:
                raise LearningError("This changed since you opened it. Read it again.", code="revision_conflict", status=409)
            c.execute(learning_revisions.insert().values(learning_id=ch["id"], revision=rev, find_text=f["find_text"],
                                                         new_text=f["new_text"], why=f["why"], by=actor, at=t))
            activity.record(hub_dir, actor=actor, via=via, credential=credential, action="edited", kind="learning",
                            target=ch["id"], detail={"revision": rev}, conn=c)
        return get(hub_dir, ch["id"])
    if ch["status"] != "approved":
        raise LearningError(f"This learning is {ch['status']}. Only approved learnings can be edited or stopped.", code="invalid_state", status=409)
    st = state(hub_dir, ch)
    if st == view.LIVE and in_files(hub_dir, ch, st):
        st = view.PUBLISHED      # in the repository's files, though not in the copy here yet
    if action == "retire":
        if st == view.PUBLISHED:
            # Its text is in the file: the retire takes it back out.
            if ch["kind"] == "remove":
                kind, find, new = "add", None, ch["find_text"]
            elif ch["kind"] == "add":
                kind, find, new = "remove", ch["new_text"], None
            else:
                kind, find, new = "correct", ch["new_text"], ch["find_text"]
        else:
            # Only in the database: stopping it is enough. The row records what it was.
            kind, find, new = ch["kind"], ch["find_text"], ch["new_text"]
        return _change_suggestion(hub_dir, ch, actor=actor, via=via, kind=kind, find=find, new=new,
                                  title=checks.clip(f"Retire: {ch['title']}"), why=why, present=present,
                                  credential=credential, approve_now=approve_now, origin=origin,
                                  conversation_id=conversation_id, published=st == view.PUBLISHED)
    if action == "edit":
        if new_text is None or not str(new_text).strip():
            raise LearningError("Add the new text.", code="missing_text")
        if st == view.PUBLISHED:
            # The file holds the old text now: the edit corrects that text.
            old = ch["new_text"] if ch["kind"] != "remove" else None
            kind, find = ("correct", old) if old else ("add", None)
        else:
            kind, find = ch["kind"], (find_text if find_text is not None else ch["find_text"])
            if kind == "remove":
                kind = "correct"
        return _change_suggestion(hub_dir, ch, actor=actor, via=via, kind=kind, find=find, new=new_text,
                                  title=checks.clip(f"Edit: {ch['title']}"), why=why, present=present,
                                  credential=credential, approve_now=approve_now, origin=origin,
                                  conversation_id=conversation_id, published=st == view.PUBLISHED,
                                  made_from=ch["kind"])
    raise LearningError("Choose edit, stop using or withdraw.", code="invalid_action")


def _change_suggestion(hub_dir, ch, *, actor, via, kind, find, new, title, why, present, credential, approve_now,
                       origin, conversation_id, published, made_from: str | None = None) -> dict:
    if not switches.on(hub_dir, "learnings"):
        _refuse(hub_dir, actor, via, credential, "suggest", ch["id"], "Learnings are off for this agent.",
                "learnings_off")
    if not present:
        _refuse(hub_dir, actor, via, credential, "suggest", ch["id"],
                "Nothing was saved: an unattended run never changes a learning.", "unattended")
    if via != "system" and not can_suggest(hub_dir, actor):   # "system": the end-date job, not a person
        _refuse(hub_dir, actor, via, credential, "suggest", ch["id"], "You can't suggest learnings for this agent.",
                "permission_denied")
    lim = switches.limits(hub_dir)
    try:
        f = checks.validate(path=ch["path"], kind=kind, title=title, find_text=find, new_text=new, why=why,
                            max_text=lim.max_text, locked=lim.locked)
    except checks.CheckError as exc:
        raise _wrap(exc)
    t = now()
    dg = digest_of(f["path"], f["kind"], f["find_text"], f["new_text"], 1)
    with ensure(hub_dir).begin() as c:
        lid = c.execute(learnings.insert().values(
            hub_id=hub_id(hub_dir), path=f["path"], kind=f["kind"], title=f["title"], find_text=f["find_text"],
            new_text=f["new_text"], why=f["why"], level=ch["level"], status="pending", revision=1, digest=dg,
            proposed_by=actor, proposed_via=via, source="person", origin=origin, conversation_id=conversation_id,
            # "from": the kind of the learning this edits, so a copy still a deploy
            # behind the repository can apply the edit from the text it has (view).
            flags_json=json.dumps(f["flags"] + ([{"kind": "published", "detail": "Already in the file",
                                                  **({"from": made_from} if made_from else {})}]
                                                if published else [])),
            undoes=ch["id"], created_at=t, updated_at=t)).inserted_primary_key[0]
        c.execute(learning_revisions.insert().values(learning_id=lid, revision=1, find_text=f["find_text"],
                                                     new_text=f["new_text"], why=f["why"], by=actor, at=t))
        activity.record(hub_dir, actor=actor, via=via, credential=credential, action="suggested", kind="learning",
                        target=lid, detail={"changes": ch["id"], "title": title.split(":")[0]}, conn=c)
    out = get(hub_dir, lid)
    if approve_now:
        return decide(hub_dir, lid, actor=actor, decision="approve", revision=1, digest=dg, via=via,
                      credential=credential, human=True, note="Approved by the local owner's own message.")
    _notify_reviewers(hub_dir, out)
    return out


# -- search, expiry, inbox ---------------------------------------------------------------
def search(hub_dir: Path, query: str, *, limit: int = 20, viewer: str | None = None) -> dict:
    """Search before save: learnings (approved, and waiting ones the viewer may
    see: their own, or all for a reviewer) and the files a learning can touch,
    as the agent reads them now."""
    q = " ".join(str(query or "").split()).lower()
    if not q:
        raise LearningError("Type something to search for.", code="missing_query")
    words = [w for w in q.split() if len(w) > 1][:8] or [q]
    hits = []
    viewer = (viewer or "").strip().lower()
    sees_pending = bool(viewer) and can_review_any(hub_dir, viewer)
    for ch in list_(hub_dir, limit=500):
        if ch["status"] not in ("approved", "pending") or ch.get("joined_into"):
            continue
        if ch["status"] == "pending" and not sees_pending and ch["proposed_by"] != viewer:
            continue      # someone else's unreviewed text is not shown
        hay = " ".join(x for x in (ch["title"], ch["new_text"] or "", ch["find_text"] or "", ch["why"] or "")).lower()
        score = sum(1 for w in words if w in hay)
        if score:
            hits.append((score, ch))
    hits.sort(key=lambda x: (-x[0], -x[1]["id"]))
    files = []
    from ..loaders import knowledge as kl

    try:
        for doc in kl.load_all(hub_dir):
            text = doc.body.lower()
            score = sum(1 for w in words if w in text)
            if score:
                rel = view.rel_path(hub_dir, doc.source_path) if doc.source_path else None
                i = min((text.find(w) for w in words if w in text), default=0)
                files.append((score, {"path": rel or doc.name, "name": doc.name,
                                      "snippet": doc.body[max(0, i - 120): i + 240].strip()}))
    except Exception:  # noqa: BLE001
        logger.warning("learnings: file search failed", exc_info=True)
    files.sort(key=lambda x: -x[0])
    return {"learnings": [{"id": c["id"], "status": c["status"], "path": c["path"], "title": c["title"],
                           "text": c["new_text"], "passage": c["find_text"]} for _, c in hits[:limit]],
            "files": [f for _, f in files[:limit]]}


def expire(hub_dir: Path) -> list[dict]:
    """Close suggestions nobody decided within ``expire_days``, with a notice."""
    lim = switches.limits(hub_dir)
    cutoff = now() - lim.expire_days * 86400
    out = []
    with ensure(hub_dir).begin() as c:
        rows = c.execute(sa.select(learnings).where(learnings.c.hub_id == hub_id(hub_dir),
                                                    learnings.c.status == "pending",
                                                    learnings.c.created_at < cutoff)).all()
        for r in rows:
            c.execute(learnings.update().where(learnings.c.id == r.id).values(status="expired", updated_at=now()))
            activity.record(hub_dir, actor="hubzoid", via="system", action="expired", kind="learning", target=r.id,
                            conn=c)
            out.append(_row(r))
    for ch in out:
        _notify_outcome(hub_dir, {**ch, "status": "expired"})
    return out


def due_end_dates(hub_dir: Path) -> list[dict]:
    """Approved learnings whose end date passed and that have no retire waiting:
    a retire is prepared for a reviewer. The rule holds until one approves it."""
    t = now()
    out = []
    for ch in list_(hub_dir, status="approved", limit=1000):
        if not ch.get("end_date") or ch["end_date"] > t or ch.get("joined_into"):
            continue
        waiting = [x for x in list_(hub_dir, status="pending", limit=1000) if x.get("undoes") == ch["id"]]
        if waiting:
            continue
        try:
            published = in_files(hub_dir, ch) and state(hub_dir, ch) != view.SUPERSEDED
            # Filed by Hubzoid itself: the proposer may have left, and a reviewer decides either way.
            out.append(_change_suggestion(hub_dir, ch, actor="hubzoid", via="system", kind="remove",
                                          find=ch["new_text"], new=None, title=checks.clip(f"Retire: {ch['title']}"),
                                          why="Its end date passed.", present=True, credential="",
                                          approve_now=False, origin="unknown", conversation_id=None,
                                          published=True)
                       if published else
                       _change_suggestion(hub_dir, ch, actor="hubzoid", via="system", kind=ch["kind"],
                                          find=ch["find_text"], new=ch["new_text"],
                                          title=checks.clip(f"Retire: {ch['title']}"), why="Its end date passed.",
                                          present=True, credential="", approve_now=False, origin="unknown",
                                          conversation_id=None, published=False))
        except LearningError:
            logger.info("learnings: could not prepare the retire of #%s", ch["id"], exc_info=True)
    return out


def inbox(hub_dir: Path, email: str) -> list[dict]:
    """What waits for this person: learnings they may decide, and hub changes
    when they manage the agent. One list, newest first."""
    out = []
    for ch in list_(hub_dir, status="pending", limit=500):
        if can_review(hub_dir, email, ch["level"]):
            out.append({"type": "learning", **public(hub_dir, ch, viewer=email, full=False), "changes": changes(hub_dir, ch)})
    if is_manager(hub_dir, email):
        from ..hub_changes import service as hc

        for c in hc.list_(hub_dir, status="pending"):
            out.append({"type": "hub_change", **hc.public(c, with_diff=False)})
    out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return out


# -- notices -----------------------------------------------------------------------------
def _notify_reviewers(hub_dir: Path, ch: dict) -> None:
    try:
        from . import notices

        notices.new_suggestion(hub_dir, ch)
    except Exception:  # noqa: BLE001 - a notice never blocks a suggestion
        logger.info("learnings: reviewer notice not sent", exc_info=True)


def _notify_outcome(hub_dir: Path, ch: dict) -> None:
    try:
        from . import notices

        notices.outcome(hub_dir, ch)
    except Exception:  # noqa: BLE001
        logger.info("learnings: outcome notice not sent", exc_info=True)
