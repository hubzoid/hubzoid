"""The combined view: a hub file with its approved learnings applied.

Every place that gives the agent a knowledge file, a skill, the main
instructions, a sub-agent or the MCP instructions reads through ``body()``, so
an approved learning is used on the next turn on every deployment, before (and
whether or not) the publisher writes it into the file.

Each approved learning is one of:

* ``add``: append ``new_text`` (after ``find_text`` when one is given).
* ``correct``: replace ``find_text`` with ``new_text``.
* ``remove``: take ``find_text`` out.

Its state is worked out from the text each time, nothing stored:

* ``live``: the file doesn't have it yet and it applies cleanly.
* ``published``: the file already holds the result (the publisher wrote it, or
  someone made the same edit).
* ``needs_review``: neither (the passage it changes is gone or appears more
  than once). It is left out and reported, never guessed.

Only bodies change: frontmatter (run settings, tools, model) is never touched.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import sqlalchemy as sa

from .store import ensure, exists, hub_id, learning_revisions, learnings

log = logging.getLogger(__name__)

LIVE, PUBLISHED, NEEDS_REVIEW, SUPERSEDED = "live", "published", "needs_review", "superseded"


@dataclass(frozen=True)
class Item:
    id: int
    path: str
    kind: str
    find_text: str | None
    new_text: str | None
    revision: int
    title: str = ""
    # An edit made against text that reached the repository (B to C) while this
    # copy still has the text before it (A): the previous revision's passage,
    # so the copy here goes from A to C. None otherwise.
    earlier_find: str | None = None


def _norm(text: str | None) -> str:
    return (text or "").replace("\r\n", "\n")


def apply(body: str, items: list[Item]) -> tuple[str, dict[int, str]]:
    """``body`` with ``items`` applied in id order, and each item's state."""
    out = _norm(body)
    states: dict[int, str] = {}
    ordered = sorted(items, key=lambda i: i.id)
    for pos, it in enumerate(ordered):
        find, new = _norm(it.find_text).strip("\n"), _norm(it.new_text).strip("\n")
        if it.kind == "correct":
            n = out.count(find) if find else 0
            before = _norm(it.earlier_find).strip("\n") if it.earlier_find is not None else None
            if n == 1:
                out = out.replace(find, new, 1)
                states[it.id] = LIVE
            elif n == 0 and new and new in out:
                states[it.id] = PUBLISHED
            elif n == 0 and before and out.count(before) == 1:
                out = out.replace(before, new, 1)          # this copy is a deploy behind
                states[it.id] = LIVE
            elif n == 0 and before == "" and new:
                # The earlier revision added its text, and this copy never had it.
                out = (out.rstrip("\n") + "\n\n" + new + "\n") if out.strip() else new + "\n"
                states[it.id] = LIVE
            else:
                states[it.id] = NEEDS_REVIEW
        elif it.kind == "remove":
            n = out.count(find) if find else -1
            if n == 1:
                i = out.index(find)
                end = i + len(find)
                # Take the line break that followed it too, so no blank hole is left.
                if out[end:end + 1] == "\n":
                    end += 1
                out = out[:i] + out[end:]
                states[it.id] = LIVE
            elif n == 0:
                states[it.id] = PUBLISHED
            else:
                states[it.id] = NEEDS_REVIEW
        elif it.kind == "add":
            if not new:
                states[it.id] = NEEDS_REVIEW
            elif new in out:
                states[it.id] = PUBLISHED
            elif _changed_later(new, ordered[pos + 1:]) in out:
                # A later learning already changed part of this text, and the file has the result.
                states[it.id] = SUPERSEDED
            elif find:
                if out.count(find) == 1:
                    i = out.index(find) + len(find)
                    out = out[:i] + "\n\n" + new + out[i:]
                    states[it.id] = LIVE
                else:
                    states[it.id] = NEEDS_REVIEW
            else:
                out = (out.rstrip("\n") + "\n\n" + new + "\n") if out.strip() else new + "\n"
                states[it.id] = LIVE
        else:
            states[it.id] = NEEDS_REVIEW
    # A learning whose result a later learning changed (A to B, then B to C) is
    # superseded, not lost: the later one carries it.
    for pos, it in enumerate(ordered):
        if states.get(it.id) != NEEDS_REVIEW or not it.new_text:
            continue
        new = _norm(it.new_text).strip("\n")
        for later in ordered[pos + 1:]:
            if later.find_text and new and new in _norm(later.find_text) and \
                    states.get(later.id) in (LIVE, PUBLISHED, SUPERSEDED):
                states[it.id] = SUPERSEDED
                break
    return out, states


