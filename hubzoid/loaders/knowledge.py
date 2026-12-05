"""Discover knowledge/*.md under <hub>/knowledge/.

Each file is a single markdown document. Frontmatter is optional:
  name:        topic identifier (defaults to filename stem)
  description: shown in the read_knowledge / list_knowledge menus
  keywords:    optional list of search hints
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from .. import frontmatter
from .._fs import agent_read_refusal, resolve_bucket

log = logging.getLogger("hubzoid")


@dataclass
class LoadedKnowledge:
    name: str
    description: str
    keywords: list[str] = field(default_factory=list)
    body: str = ""
    source_path: Path | None = None


def load_all(hub_dir: Path) -> list[LoadedKnowledge]:
    kdir = resolve_bucket(hub_dir, "knowledge")
    out: list[LoadedKnowledge] = []
    if kdir is None:
        return _with_virtual(hub_dir, out)

    for path in sorted(kdir.rglob("*.md"), key=lambda p: p.as_posix().lower()):
        if path.name.startswith(".") or path.name.lower() == "_index.md":
            continue
        if agent_read_refusal(hub_dir, path):
            continue
        # Isolate per-file failures: one malformed doc (e.g. broken YAML
        # frontmatter) must never blank the whole knowledge scan — skip and
        # log it, keep every good doc.
        try:
            fm, body = frontmatter.read(path)
        except Exception as exc:  # noqa: BLE001 — a bad file must not kill the load
            log.warning("knowledge: skipping unreadable %s: %s", path, exc)
            continue
        # Approved learnings for this file, applied to its body (the combined view).
        from ..learnings import view as learned

        body = learned.body(hub_dir, path, body)
        name = str(fm.get("name") or path.stem)
        desc = str(fm.get("description") or f"Knowledge document: {path.stem}.")
        kw = fm.get("keywords") or []
        if isinstance(kw, str):
            kw = [kw]
        out.append(
            LoadedKnowledge(
                name=name,
                description=desc,
                keywords=[str(k) for k in kw],
                body=body,
                source_path=path,
            )
        )
    return _with_virtual(hub_dir, out)


def _with_virtual(hub_dir: Path, out: list[LoadedKnowledge]) -> list[LoadedKnowledge]:
    """Add notes that exist only as approved learnings (a new topic the
    publisher has not written yet), so they are used on the next turn."""
    try:
        from ..learnings import view as learned

        virtual = learned.virtual_files(hub_dir)
    except Exception as exc:  # noqa: BLE001 - the files alone still serve the agent
        log.warning("knowledge: approved learnings unavailable: %s", exc)
        return out
    taken = {k.name for k in out}
    for rel, text in sorted(virtual.items()):
        import yaml

        front, body = learned.split_frontmatter(text)
        try:
            fm = yaml.safe_load(front.strip().strip("-")) or {}
        except Exception:  # noqa: BLE001
            fm = {}
        name = str(fm.get("name") or Path(rel).stem)
        if name in taken:
            continue
        out.append(LoadedKnowledge(name=name, description=str(fm.get("description") or name), keywords=[],
                                   body=body.lstrip("\n"), source_path=Path(hub_dir) / rel))
    return out
