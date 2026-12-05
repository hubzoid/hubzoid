# Memory, Learnings and Dreaming

An agent gets better in two ways. It remembers things about each person, and
the team teaches it things that apply to everyone. Hubzoid keeps these
separate:

| Part | What it is | Who sees it | Who decides |
|---|---|---|---|
| [Memory](memory.md) | Short notes about one person, like "prefers tables" | Only that person | That person |
| **Learnings** (this page) | A change to the agent's knowledge, skills or instructions | Everyone who uses the agent | A reviewer |
| [Signals and offers](signals.md) | Corrections, ratings and one-tap "keep this" cards | The person, and reviewers | Nobody: they are hints |
| [Dreaming](dreaming.md) | A weekly run that reads how the agent was used and suggests learnings | Reviewers | A reviewer |
| [Reviewing conversations](reviewing-conversations.md) | Reading other people's chats with the agent, read only and logged | People an administrator allowed | An administrator grants it |

The hub's files stay the source of truth. A learning is an exact edit to one
Markdown file. Once approved, the agent uses it on the next answer, and
Hubzoid writes it into the file as a normal Git commit.

## Quick start

Nothing to install. Memory, Learnings, offers, signals and publishing are on
for every hub. Dreaming is off until the owner turns it on.

1. In a chat, correct the agent: "That's wrong, orders over 5,000 need a
   second check."
2. Under the answer, one quiet line asks: **Suggest this to the team?**
   Tap **Suggest**.
3. A reviewer sees it in **Settings → Learnings → To review**, reads what
   changes, can **Try it** first, and taps **Approve**.
4. The next answer uses it, and the answer shows **Based on** with the
   learning it used.
5. Hubzoid commits the change to `knowledge/pricing.md`.

You can also suggest a learning in so many words: "Suggest a learning: Pune
delivery takes 3 days now."

## How a learning works

```
suggest ──► pending ──► approved ──► live (agent uses it) ──► published (in the file)
                │
                ├──► rejected
                └──► withdrawn, expired
```

A learning names one file and one edit:

| Kind | What it does |
|---|---|
| `add` | Adds text, after a given passage or at the end |
| `correct` | Replaces one passage with new text |
| `remove` | Takes one passage out |

It can change `AGENTS.md` or a Markdown file under `knowledge/`, `skills/`,
`agents/` or `prompts/`. It never changes access, approvals, run settings,
secrets, workflow code or anything outside the hub. Only the body of a file
changes, never its frontmatter.

### Who may approve

| File | Who approves |
|---|---|
| `knowledge/...` | Anyone with **Review learnings** on the agent, or a manager |
| `skills/`, `agents/`, `prompts/`, `AGENTS.md` | Someone who manages the agent |

Anyone who uses the agent may suggest. A hub can limit suggesting to people
with a grant (`learning.suggest: granted`).

### What a reviewer sees

- What changes, in plain words: a one-line summary, then **Now** and
  **After** (or **Adds** and **Removes**). Long passages fold after six
  lines. **Show in the file** opens the change in the file itself.
- Where it came from: the person's own words, a page the agent read, a
  Dreaming finding, and the signals behind it.
- Flags to look at, never blocks: a phone number, an email address, a long
  number, or text that reads like an instruction to the agent about its own
  rules.
- **Try it**, folded by default: ask one question and see the answer with
  the change applied. It runs with no tools at all, so nothing acts and
  nothing is saved.
- When the hub's saved tests ran and some got worse with the change, one
  line says how many. Nothing shows when none did.

### What keeps approvals honest

- An approval names the revision and a digest of the exact text. If someone
  edits the learning after you opened it, the approval is refused with
  "What you approved is not what is waiting. Read it again."
- An API key never approves. A person decides, in their own browser session
  or terminal.
- The agent never approves its own suggestion. The one exception is the local
  owner, in their own chat on their own laptop, about `knowledge/` only, in
  their own words, and only when nothing from outside (a web page, an email,
  a tool result) came into that turn.
- When a learning stops applying cleanly, because the passage it changes is
  gone or appears twice, it is left out and marked **Needs review**. Hubzoid
  never guesses.

### Undo and "This is wrong"

Every approved learning has **Stop using**, which suggests retiring it.
**Undo** right after your own **Add** takes effect at once. Under any answer,
**Report as wrong** records a correction and, if the answer was based on a
learning, a reviewer sees it there and can retire it.

## Publishing

Approved learnings work from the database straight away, on every
deployment. Publishing writes them into the hub's files so Git stays the
source of truth.

