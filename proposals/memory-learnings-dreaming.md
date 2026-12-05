# Memory, Learnings and Dreaming

Status: approved by the founder on 5 December 2026 (plan Revision 10, HubzoidAgent
`roadmap/memory-learning-plan-2026-12-03.html`). This proposal maps that plan onto the
SDK as it is on `origin/main` 60ff6b39 and adds the testing plan. Built on
`feat/memory-learning`.

## Problem

Today a hub cannot learn from the people who use it in a way that is safe and
reviewable.

* `remember` (hub_changes/tools.py) proposes a file edit under `knowledge/_learned/`.
  It only works when in-app editing is on, only for `curator` holders, and an
  approved edit is a local file write and commit. A hub built into an image loses it
  on the next deploy, and a hub with a protected branch can never take it.
* Personal memory is one 4000 character block per person (`personal_memory.py`).
  It cannot say where a line came from, cannot forget by source, is used in shared
  Slack channels, and has no history.
* Ratings exist (`chat/feedback.py`) but nothing turns repeated corrections into
  an improvement, and nobody can see which file an answer leaned on.
* Nobody can review what went wrong across chats without reading other people's
  chats with no record of it.

## Why now

The founder approved the design on 5 December 2026 after two Codex reviews and a
check against Agno, Mastra, OpenClaw and Hermes. Hubzoid's promise is "the Hub
improves through experience, with control over what is remembered".

## What should happen

Five parts, each complete by itself.

1. **Learnings and shared review.** Anyone who uses an agent can suggest a learning
   (a rule and why, as Markdown). A reviewer approves it once. It works on the next
   turn everywhere (web chat, Slack, MCP) because the agent reads one combined view:
   the hub's file with the approved learnings applied. A publisher with no model
   call then writes approved learnings into the hub's files and pushes one commit as
   Hubzoid. Nothing is lost on a restart because the database is the source.
2. **Memory you control.** Each person's memory is short Markdown entries per
   agent, with where each came from. Download, delete all, forget by source, never
   in shared channels, editable over API and MCP. The agent can search the person's
   own earlier chats.
3. **Signals and offers.** Corrections, ratings, regenerates and undos are recorded
   on the run. The agent offers in its own answer to save a correction, and what a
   tap does depends on the person's access. "Based on" shows which files an answer
   read. People can opt out. Retention and erasing one person's data.
4. **Dreaming.** An optional run (weekly when on, or on request) reads signals and
   eligible chats, groups them into topics, and proposes learnings for review. It
   never decides and never reads Memory.
5. **Reviewing conversations.** A permission an organization administrator grants
   per agent, announced in every chat, read only, every read logged before it is
   shown.

### Peers, point by point

| Point | Agno | Mastra | OpenClaw | Hermes | Hubzoid |
|---|---|---|---|---|---|
| Personal memory store | `user_memory` rows in DB (`learn/stores/user_memory.py`) | working memory, a Markdown block or schema, off by default | `MEMORY.md` file per agent | `memory` tool writing `MEMORY.md` and `USER.md` | Rows in the hub DB, short Markdown entries, per person per agent |
| Who writes memory | the agent, mode ALWAYS or AGENTIC | the agent via `updateWorkingMemory` | the agent via file edit | the agent via tool, with a nudge every N turns | the agent via tool, the person via app, API, MCP |
| Shared learnings | `learned_knowledge` store, off by default | none built in | skills written by the agent | skills the agent creates, auto | Learnings in DB, reviewed, combined view, published to files |
| Review before shared | none | none | none | none | always reviewed, one tap for a reviewer |
| Background pass | none | Observational memory (background compression) | `dreaming` in memory-core (light, REM, deep phases) | none | Dreaming, off by default, proposes only |
| Defaults | `learning=True` turns on profile and memory | memory on, working memory off | memory on | memory on | Memory, Learnings, offers, signals, publishing on, Dreaming off |
| Search past chats | session search | semantic recall, off by default | `memory_search` | `session_search` | `search_chats` over the existing full-text index |

