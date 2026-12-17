"""Load AGENTS.md files into Agents SDK Agent objects.

Convention:
  <hub>/AGENTS.md                          -> main agent
  <hub>/agents/<name>/AGENTS.md            -> sub-agent (handoff)

Frontmatter is OPTIONAL. AGENTS.md is a plain markdown file by default.
When frontmatter is missing, defaults are derived:
  name:        main agent  -> the hub folder name
               sub agent   -> the sub-agent's parent folder name
  description: first non-blank, non-heading line of the body (truncated at 200 chars)

Frontmatter schema when present:
  name:        agent identifier (optional)
  display_name: the name people see in the web app, kept as written ("Reports Hub").
               Optional; without it the app shows `name` (a slug like reports-hub
               becomes "Reports Hub").
  description: one-line summary used as handoff trigger for sub-agents (optional)
  model:       optional LiteLLM model id; overrides .env MODEL
  tools:       optional list of tool names (whitelist). Only meaningful on sub-agents
               in v1. The main agent always has the full pre-shipped plus tools_local set
               plus the dynamic load_skill / read_knowledge tools.

Isolated agents (stations), all optional, on sub-agents only:
  isolated:    true makes the agent a station: called from a workflow, with only
               its own instructions and exactly the tools it lists (none when empty).
               It is never loaded as a skill or delegate of the main agent.
  engine:      claude-local, bedrock or codex-local (default: the hub's runtime).
  response_schema: a JSON Schema file in the agent's folder for its result.
  input:       forward (default) or never.
  sandbox:     a sandbox profile for the agent's workspace.
  timeout_seconds: an optional limit on its active time.

Main agent only:
  guardrails:  checks on what people send and what the agent replies
               (hubzoid.guardrails). Refused on a sub-agent, which receives
               work from the main agent, not from people.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from .. import frontmatter
from .._fs import agent_read_refusal
from ..read_once import per_file


class AgentSpec(BaseModel):
    name: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    display_name: str | None = Field(default=None, max_length=80)
    model: str | None = None
    tools: list[str] = Field(default_factory=list)
    # Quick-start prompts shown on the empty new-chat screen as click-to-send
    # buttons. Only honored on the main agent; ignored on sub-agents.
    suggestions: list[str] = Field(default_factory=list)
    # Isolated agents (stations): see the module notes. All optional.
    isolated: bool = False
    engine: str | None = None
    response_schema: str | None = None
    input: str = "forward"
    sandbox: str | None = None
    timeout_seconds: int | None = Field(default=None, ge=1, le=86400)
    # Main agent only: hubzoid.guardrails parses and validates it.
    guardrails: dict | bool | None = None


@dataclass
class LoadedAgent:
    spec: AgentSpec
    instructions: str
    source_path: Path


def display_name(hub_dir: Path, fallback: str | None = None) -> str:
    """The main agent's name for people: ``display_name``, else ``name``, else
    ``fallback`` or the folder name (a broken AGENTS.md still gets a name)."""
    try:
        spec = load_main(Path(hub_dir)).spec
    except Exception:  # noqa: BLE001 — naming never fails a page
        return fallback or Path(hub_dir).name
    return (spec.display_name or "").strip() or spec.name


def load_main(hub_dir: Path) -> LoadedAgent:
    """Load <hub>/AGENTS.md as the main agent.

    name defaults to the hub folder name; description defaults to a derived
    summary from the body. Both can be overridden via frontmatter.
    """
    path = hub_dir / "AGENTS.md"
    if not path.is_file():
        raise FileNotFoundError(
            f"No AGENTS.md at {path}. "
            f"Every hub needs an AGENTS.md at its root."
        )
    reason = agent_read_refusal(hub_dir, path)
    if reason:
        raise ValueError(f"Agent definition refused: {reason}")
    return _with_settings(hub_dir, _load_one(path, default_name=_safe_id(hub_dir.name)))


def _with_settings(hub_dir: Path, loaded: LoadedAgent) -> LoadedAgent:
    """Fill ``{{settings.KEY}}`` from the hub's settings (hubzoid.hubs.settings).
    Every runtime reads instructions through here, so all see the same text."""
    from ..hubs.settings import render
    from ..learnings import view as learned

    loaded.instructions = render(hub_dir, learned.body(hub_dir, loaded.source_path, loaded.instructions),
                                 loaded.source_path)
    return loaded


def load_subagents(hub_dir: Path) -> list[LoadedAgent]:
    """Discover sub-agent definitions under <hub>/agents/.

    Two layouts are supported, matching the skills loader's conventions:

      * Folder layout:  agents/<name>/AGENTS.md  (or agents/<name>/<anything>.md)
      * Flat layout:    agents/<name>.md

    The flat layout is useful for small specialist prompts where a whole
    folder per agent is overkill — the same way `skills/<name>.md` already
    works on the skills side. Folder layout is preferred when the agent
    has supporting files (templates, examples, scripts).
    """
    from .._fs import resolve_bucket
    agents_dir = resolve_bucket(hub_dir, "agents")
    if agents_dir is None:
        return []

    out: list[LoadedAgent] = []
    for child in sorted(agents_dir.iterdir(), key=lambda p: p.name.lower()):
        if child.name.startswith("."):
            continue

        if child.is_dir():
            # Folder layout. Prefer the conventional AGENTS.md; fall back
            # to any *.md if the author named the file differently.
            candidates = [
                child / "AGENTS.md",
                child / "agents.md",
                child / "Agents.md",
            ]
            match = next((c for c in candidates if c.is_file()), None)
            if match is None:
                mds = sorted(child.glob("*.md"))
                if mds:
                    match = mds[0]
            if match is None or agent_read_refusal(hub_dir, match):
                continue
            out.append(_with_settings(hub_dir, _no_guardrails(_load_one(match, default_name=_safe_id(child.name)))))
        elif child.is_file() and child.suffix.lower() == ".md" and not agent_read_refusal(hub_dir, child):
            # Flat layout. The stem becomes the default name; frontmatter
            # `name:` still wins if present (handled in _load_one).
            out.append(_with_settings(hub_dir, _no_guardrails(_load_one(child, default_name=_safe_id(child.stem)))))
    return out


def _no_guardrails(loaded: LoadedAgent) -> LoadedAgent:
    """A sub-agent receives work from the main agent, not from people, so
    guardrails there would never run: refuse them rather than ignore them."""
    if loaded.spec.guardrails is not None:
        raise ValueError(f"{loaded.source_path}: guardrails is set on the main agent's AGENTS.md only, "
                         "where people's messages arrive")
    return loaded


def to_skill(loaded: "LoadedAgent", reason: str = "", *, over_mcp: bool = False):
    """Convert one sub-agent into a LoadedSkill (loaded inline by the main agent).

    A `tools:` whitelist is meaningless for a skill (the main agent owns the
    whole registry), so it is dropped with a log warning if present, naming
    `reason` (``handover.skill_reason``). Over MCP every sub-agent is a skill
    by design (the caller brings its own model), so that path logs at debug:
    its warning was indistinguishable from a real misconfiguration.
    """
    import logging

    from .skills import LoadedSkill, SkillSpec

    log = logging.getLogger("hubzoid.loaders.agents")
    if loaded.spec.tools:
        why = f" because {reason}" if reason else ""
        log.log(
            logging.DEBUG if over_mcp else logging.WARNING,
            "%s: tools whitelist %r is ignored — this agent is loaded as a "
            "skill%s; the main agent owns all tools.",
            loaded.source_path, loaded.spec.tools, why,
        )
    spec = SkillSpec(name=loaded.spec.name, description=loaded.spec.description)
    return LoadedSkill(spec=spec, body=loaded.instructions,
                       source_path=loaded.source_path)


def split_subagents(hub_dir: Path, hub_model: str | None):
    """Partition sub-agents into (skill_agents, delegate_agents) LoadedAgents.

    A sub-agent whose `model:` differs from `hub_model` on the same engine is a
    delegate; everything else is a skill. `hub_model=None` -> all skills (the
    backward-compatible no-delegate view).
    """
    from .. import handover

    skill_agents: list[LoadedAgent] = []
    delegate_agents: list[LoadedAgent] = []
    for loaded in load_subagents(hub_dir):
        if loaded.spec.isolated:
            continue   # a station: called from workflows, never a skill or delegate
        if handover.classify(loaded.spec.model, hub_model) == "delegate":
            delegate_agents.append(loaded)
        else:
            skill_agents.append(loaded)
    return skill_agents, delegate_agents


def _load_one(path: Path, *, default_name: str) -> LoadedAgent:
    spec, body = _parse(path, default_name)
    # Each caller gets its own spec: the parse is shared until the file changes.
    return LoadedAgent(spec=spec.model_copy(deep=True), instructions=body, source_path=path)


@per_file
def _parse(path: Path, default_name: str) -> tuple[AgentSpec, str]:
    """(spec, body) of one agent file, parsed again only when it changes:
    every request that names the hub's agent reads AGENTS.md (hubzoid#207)."""
    fm, body = frontmatter.read(path)
    if not body:
        raise ValueError(f"{path} has no body. Write instructions in the file.")

    # Fill in optional fields with derived defaults so plain markdown works.
    fm = dict(fm)
    fm.setdefault("name", default_name)
    fm.setdefault("description", _derive_description(body, default_name))

    try:
        spec = AgentSpec(**fm)
    except ValidationError as exc:
        raise ValueError(
            f"{path}: invalid frontmatter. {exc.errors()[0]['msg']} "
            f"(field: {'.'.join(str(p) for p in exc.errors()[0]['loc'])})"
        ) from exc
    return spec, body


def _safe_id(name: str) -> str:
    """Turn an arbitrary folder name into a clean identifier."""
    out = re.sub(r"[^A-Za-z0-9_\-]+", "-", name.strip().lower())
    out = re.sub(r"-+", "-", out).strip("-")
    return out or "agent"


def _derive_description(body: str, fallback_name: str) -> str:
    """Pick the first non-blank, non-heading line as a one-line description."""
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            continue
        # Strip leading markdown decorators.
        line = re.sub(r"^[>*\-]+\s*", "", line)
        if line:
            return line[:200]
    return f"Agent: {fallback_name}."