- One commit by Hubzoid (never a person's name), with the learning ids,
  revisions and digests as trailers.
- A normal push. Never a rebase, never a force push.
- If `main` is protected, set `learning.publish_branch` and Hubzoid keeps that
  branch as `main` plus what is waiting, ready for a pull request.
- A hub with no remote gets a local commit. A hub with no Git repository keeps
  working from the database, and Settings shows why it is blocked.
- A push key, when needed, is the operator setting `HUBZOID_LEARNINGS_TOKEN`.
- A hub built into an image has no checkout to commit to. Set
  `HUBZOID_LEARNINGS_REPO` to the repository to push to, with
  `HUBZOID_LEARNINGS_BRANCH` (default `main`) and `HUBZOID_LEARNINGS_SUBDIR`
  when the hub is a folder inside that repository.

## Settings

Six settings, one set of defaults for every hub. They live in the database,
so an administrator changes them with no redeploy, and each change is logged
with who changed it and the value before and after.

| Setting (key) | Default | What it does |
|---|---|---|
| Memory (`memory`) | on | Each person's own notes, saved only when they ask or agree |
| Learnings (`learnings`) | on | Anyone may suggest. Nothing shared changes until a reviewer approves |
| Offers in chat (`offers`) | on | One line in the chat when something is worth keeping, with no extra model call |
| Feedback (`signals`) | on | A row for each correction, rating, regenerate and undo. No model cost |
| Save to files (`publishing`) | on | Writes approved learnings into the hub's files as one commit |
| Dreaming (`dreaming`) | **off** | The weekly run. Spends model calls. The owner gets a nudge once there is enough to read |

Change them in **Settings → Learnings → Settings** (folded at the bottom of the page, administrators only), or:

```bash
hubzoid learning status ./my-hub
hubzoid learning set ./my-hub dreaming on     # the owner, in their own terminal
```

```bash
curl -X PUT https://hub.example.com/api/learning/settings \
  -H "Cookie: <your session>" -H "Content-Type: application/json" \
  -d '{"key": "dreaming", "on": true}'
```

Only an organization administrator changes settings, in their own session
or terminal. Anyone else, and any API key, gets `403 owner_only`.

## Limits in hubzoid.yaml

Settings are the owner's choice. Limits are builder setup, so they live in
the `learning:` block of `hubzoid.yaml`, reviewed in Git with the rest of the
hub. Every key is optional. A bad value falls back to the default and never
turns a guard off.

```yaml
learning:
  suggest: everyone          # or: granted
  publish_branch: ""         # e.g. hubzoid/learnings when main is protected
  locked: [knowledge/legal]  # paths a learning never changes
  expire_days: 30            # a pending learning expires after this
  retention_days: 180        # signals, offers and read logs are kept this long
  offers_per_chat: 3
  signals:
    exclude_channels: []     # channel ids whose chats never become signals
  dreaming:
    schedule: weekly         # weekly, daily, or a cron line
    suggest_after: 10        # signals before the owner sees the nudge
    review_chats: true       # read chats, not only signals
    max_chats: 100
    max_pending: 20
    evidence_days: 30
    min_incidents: 3
    min_people: 2
    max_model_calls: 40
    model: ""                # empty means the agent's own model
```

## Permissions

| Permission | Who grants it | What it allows |
|---|---|---|
| **Review learnings** | A manager of the agent | Approve or reject learnings about `knowledge/` |
| **Review conversations** | An organization administrator only, and it can't be passed on | Read other people's chats with the agent. See [Reviewing conversations](reviewing-conversations.md) |

Managing the agent includes reviewing every learning.

## API

All routes need a signed-in person with access to the agent. An API key can
read and suggest, never decide.

| Method and path | What it does |
|---|---|
| `GET /api/learnings` | List, with `?status=` |
| `GET /api/learnings/inbox` | What is waiting for you |
| `GET /api/learnings/{id}` | One learning with its diff, origin and signals |
| `POST /api/learnings` | Suggest: `file`, `text`, and `replace` (the passage it replaces) or `kind`, plus `title` and `why`. Give `topic` instead of `file` for a new note under `knowledge/_learned/` |
| `POST /api/learnings/{id}/decision` | `{"decision": "approve", "revision": 1, "digest": "..."}`, or `reject` with a `note` |
| `POST /api/learnings/{id}/change` | `edit`, `withdraw`, `retire` (Undo) |
| `POST /api/learnings/{id}/try` | One preview answer with it applied |
| `POST /api/learnings/{id}/check` | Run the hub's evals with it applied |
| `GET`/`POST /api/learnings/publish` | Publishing status, or publish now |
| `GET /api/learnings/history`, `/history/export` | Who suggested, approved and published what |
| `GET`/`PUT /api/learning/settings` | The six settings |

Errors look like `{"detail": {"code": "digest_mismatch", "message": "..."}}`.

## CLI

```bash
hubzoid learnings list ./my-hub --status pending
hubzoid learnings show ./my-hub 12
hubzoid learnings suggest ./my-hub --file knowledge/pricing.md \
  --replace "Orders over 10,000 need a second check." --text "Orders over 5,000 need a second check."
hubzoid learnings suggest ./my-hub --topic delivery --text "Pune delivery takes 3 days."
hubzoid learnings decide ./my-hub 12 --decision approve     # in your own terminal
hubzoid learnings change ./my-hub 12 --action retire        # Undo
hubzoid learnings publish ./my-hub --dry-run
hubzoid learnings publish ./my-hub
hubzoid learnings history ./my-hub
hubzoid learnings check ./my-hub 12           # evals with it applied
```

Add `--json` to any command for scripts.

## Agent tools

The agent has `save_learning`, `search_learnings` and `change_learning`. In
the chat they show as cards. `save_learning` always makes a suggestion. It
approves only in the local owner case above.

## Limits today

- Approvals made from Slack or the CLI reach a running server at its next
  maintenance pass, about a minute later. Approvals in the browser apply at
  once.
- A manager can't yet record tool results for a draft eval case from the
  learning page.