## Operations and credentials

Enforced in the service, never in a prompt. "Manager" is `manage_access` on the hub.
"Owner" is an organization administrator or the local owner. "Reviewer" is a manager
or a holder of `review_learnings`.

| Operation | Who may | Credential kinds | Refused when |
|---|---|---|---|
| Suggest a learning | anyone with `use_hub` (owner can limit to `curator`) | session, personal key, MCP OAuth, Slack identity | Learnings off, unattended run, outside content origin |
| Approve a knowledge learning | reviewer | session or Slack identity of that person, never an API key | right lost since, digest changed |
| Approve a skill, sub-agent, AGENTS.md or prompt learning | manager | same | same |
| Approve own suggestion | reviewer, one step | same | |
| Retire, reverse, edit by id | suggests a reviewed change | same as suggest | |
| Change the six switches | owner | session, CLI as local owner | API key |
| Publish now | manager | session, CLI | |
| Read Memory | that person only, or their own assistant (personal key, MCP OAuth) | | another person, Dreaming, any reviewer |
| Read signals | reviewer, cleaned | | |
| Run Dreaming | owner, or any person on their own chat ("review this chat") | | Dreaming off for team chats |
| Grant `review_conversations` | organization administrator only (`delegate_grantable=False`) | session | delegate, holder |
| Read others' chats | holder of `review_conversations` | session, personal key, MCP OAuth | log write fails, permission removed |
| Erase a person | owner | session, CLI | |

Every refusal is a row in the activity log with the credential's reference.

## Data model (operational store, migrations op_0100 to op_0104)

All new tables, additive. Old code keeps running during a deploy.

* `hz_learnings`: id, hub_id, path, kind (add, correct, remove, new), title,
  find_text, new_text, why, level (knowledge, manager), status (pending, approved,
  rejected, retired, expired, withdrawn), revision, digest, proposed_by,
  proposed_via, origin, conversation_id, message_id, decided_by, decided_at,
  end_date, flags_json, source (person, dreaming, offer), undoes, joined_into,
  created_at, updated_at.
* `hz_learning_revisions`: learning_id, revision, find_text, new_text, by, at.
* `hz_learning_settings`: hub_id, key, value, updated_by, updated_at.
* `hz_learning_events`: the activity log. id, hub_id, at, actor, via, credential,
  action, kind, target, refused, detail_json. Insert only.
* `hz_learning_publish`: one row per publish attempt: id, hub_id, state (queued,
  running, pushed, committed, blocked, failed), target, branch, commit_sha, items_json
  (id, revision, digest, path), problem, started_at, finished_at.
* `hz_message_origin`: message_id, conversation_id, author, via, own_words (0 or 1),
  outside (0 or 1), at. Old messages have no row and read as unknown.
* Build 2: `hz_memories`: id, hub_id, account_id, email, text, origin, conversation_id,
  message_id, status (active, replaced, deleted), replaced_by, revision, created_at,
  updated_at. The old `hz_personal_memory` block is imported once per person with
  origin `unknown` and then emptied.
* Build 3: `hz_signals`, `hz_offers`, `hz_run_reads`, `hz_signal_optouts`.
* Build 4: `hz_dream_runs`, `hz_dream_findings`, `hz_dream_topics`.
* Build 5: `hz_review_log`.

## Modules

* `hubzoid/learnings/store.py`: tables, row helpers.
* `hubzoid/learnings/settings.py`: the six switches. Defaults: memory, learnings,
  offers, signals, publishing on, dreaming off. Signals starts from
  `chat.feedback.enabled`. Every change logged with before and after.
* `hubzoid/learnings/log.py`: the activity log (sync insert, never dropped).
* `hubzoid/learnings/checks.py`: shape (a rule and why, at most 2000 characters),
  invisible characters refused, secrets refused, personal data flagged (phone, email,
  card), locked paths (hub_changes.RESERVED), frontmatter run settings protected
  (only bodies change), overlap with the proposer's own memory warned privately.
