"""A scheduled task's ``commit:`` on a hub with no Git checkout.

A hub built into an image has nothing to commit to, so a task that writes its
``commit:`` paths there used to fail. Instead its changed files are handed to
the learnings publisher as one approved hub change: used on the hub at once,
and written to the repository in the publisher's commit, branch and pull
request. A hub in a Git checkout commits and pushes as before.

For every file Hubzoid keeps what it was before the task touched it. The
publisher writes a file only when the repository still has that text, so a
change someone made there meanwhile is never overwritten: the file is left out
and reported.

The record of "before" lives in the hub's state folder and outlives a run
that did not finish, like a dirty working tree: the next run that ends Done
hands over everything since. A file that changed between runs (a deploy put a
newer one there) starts again from what it is now.

Only real files inside the hub are looked at: a link, or anything reached
through one, is never read or published.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

MAX_FILES = 100
MAX_FILE_BYTES = 1_000_000
# The text each file had before is kept for the review screen's before/after.
# Past this the task still publishes, with drift still checked by digest; only
# the "before" text is not shown.
KEEP_FILES = 2_000
KEEP_BYTES = 50_000_000
_SKIP = {".git", ".hubzoid", "__pycache__"}
# On top of what a hub change may never touch: the hub's own settings files,
# the schedule itself and connector settings. A task may write knowledge and
# notes, never what decides how the agent runs.
NOT_FOR_TASKS = re.compile(r"^[^/]+\.ya?ml$|(^|/)(schedule|connectors|\.github)(/|$)", re.I)
BIG = "big:"


def wanted(hub_dir: Path) -> bool:
    """True when the hub has no checkout and publishing points at a repository."""
    from .hub_changes.service import via_publisher
    from .learnings import publisher

    return publisher._toplevel(Path(hub_dir)) is None and via_publisher(Path(hub_dir))


def _base_dir(hub_dir: Path, task) -> Path:
    """One record per task, whoever the run acts as: the files are the hub's.
    Not in the task's scratch folder, which is per person and which the task's
    agent may write."""
    from .datadir import resolve
    from .scheduling import STATE_DIRNAME

    return resolve(Path(hub_dir), f"{STATE_DIRNAME}/schedule-publish/{task.name}")


def _scan(hub_dir: Path, rel_paths: list[str]) -> dict[str, Path]:
    """Every real file under the task's ``commit:`` paths, by hub-relative path.
    Links are not followed and not listed, so nothing outside the hub is read."""
    hub_dir = Path(hub_dir).resolve()
    out: dict[str, Path] = {}

    def take(p: Path) -> None:
        try:
            parts = p.relative_to(hub_dir).parts
        except ValueError:
            return
        if _SKIP.intersection(parts) or p.is_symlink() or not p.is_file():
            return
        if p.resolve() != p:             # some folder on the way is a link
            return
        out["/".join(parts)] = p

    for rel in rel_paths:
        top = hub_dir / rel
        if top.is_symlink():
            continue
        if top.is_file():
            take(top)
            continue
        for folder, dirs, names in os.walk(top, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in _SKIP and not (Path(folder) / d).is_symlink())
            for name in sorted(names):
                take(Path(folder) / name)
    return out


def _sig(path: Path) -> str:
    """What identifies a file's content. A file too large to publish is told
    apart by size and time, never read into memory."""
    from .hub_changes.service import _sha

    st = path.stat()
    if st.st_size > MAX_FILE_BYTES:
        return f"{BIG}{st.st_size}:{st.st_mtime_ns}"
    return _sha(path.read_bytes())


def _sigs(files: dict[str, Path]) -> dict[str, str]:
    return {rel: _sig(p) for rel, p in files.items()}


def _keeps_text(files: dict[str, Path]) -> bool:
    """Whether the "before" text of this task's files is kept (see KEEP_FILES)."""
    if len(files) > KEEP_FILES:
        return False
    total = 0
    for p in files.values():
        total += p.stat().st_size
        if total > KEEP_BYTES:
            return False
    return True


def _keep(base: Path, rel: str, path: Path | None) -> None:
    """Keep (or forget) the text ``rel`` had before the task changed it."""
    copy = base / "files" / rel
    if path is not None and path.stat().st_size <= MAX_FILE_BYTES:
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copy)
    else:
        copy.unlink(missing_ok=True)


def _save(base: Path, before: dict, seen: dict, *, running: bool) -> None:
    base.mkdir(parents=True, exist_ok=True)
    tmp = base / "manifest.json.tmp"
    tmp.write_text(json.dumps({"before": before, "seen": seen, "running": running}), encoding="utf-8")
    tmp.replace(base / "manifest.json")