def _changed_later(text: str, later: list[Item]) -> str:
    """``text`` with the later corrections that reach into it applied."""
    out = text
    for it in later:
        find = _norm(it.find_text).strip("\n")
        if it.kind == "correct" and find and out.count(find) == 1:
            out = out.replace(find, _norm(it.new_text).strip("\n"), 1)
        elif it.kind == "remove" and find and out.count(find) == 1:
            out = out.replace(find, "", 1)
    return out


# -- which learnings apply ----------------------------------------------------------------
_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, tuple, dict[str, list[Item]]]] = {}
_TTL = 1.0   # one query a second at most per hub, per process


def _load(hub_dir: Path) -> tuple[tuple, dict[str, list[Item]]]:
    hid = hub_id(hub_dir)
    key = str(Path(hub_dir).resolve())
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.monotonic() - hit[0] < _TTL:
            return hit[1], hit[2]
    if not exists(hub_dir):
        return ("empty",), {}
    try:
        eng = ensure(hub_dir)
        with eng.connect() as c:
            rows = c.execute(sa.select(learnings.c.id, learnings.c.path, learnings.c.kind, learnings.c.find_text,
                                       learnings.c.new_text, learnings.c.revision, learnings.c.title,
                                       learnings.c.updated_at)
                             .where(learnings.c.hub_id == hid, learnings.c.status == "approved",
                                    learnings.c.joined_into.is_(None))).all()
            last = c.execute(sa.select(sa.func.max(learnings.c.updated_at), sa.func.count())
                             .where(learnings.c.hub_id == hid)).first()
            # The revision before each edited learning's current one (one query).
            edited = {r.id: r.revision - 1 for r in rows if r.kind == "correct" and r.revision > 1}
            prev, made_from = {}, {}
            if edited:
                for p in c.execute(sa.select(learning_revisions.c.learning_id, learning_revisions.c.revision,
                                             learning_revisions.c.find_text, learning_revisions.c.new_text)
                                   .where(learning_revisions.c.learning_id.in_(list(edited)))).all():
                    if edited.get(p.learning_id) == p.revision:
                        prev[p.learning_id] = p
                # What kind the learning was when its latest edit was made (the
                # edit's "published" flag says it from 2.2.1). Latest edit wins.
                for e in c.execute(sa.select(learnings.c.joined_into, learnings.c.flags_json)
                                   .where(learnings.c.joined_into.in_(list(edited)),
                                          learnings.c.undoes == learnings.c.joined_into)
                                   .order_by(learnings.c.id)).all():
                    made_from[e.joined_into] = _made_from(e.flags_json)
    except Exception:  # noqa: BLE001 - the files alone still serve the agent
        log.warning("learnings: could not read approved learnings; serving the files alone", exc_info=True)
        return ("unavailable",), {}
    by_path: dict[str, list[Item]] = {}
    for r in rows:
        p = prev.get(r.id)
        # Only an edit written against the earlier revision's result (its find is
        # what that revision put in), when that revision was a correction or an
        # addition at the end: then its own passage is where this copy may still be.
        earlier = None
        if p is not None and p.new_text and _norm(p.new_text).strip("\n") == _norm(r.find_text).strip("\n"):
            kind = made_from.get(r.id)
            if kind == "correct" and p.find_text:
                earlier = p.find_text
            elif kind == "add" and not p.find_text:
                earlier = ""
        by_path.setdefault(r.path, []).append(Item(r.id, r.path, r.kind, r.find_text, r.new_text, r.revision,
                                                   r.title, earlier))
    rev = (len(rows), float(last[0] or 0), int(last[1] or 0))
    with _cache_lock:
        _cache[key] = (time.monotonic(), rev, by_path)
    return rev, by_path


