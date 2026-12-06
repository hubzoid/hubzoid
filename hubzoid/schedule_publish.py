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
"""
from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

MAX_FILES = 100
MAX_FILE_BYTES = 1_000_000
_SKIP = {".git", ".hubzoid", "__pycache__"}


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
    """Every file under the task's ``commit:`` paths, by hub-relative path."""
    hub_dir = Path(hub_dir).resolve()
    out: dict[str, Path] = {}
    for rel in rel_paths:
        top = hub_dir / rel
        found = [top] if top.is_file() else sorted(top.rglob("*")) if top.is_dir() else []
        for p in found:
            if p.is_symlink() or not p.is_file():
                continue
            try:
                parts = p.relative_to(hub_dir).parts
            except ValueError:
                continue
            if not _SKIP.intersection(parts):
                out["/".join(parts)] = p
    return out


def _shas(files: dict[str, Path]) -> dict[str, str]:
    from .hub_changes.service import _sha

    return {rel: _sha(p.read_bytes()) for rel, p in files.items()}


def _keep(base: Path, rel: str, path: Path | None) -> None:
    """Keep (or forget) the text ``rel`` had before the task changed it."""
    copy = base / "files" / rel
    if path is not None and path.stat().st_size <= MAX_FILE_BYTES:
        copy.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copy)
    else:
        copy.unlink(missing_ok=True)


def _save(base: Path, before: dict, seen: dict) -> None:
    base.mkdir(parents=True, exist_ok=True)
    tmp = base / "manifest.json.tmp"
    tmp.write_text(json.dumps({"before": before, "seen": seen}), encoding="utf-8")
    tmp.replace(base / "manifest.json")


def _load(base: Path) -> tuple[dict, dict] | None:
    try:
        doc = json.loads((base / "manifest.json").read_text(encoding="utf-8"))
        return dict(doc["before"]), dict(doc["seen"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def remember(hub_dir: Path, task) -> None:
    """Before a run: note what each file under ``commit:`` is now."""
    base = _base_dir(hub_dir, task)
    files = _scan(hub_dir, task.commit)
    now = _shas(files)
    kept = _load(base)
    if kept is None:
        shutil.rmtree(base, ignore_errors=True)
        for rel, p in files.items():
            _keep(base, rel, p)
        _save(base, now, now)
        return
    before, seen = kept
    for rel in set(now) | set(seen):
        if now.get(rel) != seen.get(rel):       # changed outside a run: start from what it is now
            if rel in now:
                before[rel] = now[rel]
            else:
                before.pop(rel, None)
            _keep(base, rel, files.get(rel))
    _save(base, before, now)


def run_ended(hub_dir: Path, task) -> None:
    """After a run that hands nothing over (not Done, or the hand-over was
    refused): what the files are now is the task's own doing, kept for the next run."""
    base = _base_dir(hub_dir, task)
    kept = _load(base)
    if kept is not None:
        _save(base, kept[0], _shas(_scan(hub_dir, task.commit)))


def hand_over(hub_dir: Path, task, message: str) -> dict | None:
    """After a Done run: queue the changed files for the publisher. Returns the
    hub change, or None when nothing under ``commit:`` changed. Raises
    RuntimeError, with nothing queued, when the files can't be published this way."""
    from .hub_changes import service as hc

    hub_dir = Path(hub_dir).resolve()
    base = _base_dir(hub_dir, task)
    kept = _load(base)
    if kept is None:
        raise RuntimeError("There is no record of the files before this run, so its changes can't be "
                           "published. The next run records them.")
    before = kept[0]
    files = _scan(hub_dir, task.commit)
    now = _shas(files)
    changed = sorted(rel for rel in set(before) | set(now) if before.get(rel) != now.get(rel))
    if not changed:
        shutil.rmtree(base, ignore_errors=True)
        return None
    try:
        if len(changed) > MAX_FILES:
            raise RuntimeError(f"The task changed {len(changed)} files; at most {MAX_FILES} are published "
                               "from one run. Narrow `commit:` or split the task.")
        out = []
        for rel in changed:
            if hc.RESERVED.search(rel):
                raise RuntimeError(f"{rel} can't be published by a task: access, approval and run settings, "
                                   "workflow code, tools and secrets are changed by an admin directly.")
            old = base / "files" / rel
            base_text = None
            if rel in before and old.is_file():
                base_text = old.read_bytes().decode("utf-8", errors="replace")
            text = None
            if rel in files:
                data = files[rel].read_bytes()
                if len(data) > MAX_FILE_BYTES:
                    raise RuntimeError(f"{rel} is larger than {MAX_FILE_BYTES // 1000} KB, too large to publish "
                                       "from a task.")
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    raise RuntimeError(f"{rel} is not a text file. Only text files are published from a task.")
                if hc.SECRET.search(text) and not (base_text and hc.SECRET.search(base_text)):
                    raise RuntimeError(f"{rel} would contain what looks like a password or key. Secrets never "
                                       "go in hub files.")
            out.append({"path": rel, "base_sha": before.get(rel), "base_text": base_text, "text": text})
    except RuntimeError:
        run_ended(hub_dir, task)
        raise
    ch = hc.record_written(hub_dir, title=message, files=out, actor=f"schedule:{task.name}",
                           note="Written by a scheduled task. Its `commit:` paths are set in the hub's files.")
    shutil.rmtree(base, ignore_errors=True)
    log.info("schedule[%s] handed %d file(s) to the publisher as hub change #%s", task.name, len(out), ch["id"])
    return ch