def _load(base: Path) -> tuple[dict, dict, bool] | None:
    try:
        doc = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
        return dict(doc["before"]), dict(doc["seen"]), bool(doc.get("running"))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def remember(hub_dir: Path, task) -> None:
    """Before a run: note what each file under ``commit:`` is now."""
    base = _base_dir(hub_dir, task)
    files = _scan(hub_dir, task.commit)
    now = _sigs(files)
    keeps = _keeps_text(files)
    kept = _load(base)
    if kept is None or not keeps:
        shutil.rmtree(base / "files", ignore_errors=True)
    if kept is None:
        if keeps:
            for rel, p in files.items():
                _keep(base, rel, p)
        _save(base, now, now, running=True)
        return
    before, seen, running = kept
    # A run that was cut off (the process died) never noted what it left: what
    # differs now is that run's own work, still to be handed over. Otherwise a
    # file that differs was changed outside a run and starts from what it is now.
    if not running:
        for rel in set(now) | set(seen):
            if now.get(rel) != seen.get(rel):
                if rel in now:
                    before[rel] = now[rel]
                else:
                    before.pop(rel, None)
                if keeps:
                    _keep(base, rel, files.get(rel))
    _save(base, before, now, running=True)


def run_ended(hub_dir: Path, task) -> None:
    """After a run that hands nothing over (not Done, or the hand-over was
    refused): what the files are now is the task's own doing, kept for the next run."""
    base = _base_dir(hub_dir, task)
    kept = _load(base)
    if kept is not None:
        _save(base, kept[0], _sigs(_scan(hub_dir, task.commit)), running=False)


def _keys(text: str | None) -> set[str]:
    from .hub_changes.service import SECRET

    return {m.group(0) for m in SECRET.finditer(text or "")}


def hand_over(hub_dir: Path, task, message: str) -> dict | None:
    """After a Done run: queue the changed files for the publisher. Returns the
    hub change, or None when nothing under ``commit:`` changed. Raises
    RuntimeError, with nothing queued, when the files can't be published this way.

    Safe to run twice for one run (a step replayed after a crash): the second
    time finds nothing changed, or the change already waiting."""
    from .hub_changes import service as hc

    hub_dir = Path(hub_dir).resolve()
    base = _base_dir(hub_dir, task)
    kept = _load(base)
    if kept is None:
        raise RuntimeError("There is no record of the files before this run, so its changes can't be "
                           "published. The next run records them.")
    before = kept[0]
    files = _scan(hub_dir, task.commit)
    now = _sigs(files)
    changed = sorted(rel for rel in set(before) | set(now) if before.get(rel) != now.get(rel))
    if not changed:
        _save(base, now, now, running=False)
        return None
    too_big = f"is larger than {MAX_FILE_BYTES // 1000} KB, too large to publish from a task."
    try:
        if len(changed) > MAX_FILES:
            raise RuntimeError(f"The task changed {len(changed)} files; at most {MAX_FILES} are published "
                               "from one run. Narrow `commit:` or split the task.")
        out = []
        for rel in changed:
            if hc.RESERVED.search(rel) or NOT_FOR_TASKS.search(rel):
                raise RuntimeError(f"{rel} can't be published by a task: access, approval and run settings, "
                                   "the schedule, workflow code, tools and secrets are changed by an admin "
                                   "directly.")
            if (now.get(rel) or "").startswith(BIG):
                raise RuntimeError(f"{rel} {too_big}")
            if (before.get(rel) or "").startswith(BIG):
                raise RuntimeError(f"{rel} was larger than {MAX_FILE_BYTES // 1000} KB before this run, so "
                                   "it can't be published from a task.")
            old = base / "files" / rel
            base_text = None
            if rel in before and old.is_file():
                base_text = old.read_bytes().decode("utf-8", errors="replace")
            text = None
            if rel in files:
                data = files[rel].read_bytes()
                if len(data) > MAX_FILE_BYTES:
                    raise RuntimeError(f"{rel} {too_big}")
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    raise RuntimeError(f"{rel} is not a text file. Only text files are published from a task.")
                # An example key the file already had is not news. A key that was
                # not there before is refused, whatever else the file holds.
                if _keys(text) - _keys(base_text):
                    raise RuntimeError(f"{rel} would contain what looks like a password or key. Secrets never "
                                       "go in hub files.")
            out.append({"path": rel, "base_sha": before.get(rel), "base_text": base_text, "text": text})
    except RuntimeError:
        run_ended(hub_dir, task)
        raise
    ch = hc.record_written(hub_dir, title=message, files=out, actor=f"schedule:{task.name}",
                           note="Written by a scheduled task. Its `commit:` paths are set in the hub's files.")
    # What the files are now has been handed over: the next run starts from it.
    if (base / "files").is_dir():
        for rel in changed:
            _keep(base, rel, files.get(rel))
    _save(base, now, now, running=False)
    log.info("schedule[%s] handed %d file(s) to the publisher as hub change #%s", task.name, len(out), ch["id"])
    return ch