* `hubzoid/learnings/view.py`: the combined view. For a file and its text, apply
  every approved learning for that path in id order. A learning is *live* when its
  find text is in the file exactly once (correct, remove) or its text is not there yet
  (add). It is *published* when the file already holds the result. It *needs review*
  when neither is true. Worked out from the text each time, nothing stored.
* `hubzoid/learnings/service.py`: suggest, search, decide, retire, reverse, edit,
  expire, local owner approval, joining of matching proposals, try it.
* `hubzoid/learnings/publisher.py`: scratch clone, apply the view, diff check, commit
  as Hubzoid, normal push, publish branch, fast-forward of a clean hub folder, local
  commit when there is no remote, receipts, recovery. One time limit on every Git
  call, a one-time askpass helper for the key, cleaned output. Approved hub changes go
  through it when publishing is on.
* `hubzoid/learnings/tools.py`: `save_learning`, `search_learnings`,
  `change_learning` (edit, retire, reverse), `remember` kept as an old name.
* `hubzoid/learnings/routes.py`, `cli.py`: API and `hubzoid learning`, `hubzoid
  learnings`.
* `hubzoid/memories.py` (build 2), `hubzoid/signals/` (build 3), `hubzoid/dreaming/`
  (build 4), `hubzoid/chat_review.py` (build 5).

Hook points that read through the combined view: `loaders/knowledge.load_all`,
`loaders/skills` bodies, the main instructions (`AGENTS.md`), delegates,
`mcp_server._instructions` and its skill tools, `tools/knowledge.py` (live),
`tools/skills_tool.py` (live per call), `hub_changes.service.read_text` (raw, with a
notice that learnings apply). `learnings.revision(hub_dir)` joins `config_digest` so
an open chat starts a fresh native context when an approved learning changes, and
gets a one-line note of what changed.

## API

* `GET/PUT /api/learning/settings`
* `GET /api/learnings?status=` · `GET /api/learnings/{id}` · `POST /api/learnings`
* `POST /api/learnings/{id}/decision` {decision, revision, digest, note}
* `POST /api/learnings/{id}/change` {action: edit|retire|reverse, new_text}
* `POST /api/learnings/{id}/try` {question}
* `POST /api/learnings/publish` · `GET /api/learnings/publish`
* `GET /api/learnings/history` · `GET /api/learnings/history/export`
* Build 2: `GET/POST /api/memories`, `PATCH/DELETE /api/memories/{id}`,
  `GET /api/memories/export`, `DELETE /api/memories`, `POST /api/memories/tidy`.
* Build 3: `GET /api/signals`, `DELETE /api/signals/{id}`, `PUT /api/signals/opt-out`,
  `POST /api/learnings/{id}/check`, `POST /api/people/erase` (preview, confirm).
* Build 4: `POST /api/dreaming/run` {dry_run, since, conversation_id, focus},
  `GET /api/dreaming/runs`, `GET /api/dreaming/runs/{id}`, `POST /api/dreaming/runs/{id}/cancel`.
* Build 5: `GET /api/review/conversations`, `GET /api/review/conversations/{id}`,
  `GET /api/review/log`, `GET /api/review/log/export`.

## CLI

`hubzoid learning status | set <switch> on|off` · `hubzoid learnings list | show |
suggest | decide | publish | history | export` · `hubzoid memory list | export | forget`
(local owner only) · `hubzoid signals list` · `hubzoid dreaming run | status | explain`
· `hubzoid review conversations | log`.

## MCP

Learnings: `save_learning`, `search_learnings`. Memory (personal credential):
`list_memories`, `save_memory`, `update_memory`, `delete_memory`. Signals:
`list_signals`. Dreaming: `run_dreaming`, `dreaming_status`. Review:
`list_conversations`, `read_conversation` (holders only, logged).