def _made_from(flags_json: str | None) -> str | None:
    import json

    try:
        for f in json.loads(flags_json or "[]"):
            if isinstance(f, dict) and f.get("kind") == "published":
                return f.get("from")
    except (TypeError, ValueError):
        pass
    return None


def invalidate(hub_dir: Path) -> None:
    with _cache_lock:
        _cache.pop(str(Path(hub_dir).resolve()), None)


def revision(hub_dir: Path) -> tuple:
    """Changes whenever the set of approved learnings or their text changes.
    Part of the chat's config digest, the knowledge cache key and MCP instructions."""
    return _load(hub_dir)[0]


def approved_for(hub_dir: Path, rel: str) -> list[Item]:
    return list(_load(hub_dir)[1].get(rel, []))


def all_approved(hub_dir: Path) -> dict[str, list[Item]]:
    return {k: list(v) for k, v in _load(hub_dir)[1].items()}


def rel_path(hub_dir: Path, path: Path | str) -> str | None:
    """The hub-relative POSIX path of ``path``, or None outside the hub."""
    try:
        p = Path(path)
        if not p.is_absolute():
            p = Path(hub_dir) / p
        return PurePosixPath(p.resolve().relative_to(Path(hub_dir).resolve()).as_posix()).as_posix()
    except (ValueError, OSError):
        return None


def body(hub_dir: Path | None, path: Path | str | None, text: str) -> str:
    """``text`` (a file's body, frontmatter already removed) with the approved
    learnings for that file applied. The file alone when there are none, when
    the path is outside the hub or Learnings can't be read."""
    if hub_dir is None or path is None:
        return text
    rel = rel_path(hub_dir, path)
    if rel is None:
        return text
    items = approved_for(hub_dir, rel)
    if not items:
        return text
    out, _ = apply(text, items)
    return out


def states(hub_dir: Path, rel: str, text: str) -> dict[int, str]:
    return apply(text, approved_for(hub_dir, rel))[1]


def split_frontmatter(raw: str) -> tuple[str, str]:
    """(frontmatter block including its fences, body). No frontmatter: ("", raw)."""
    raw = _norm(raw)
    if raw.startswith("---\n"):
        end = raw.find("\n---", 4)
        if end != -1:
            nl = raw.find("\n", end + 4)
            cut = len(raw) if nl == -1 else nl + 1
            return raw[:cut], raw[cut:]
    return "", raw


def full_file(raw: str, items: list[Item]) -> tuple[str, dict[int, str]]:
    """A whole file (frontmatter and body) with ``items`` applied to the body only."""
    front, rest = split_frontmatter(raw)
    lead = rest[: len(rest) - len(rest.lstrip("\n"))]
    new_body, st = apply(rest.lstrip("\n"), items)
    return front + lead + new_body, st


def new_file_text(rel: str, title: str, body_text: str) -> str:
    """A new knowledge file for a learning on a topic with no file yet."""
    import yaml

    stem = PurePosixPath(rel).stem
    front = yaml.safe_dump({"name": f"learned/{stem}", "description": f"Learned: {title}"[:200]},
                           sort_keys=False, allow_unicode=True)
    return f"---\n{front}---\n\n{body_text.strip()}\n"


def virtual_files(hub_dir: Path) -> dict[str, str]:
    """Knowledge files that exist only as approved learnings (a new topic not
    yet published): path -> full text as the publisher would write it."""
    out: dict[str, str] = {}
    for rel, items in all_approved(hub_dir).items():
        if not rel.startswith("knowledge/") or (Path(hub_dir) / rel).exists():
            continue
        title = next((i.title for i in items), PurePosixPath(rel).stem)
        body_text, _ = apply("", [i for i in items if i.kind == "add"])
        if body_text.strip():
            out[rel] = new_file_text(rel, title.removeprefix("Learned: "), body_text)
    return out
