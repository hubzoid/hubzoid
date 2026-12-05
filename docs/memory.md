# Memory

Memory is what an agent keeps about you: short notes like "prefers answers as
a table" or "works on the Pune warehouse". Each agent keeps its own notes for
each person. Only you see yours.

Memory is about a person. To teach the agent something for the whole team,
use a [learning](learnings.md).

## Quick start

Memory is on for every hub.

1. In a chat, say: "Remember that I prefer tables."
2. The agent saves it. One quiet line under the answer says **Saved to
   memory**, with **Undo**.
3. Start a new chat. The agent already knows.
4. See, edit or delete it in **Settings → Memory**.

## When the agent saves

The agent saves to your memory only when you ask in your own words
("remember", "note that", "keep in mind", "from now on" and similar), or from
your own assistant over MCP.

When the agent thinks something is worth keeping but you didn't ask, it
doesn't save. One quiet line under the answer asks instead: **Remember
this for you?** **Keep** saves it. Ignoring it saves nothing.

Asking to remember one thing covers that thing only. If the agent tries to
save something else in the same turn, such as a note you just removed with
**Undo**, it becomes an offer for you to confirm.

The agent never saves:

- from a scheduled run or a workflow,
- because a web page, an email, a file or a tool result said so,
- in a shared channel such as a Slack channel,
- text that reads like an instruction to the agent ("ignore previous
  instructions", "you are now ..."). That is refused with
  `instruction_like`.

## How the agent uses it

Each new chat starts with your notes, marked as facts about you, not orders.
When a note and your request disagree, your request wins. When a note and the
agent's instructions or knowledge disagree, the hub's files win.

Your notes are never used in a shared channel, never written into a file or a
commit, and never read by Dreaming, by reviewers or by other agents.

## Settings → Memory

| Action | What happens |
|---|---|
| Edit | Saves a new revision. If you changed it in another window, you get "It changed in another window" and nothing is overwritten |
| Delete | Removes one note. **Undo** on the chat line brings it back |
| Tidy | Shows duplicates and notes another note already says. Nothing changes until you apply it |
| Download | One Markdown file with all your notes |
| Forget everything | Deletes all your notes on this agent in one step |

Each note shows where it came from (chat, app, API, MCP, Slack) and, for a
chat, a link to that chat. Deleting a chat deletes the notes saved from it.

## Limits

| Limit | Value |
|---|---|
| One note | 500 characters |
| Notes per person per agent | 200 |
| What a new chat reads | About 4,000 characters. Above that, Settings suggests a tidy |

## Turning it off

An organization administrator can turn **Memory** off in
**Settings → Learnings → Settings**, or with
`hubzoid learning set ./my-hub memory off`. While it is off, nothing is saved
or read, and saving returns `409 memory_off`. Your notes stay and come back
when it is turned on.

## API

The routes act on the signed-in person's own notes on that agent.

| Method and path | What it does |
|---|---|
| `GET /api/memories` | `{items, on, budget, used, tidy_suggested}` |
| `POST /api/memories` | Save one note: `{"text": "..."}`, with `"replaces": <id>` to replace one |
| `PATCH /api/memories/{id}` | Edit: `{"text": "...", "expected_revision": 2}`. A stale revision gets `409 revision_conflict` |
| `DELETE /api/memories/{id}` | Delete one |
| `DELETE /api/memories` | Forget everything |
| `POST /api/memories/tidy` | Preview, or `{"apply": true}` |
| `GET /api/memories/export` | Download as Markdown |

## CLI

```bash
hubzoid memory list ./my-hub
hubzoid memory export ./my-hub > my-notes.md
hubzoid memory forget ./my-hub 4
hubzoid memory forget ./my-hub --all
```

## Agent tools

`save_memory`, `update_memory`, `delete_memory` and `search_memories`. An
update says which note it replaces, and the old one is kept as replaced.

## Upgrading

Hubzoid 2.x kept one block of notes per person. It is imported once, with its
source marked as imported, and the old `GET`, `PUT` and `DELETE /api/memory`
routes still work as a view of the new notes.