## UI (matches the existing Settings pages and HubChangeCard)

* Settings, Learnings: the six switches card, the inbox (learnings and hub changes in
  one list), a learning detail with diff, Try it, approve or reject, History with
  export, publish status. The Dreaming nudge on the card.
* The chat card for a learning, the same card as a hub change.
* Settings, Memory: entries list with origin, edit, delete, download, delete all,
  tidy preview.
* Under an answer: "Noted as a correction" with Remove, the offer line, Based on.
* Settings, Conversations (holders only), with the notice in every chat while anyone
  holds the permission.
* Each part shows only when its switch is on.

## End-to-end setup

1. `pip install hubzoid` (this branch, editable), `hubzoid init ./hub`, then `git init`
   in the hub folder (init will offer it).
2. `hubzoid run ./hub` and open the web app. Learnings, Memory, offers, signals and
   publishing are on. Dreaming is off with a card to turn it on.
3. For a remote: the hub folder's `origin` is used. For a hub built into an image set
   `HUBZOID_LEARNINGS_REPO` and `HUBZOID_LEARNINGS_TOKEN` as deployment settings (an
   operator setting, never a feature switch).
4. `hubzoid learning status ./hub` shows the switches, the database in use and where
   learnings publish.

## Scope and non-goals

No vector store, no memory library, no graph. No autonomous change without review.
No second version: what belongs here is built now. Linear is not updated.

## Testing plan

Focused tests only on the laptop (the full suite runs in CI). Each module gets its
own test file under `tests/`:

* `test_learnings_view.py`: live, published, needs review for each kind, overlapping
  learnings in id order, frontmatter untouched, raw read notice.
* `test_learnings_service.py`: suggest refused when off, unattended refused, outside
  origin refused, invisible characters refused, secret refused, phone flagged, locked
  path refused, run settings protected, levels (knowledge vs skill), API key cannot
  decide, digest mismatch refused, own suggestion in one step, expiry after 30 days,
  joining of matching proposals, local owner approval with undo, every refusal logged.
* `test_learnings_settings.py`: defaults, feedback.enabled seeds signals, log with
  before and after, only the owner may change.
* `test_learnings_publisher.py` (`slow`, real Git): push to a bare remote, another
  commit landed in between, clean folder fast-forwards, dirty folder untouched, no
  remote makes a local commit, no right to push shows Blocked and the learning still
  applies, crash between commit and push recovers without a second commit, protected
  branch uses the publish branch, a reversed learning leaves the publish branch, the
  key never appears in argv or logs, hub changes queued then published, cancel before
  publish writes nothing.
* `test_learnings_hooks.py`: knowledge read, skill load, AGENTS.md instructions and
  MCP instructions all carry an approved learning on the next call, config_digest
  changes.
* `test_memories.py`: rows, import of the old block once, forget by source, download,
  delete all, tidy preview, shared channel refused, other agent absent, other person
  refused, replaced not applied.
* `test_search_chats.py`: own chats only, time filter, window limit, refused in a
  shared channel.
* `test_signals.py`: correction recorded and removed, opt-out, excluded channel,
  denied permission not a signal, retention purge keeps kind and time, offers limited
  and muted, a tap's effect by access.
* `test_erasure.py`: preview lists everything, erase, restore of an older backup
  applies the erasure list.
* `test_dreaming.py`: incidents need own words, min people and incidents, rerun after
  crash does not propose twice, rejected topic remembered, one correction reports
  "1 of 3", opted-out and temporary chats skipped, Memory never read, findings
  anonymized, planner output validated against exact passages.
* `test_chat_review.py`: refused without the grant, log row written before data,
  log failure returns nothing, temporary and opted-out excluded, delegate cannot
  grant, removal stops at once.

