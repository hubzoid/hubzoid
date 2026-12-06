"""Memory, Learnings and Dreaming: how a hub learns from the people who use it, with review."""
from __future__ import annotations

from pathlib import Path


def read_text(hub_dir: Path | str, path: Path | str) -> str | None:
    """A hub file as the agent reads it: the text on disk with the approved
    learnings for that file applied. For a hub's own tools that read a
    knowledge or skill file themselves, so they follow newly approved rules too.

    ``path`` is inside the hub (relative to it, or absolute). Returns None when
    there is no such file. A new topic that so far exists only as an approved
    learning is returned as the file the publisher will write. If Learnings
    can't be read, the text on disk is returned."""
    from . import view

    hub_dir = Path(hub_dir)
    rel = view.rel_path(hub_dir, path)
    if rel is None:
        return None
    file = hub_dir / rel
    try:
        raw = file.read_text(encoding="utf-8") if file.is_file() else None
    except (OSError, UnicodeDecodeError):
        return None
    try:
        if raw is None:
            return view.virtual_files(hub_dir).get(rel)
        items = view.approved_for(hub_dir, rel)
        return view.full_file(raw, items)[0] if items else raw
    except Exception:  # noqa: BLE001 - a tool still gets the file
        return raw
