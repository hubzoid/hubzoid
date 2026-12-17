"""Skill tools: list available skills, load a skill body on demand.

This is the progressive-disclosure pattern from the AGENTS.md / SKILL.md
ecosystem. The agent sees a short menu of skills and only loads the body
when relevant.
"""
from __future__ import annotations

from .._tool import tool


def make(ctx) -> list:
    skills = {s.spec.name: s for s in ctx.skills}

    def _menu() -> str:
        if not skills:
            return "(no skills in this hub)"
        rows = [f"- {s.spec.name}: {s.spec.description}" for s in ctx.skills]
        return "\n".join(rows)

    @tool
    def list_skills() -> str:
        """List every skill (playbook) available in this hub.

        Call it when a task may have a set way of being done here, then load
        the matching skill with load_skill and follow it.

        Returns:
            Markdown bullet list of `name: description`.
        """
        return _menu()

    @tool
    def load_skill(name: str) -> str:
        """Load the full body of a skill by name.

        Find names with list_skills. Load a skill before doing the task it
        covers, and follow its steps.

        Args:
            name: The `name` from the skill's SKILL.md frontmatter.

        Returns:
            The markdown body of the skill, or an error if not found.
        """
        s = skills.get(name)
        if s is None:
            return (
                f"[load_skill: no skill named {name!r}. "
                f"Available:\n{_menu()}]"
            )
        return _live_body(s)

    def _live_body(s) -> str:
        """The skill as it reads now: its file with approved learnings applied, so an
        approval reaches an open chat on its next call without a rebuild."""
        hub_dir = getattr(ctx, "hub_dir", None)
        path = getattr(s, "source_path", None)
        if hub_dir is None or path is None:
            return s.body
        try:
            from pathlib import Path

            from .. import frontmatter
            from ..hubs.settings import render
            from ..learnings import view as learned

            if not Path(path).resolve().is_relative_to(Path(hub_dir).resolve()):
                return s.body   # a core skill: not the hub's to learn into
            _fm, raw = frontmatter.read(Path(path))
            text = render(hub_dir, learned.body(hub_dir, path, raw), path)
            from .._request_ctx import record_read

            record_read(hub_dir, path, text)
            return text
        except Exception:  # noqa: BLE001 - the loaded copy still serves
            return s.body

    return [list_skills, load_skill]