End-to-end on a copy of `HubzoidTestHub/test-hub` with a local bare Git remote,
the bridge and `npm run dev`, screenshots of each case in the plan's proof lists:
switches card, a teammate suggestion, reviewer approval, next answer uses it, publish
commit in the remote, Blocked with no push right, needs review, Try it, a skill
correction only a manager can approve, an API key refused, History, Memory entries
with origin, forget by source, offers and Based on, Dreaming dry run and run, the
Conversations page with the log and the notice.

## Codex review, 5 December 2026 (gpt-6.1-sol, high)

24 findings. Verified against the code and taken, with how:

1. A decision needs proof of a person: `decide()` takes `human` from the route's own
   check (`hitl.routes.human_only`), never from arguments. Tools never decide. The local
   owner rule approves in the turn only for the local credential, a present person and a
   message of their own words.
2. The level follows the resolved file: a path that resolves through a link to another
   file is refused, and the level is worked out on the server at save, approval and
   publish.
3. Own words: a Slack message with thread context merged in is recorded as `context`, an
   MCP call as `unknown`. Only `own_words` lets the local owner rule approve or a finding
   count. Suggestions from other origins still go to review, flagged.
4. Memory carries a trusted `shared` flag on the run (channel adapters set it), checked in
   prompt building and in every memory tool.
5. Old memory is imported per person with a durable marker of the block's revision, kept
   in place for old processes, re-imported if an old process writes again, and emptied
   only when the person forgets.
6. Chains of learnings: a learning whose result a later learning changes is `superseded`,
   not "needs review". Retiring text that reached the file is an opposite learning.
7. A publish attempt owns a snapshot of exact ids, revisions and digests, checks them
   again before it pushes, and recovers by the attempt's trailer in the remote.
8. The publisher finds the repository and the hub's folder inside it, takes the hub's
   write lock and a repository lock, and fast-forwards only a clean worktree.
9. Git runs with the restricted environment of `channels/github/operations.py` (no hooks,
   no system or global config, no credential helpers), a one-time askpass for the key,
   HTTPS or a local path only, and a time limit.
10. Privacy: a reviewer without access to a chat sees no quotes, no notes and no chat link
    on learnings, signals, findings, history or exports.
11. The erasure list lives outside what a restore replaces and is merged, never replaced,
    on restore. A hub with an erasure list it cannot read does not serve restored data.
12. Refresh: approving a learning on AGENTS.md, agents/ or prompts/ reloads the chat
    runtime. Each turn compares the learnings revision the runtime was built with. MCP
    instructions are read per initialize.
13. The knowledge cache key includes the learnings revision.
14. New knowledge notes are discovered from the database as well as the disk.
15. `read_file` returns raw text with a notice when learnings apply to that file. Prompt
    rendering reads through the view. The view is applied before settings are filled in.
16. Decisions, switches, erasing and review grants refuse API keys explicitly.
17. `remember` becomes an old name for `save_learning`, not gated by in-app editing. The
    old `/api/memory` routes read and write rows.
18. Try it is one model call with no tools at all, on the combined text with the
    suggestion applied. It lists the agent's acting tools as not available.
19. to 22. Signals map to run and message ids. Reads are recorded by the server in the
    knowledge, skill and file tools. Dreaming has its own schedule loop that starts when
    the switch is on. `search_chats` filters to chats the caller owns, not temporary, not
    deleted.
23. Corrected above: `hubzoid run`, `init` does not make a Git repository, managers can
    already use `remember`, and a hub built into an image refuses a write today.
24. Taken in part: besides the focused tests, the related existing suites (hub changes,
    memory, knowledge, MCP, chat engine, feedback) run locally. The full suite stays in CI
    per the founder's rule.

## Definition of done

Every proof line in the plan's five builds is shown working on the test hub with a
screenshot in proof.html, the focused tests pass, Codex and an independent Opus agent
reviewed the implementation once and the agreed fixes are in, and the docs pages
(Learnings and review, Memory, Signals and checks, Dreaming, Reviewing conversations)
are written in plain words.
