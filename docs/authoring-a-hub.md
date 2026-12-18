# Authoring a hub

A hub is one folder. `hubzoid init my-hub` writes this shape with every folder
in place. The shape:

```
my-hub/
├── .env                          keys + model id (gitignored)
├── AGENTS.md                     main agent: prompt + frontmatter
├── agents/<name>/AGENTS.md       sub-agent (handoff target)
├── skills/<name>/SKILL.md        playbook loaded on demand
├── knowledge/<topic>.md          long-form domain content
├── connectors/.mcp.json          optional MCP servers
├── tools_local/*.py              optional custom Python tools
└── output/                       runtime-managed
```

Folder names are flexible. `Skills/`, `skill/`, `Skill/` all work.

## `AGENTS.md`. required

The hub's "main agent". A plain markdown file. Frontmatter is optional.

The simplest form is just markdown:

```markdown
You are a helpful, concise assistant. Reply in under 4 sentences.
```

With no frontmatter, `name` defaults to the hub folder name and
`description` is derived from the first non heading line of the body.

If you want to control them explicitly, add a YAML frontmatter block:

```markdown
---
name: my-bot                                 # optional; shown in /v1/models
description: A helpful, concise assistant.   # optional; used as handoff trigger for sub agents
model: openrouter/anthropic/claude-haiku-4.5 # optional; used when .env MODEL is unset
---

Body is the system prompt. Anything here goes verbatim into the agent's
`instructions`.
```

## Sub-agents

Drop folders under `agents/`. Each folder needs an `AGENTS.md`:

```markdown
---
name: researcher
description: When the user wants a researched brief.   # used as handoff trigger
tools: [web_search, http_get, read_knowledge, write_artifact]
model: claude-local/haiku   # optional: a different model on the hub's engine
---

You are the researcher sub-agent. ...
```

`tools:` is a whitelist over the combined registry of pre-shipped +
`tools_local/` tools. It scopes a **delegate** (see below); for a plain
inline sub-agent it is ignored (the main agent owns all tools).
`hubzoid doctor` (check `agents.mode`) lists each sub-agent, says whether it
runs on its own, and warns when a `model:` or `tools:` line is ignored and
why. A `tools:` list limits only that sub-agent; for limits that hold whoever
asks, use `restricted/` and [access management](access-management.md).

When `description` reads like a "when" sentence, the main agent uses it to
decide when to reach for this sub-agent. Make it specific to avoid wrong
routing.

### Files the agent can hand back

Every agent can save files the user downloads from the chat. They land in the
chat's documents, with versions, like anything else the agent writes.

- `write_artifact(filename, content)`: text files, such as CSV, JSON, Markdown or HTML.
- `make_excel(filename, sheets)`: an .xlsx. Each sheet is `{name, rows}` and the
  first row is the header. Cells are text, numbers, true/false, null or
  `{"date": "YYYY-MM-DD"}`. There are no formulas: text starting with `=` stays
  text, so the agent works out totals itself.
- `make_pdf(filename, markdown)` and `make_word(filename, markdown)`: a .pdf or
  .docx from Markdown headings, paragraphs, lists, tables, **bold** and
  *italic*. Images, links and HTML are shown as plain text. The PDF font
  covers Latin text, including accents, €, £ and dashes. For other scripts,
  such as Greek, Cyrillic, Devanagari or Arabic, `make_pdf` says so and the
  agent uses `make_word` instead.

Over MCP they save into the person's own file space, with a download link ([MCP server](mcp-server.md)).

### Sub-agent models (delegation)

A sub-agent is loaded inline by the main agent (as a skill) by default. If
its frontmatter declares a `model:` that **differs** from the hub's model
*on the same engine*, it instead becomes a **delegate**: the main agent
calls it as a subagent running on that model, waits for its answer within
the same turn, and continues — the main agent stays in control the whole
time. This is the same on every backend (on Claude, background sub-agents
are switched off for this). A delegate does not see the conversation, so the
main agent briefs it with everything it needs.

- claude-local hub + `model: claude-local/opus` sub-agent → delegate on Opus.
- OpenAI/LiteLLM hub + a different LiteLLM `model:` → delegate on that model.
- Same model as the hub, a different *engine* (e.g. an `openrouter/...`
  model inside a claude-local hub), or no `model:` → stays an inline skill,
  and its `tools:` list does not apply. `hubzoid doctor` says which.
- Over MCP every sub-agent is offered as a skill: the MCP client brings its
  own model.

A delegate's `tools:` whitelist scopes which hub tools it may use. If the
delegate's model needs a provider key that is missing, it falls back to an
inline skill so the hub still boots.

## Skills

Skills are playbooks. The main agent sees a `load_skill` tool whose menu is
the list of skill names + descriptions. It loads the body only when needed.

```markdown
---
name: summarize
description: Three-bullet summary of a document.
---

When asked to summarize:
1. ...
```

## Knowledge

Long-form content. The main agent sees `list_knowledge` + `read_knowledge`.

```markdown
---
name: jexl_expressions
description: JEXL syntax reference.
keywords: [jexl, validation, expression]
---

# JEXL Expressions
...
```

If frontmatter is missing, the filename stem becomes the name and a
generic description is used.

## Custom tools

```python
# tools_local/my_tool.py
from hubzoid import tool

@tool
def lookup_order(order_id: str, include_items: bool = False) -> dict:
    """Look up an order by ID."""
    return {"id": order_id, "status": "shipped"}
```

`@tool` makes only arguments without a default required, so every runtime
(Claude, Codex, an API model, MCP clients) can leave the optional ones out.
The docstring is what the model reads: say when to use the tool, and describe
each argument under `Args:`. A tool that only reads can say so with
`lookup_order = declare(lookup_order, "read")` (`from hubzoid.tool_classes
import declare`), so assistants connected over MCP see it as read-only
([tool hints](mcp-server.md#tool-hints)).
A tool written with `from agents import function_tool` still loads, but its
schema marks every argument required. `hubzoid doctor` names such tools.

Files starting with `_` are ignored. Reference the tool by its function name
in a sub-agent's `tools:` list.

## MCP connectors

`connectors/.mcp.json`:

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["@modelcontextprotocol/server-filesystem", "./workspace"]
    }
  }
}
```

`${VAR}` references are resolved against the environment at boot.

These servers serve everyone who uses the agent. Settings lists them
read-only under the agent's Connectors. Remote servers that each person signs
in to, or that use one company key, are added in Settings instead. See
[MCP connectors](mcp.md).

## Evals

One markdown file per behavioural check, under `evals/`. The filename is the
case name; everything in frontmatter is optional.

```markdown
---
contains: ["14 days"]
expect_tools: [read_knowledge]
forbid_tools: [http_get]
# schedule: "0 6 * * 1"     # run itself weekly inside `hubzoid run`
---
## Prompt
What is the refund window for a cancelled program?

## Criteria
States 14 days. Does not invent an exception process.
```

A `## Criteria` section is what turns the model judge on — there is no
separate flag. The judge grades against this hub's own `AGENTS.md`, so rules
you wrote there are enforced without restating them here.

```
hubzoid eval run <hub>              # exit code is the CI gate
hubzoid eval run <hub> --no-judge   # skip grading (the agent still runs)
```

Full reference: [evals.md](evals.md).

## `.env`

```bash
OPENROUTER_API_KEY=sk-or-v1-...
MODEL=openrouter/anthropic/claude-haiku-4.5   # unset => defaults to claude-local (Claude Agent SDK, Sonnet)

# Optional knobs:
BRIDGE_API_KEYS=dev               # first key is what the UI sends
MODEL_LABEL=                      # what /v1/models shows; blank = derive from AGENTS.md name
PORT=3080                         # UI port
BRIDGE_PORT=8000                  # bridge port
HTTP_ALLOWLIST=                   # comma-separated hostnames for http_get
HUBZOID_HTTP_GET_PRIVATE_HOSTS=   # private/local hosts http_get may reach (public only by default)
HUB_LOG_LEVEL=info                # info | debug | warning
```
