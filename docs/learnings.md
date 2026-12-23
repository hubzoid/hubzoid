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

1. An organization administrator gives **Suggest learnings** to the people who
   should teach the agent: **Agents → the agent → Access**, group **Learning**.
   A manager who was given it can pass it on. Reviewers and managers can
   suggest without it.
2. In a chat, correct the agent: "That's wrong, orders over 5,000 need a
   second check."
3. Under the answer, one quiet line asks: **Suggest this to the team?**
   Tap **Suggest**.
4. A reviewer sees it in **Settings → Learnings → To review**, reads what
   changes, can **Try it** first, and taps **Approve**.
5. The next answer uses it, and the answer shows **Based on** with the
   learning it used.
6. Hubzoid commits the change to `knowledge/pricing.md`.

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

People given **Suggest learnings** may suggest, and so may reviewers and
managers. A hub can open suggesting to everyone who uses it
(`learning.suggest: everyone`).

### What a reviewer sees

- What changes, as Git shows it: the file's path, how many lines come and go,
  then the lines with a green plus or a red minus, their line numbers and the
  lines around them. An edit is compared with the text in use now. A stop takes
  the learning's text out again, or brings back the text it replaced; it never
  adds "forget this". One sentence above says the same in words.
- **New note** or **Note removed** when the file starts or ends with this
  learning. Such a note, in `knowledge/_learned/`, is kept in Hubzoid and
  becomes a file when learnings are saved to files.
- Where it came from: the person's own words, a page the agent read, a
  Dreaming finding, and the signals behind it.
- Flags to look at, never blocks: a phone number, an email address, a long
  number, or text that reads like an instruction to the agent about its own
  rules.
- **Try it**, next to Reject and Approve: ask one question and see the answer
  with the change applied. It runs with no tools at all, so nothing acts and
  nothing is saved.
- When the hub's saved tests ran and some got worse with the change, one
  line says how many. Nothing shows when none did.

### How approvals are protected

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

Every learning in use has **Edit** and **Stop using** on its page. Stop
using asks first. A reviewer's stop applies at once; anyone else's waits for
review. An edit always waits for review, and the current text stays in use
until it is approved. Whatever waits for a reviewer is in their **To review**
tab and nowhere else in the list, marked New learning, Edit or Stop using, with
one line on what it changes. **View details** opens the full change, with
**Approve** and **Reject**. **Undo** right after your own **Add**
takes effect at once. Under any answer,
**Report as wrong** records a correction and, if the answer was based on a
learning, a reviewer sees it there and can retire it.

## Publishing

Approved learnings work from the database straight away, on every
deployment. Publishing writes them into the hub's files so Git stays the
source of truth.

- One commit by Hubzoid (never a person's name), with the learning ids,
  revisions and digests as trailers.
- A normal push. Never a rebase, never a force push.
- A hub with no remote gets a local commit. A hub with no Git repository, or
  a machine with no Git installed, keeps working from the database. Settings
  says the learnings are kept in the agent, not in its files. Nothing is
  wrong, and nothing waits.
- On the hub's own checkout the push signs in with this machine's own Git
  login, as `git push` from that folder would. Only its credential helper
  and SSH agent are used. Nothing else from the machine's Git settings
  applies (no `url.*.insteadOf`, proxy or extra headers), and Git never asks
  for a password or opens a sign-in window. With no login, the attempt is
  blocked and Settings offers **Retry**. A machine that needs those other
  settings to push sets `HUBZOID_LEARNINGS_TOKEN` instead.
- `HUBZOID_LEARNINGS_TOKEN` is a push key. When it is set, it is used
  instead of the machine's login.
- A hub built into an image has no checkout to commit to. Set
  `HUBZOID_LEARNINGS_REPO` to the repository to push to, with
  `HUBZOID_LEARNINGS_BRANCH` (default `main`) and `HUBZOID_LEARNINGS_SUBDIR`
  when the hub is a folder inside that repository. Hubzoid does not guess the
  folder. If it is not this agent's folder (it has no `AGENTS.md`), the
  attempt is blocked and nothing is written. Such a hub always needs
  `HUBZOID_LEARNINGS_TOKEN`: it never uses the machine's Git login.

The same commit carries approved hub changes and the files a scheduled task
wrote on a hub with no checkout ([schedule.md](schedule.md)).

### Push or pull request

`learning.publish` in `hubzoid.yaml` picks how the commit reaches the branch.

| Value | What happens |
|---|---|
| `auto` (default) | Push to the branch. If the repository refuses the push, as a protected `main` does, publish through a pull request instead. |
| `push` | Always push to the branch. A refused push is shown as blocked. |
| `pull_request` | Always publish through a pull request. |

Publishing through a pull request:

- Hubzoid pushes the agent's **publish branch**: `main` plus what is waiting,
  worked out fresh on every attempt. It is `hubzoid/publish/<agent>`. When
  the repository holds several agents it is
  `hubzoid/publish/<the agent's folder>`, so each agent has its own branch
  and none drops what another has waiting. `learning.publish_branch` changes
  the first part of the name. Setting it also means "publish through a pull
  request", as it always has. A folder name with characters a branch can't
  carry gets a short mark, so two folders never share a branch.
- Git can't hold both a branch `a` and a branch `a/b`. If the repository
  already has a branch in the way of the publish branch, the attempt is
  blocked and says so. Delete or rename that branch, or set another
  `learning.publish_branch`.
- On GitHub, Hubzoid opens the pull request when there is none and labels
  it `hubzoid`. Settings shows its link. It signs in with
  `HUBZOID_LEARNINGS_TOKEN`, or on the hub's own checkout with the GitHub
  login this machine's Git keeps for that repository. The key needs to push
  branches and open pull requests (Contents and Pull requests, read and
  write). With neither, Settings shows a link to open the pull request by
  hand. On another Git host the branch is pushed and a person opens the pull
  request.
- While the pull request waits to merge, Settings says so and offers
  **Check again**.
- Approved learnings keep working from the database the whole time. A hub
  change is marked done when its pull request has merged, checked when the
  hub starts, every few hours and at the next publish.
- A learning and a hub change on the same file go in one publish. A hub
  change replaces the whole file, and the approved learnings for that file
  are written on top of its text. A learning whose passage the change
  removed is left out and listed as needing review.
- Merging is the repository's job, and so is deploying after the merge.

Where a person sees it:

- **Settings, Learnings** uses plain words only, since the people who
  approve learnings may never see the repository. It shows "3 sent for
  review, not saved to files yet", or that the last attempt could not save
  to files. Retry runs an attempt and says what happened. The reason and
  the pull request link are for whoever runs the hub, in the commands below.
- `hubzoid learning status ./hub` prints where it publishes, the pull
  request it is waiting on, and the last attempt when it did not go through.
- `hubzoid learnings publish ./hub` runs one attempt and prints one line:
  pushed, the pull request it waits on, nothing new, or why it is blocked.
- `hubzoid doctor ./hub` warns when Git is missing or the last attempt did
  not go through.

To merge these pull requests with no one involved, let the repository do it
once its checks pass. An example GitHub Action:

```yaml
name: Merge Hubzoid publishes
on:
  pull_request:
    types: [opened, reopened, synchronize, labeled]
permissions:
  contents: write
  pull-requests: write
jobs:
  merge:
    if: >-
      startsWith(github.head_ref, 'hubzoid/publish/') &&
      contains(github.event.pull_request.labels.*.name, 'hubzoid') &&
      github.event.pull_request.head.repo.full_name == github.repository
    runs-on: ubuntu-latest
    steps:
      - run: gh pr merge --auto --squash "$PR"
        env:
          GH_TOKEN: ${{ github.token }}
          PR: ${{ github.event.pull_request.html_url }}
```

It needs "Allow auto-merge" on the repository and at least one required
check on the branch. If the branch also requires an approval, the Action has
to give it (`gh pr review --approve "$PR"`, with "Allow GitHub Actions to
create and approve pull requests" on). What keeps this safe is the
repository's own rules: who may push to `hubzoid/publish/**`, and the checks
a pull request must pass. A label alone proves nothing.

### A hub's own tools

A tool in `tools_local/` reads a knowledge or skill file with its approved
learnings through Hubzoid:

```python
from hubzoid import learnings

text = learnings.read_text(hub_dir, "knowledge/pricing.md")
```

It returns the file as the agent reads it, with the approved learnings
applied, or `None` when there is no such file.


## Settings

Six settings, one set of defaults for every hub. They live in the database,
so an administrator changes them with no redeploy, and each change is logged
with who changed it and the value before and after.

| Setting (key) | Default | What it does |
|---|---|---|
| Memory (`memory`) | on | Each person's own notes, saved only when they ask or agree |
| Learnings (`learnings`) | on | People given Suggest learnings suggest. Nothing shared changes until a reviewer approves |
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
  suggest: granted           # or: everyone
  publish: auto              # or: push, pull_request
  publish_branch: ""         # the first part of the publish branch's name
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
    min_score: 0.70          # evidence strength a topic needs (docs/dreaming.md)
    min_incidents: 1         # optional floors under the strength
    min_people: 1
    max_model_calls: 40
    model: ""                # empty means the agent's own model
```

The block lives in the deployment's `hubzoid.yaml`: the hub folder's own for a
deployment of one hub, the deployment folder's when it lists several. In a
deployment of several hubs, the block applies to every hub, and `learning.hubs`
changes it for one hub, named as in `hubs:`. Inside `dreaming:` and `signals:`
only the keys given change:

```yaml
hubs:
  - team/hub-a
  - team/hub-b
learning:
  dreaming: {schedule: weekly}
  hubs:
    team/hub-a:
      locked: [knowledge/legal]
      dreaming: {min_people: 3}   # hub-a keeps the weekly schedule
```

Don't add a `hubzoid.yaml` to a hub folder of a multi-hub deployment for this:
that file then counts as the hub's deployment file and hides the real one.

## Permissions

| Permission | Who grants it | What it allows |
|---|---|---|
| **Suggest learnings** (`suggest_learnings`) | An organization administrator, or a manager of the agent who was given it too | Suggest a change to the agent's knowledge, for a reviewer to approve |
| **Review learnings** (`review_learnings`) | An organization administrator, or a manager of the agent who was given it too | Approve or reject learnings about `knowledge/` |
| **Read other people's chats** (`review_conversations`) | An organization administrator only, and it can't be passed on | Read other people's chats with the agent. See [Reviewing conversations](reviewing-conversations.md) |

All three sit in the **Learning** group of **Agents → the agent → Access**.

Managing the agent includes suggesting and reviewing every learning. It doesn't
include giving these permissions to others: a manager passes on **Suggest
learnings** or **Review learnings** only when someone gave them that permission
in the **Learning** group. Without it, the row says **Outside your access**.

## API

All routes need a signed-in person with access to the agent. An API key reads
learnings. People suggest in their own session, and reviewers decide in
their own browser or terminal.

| Method and path | What it does |
|---|---|
| `GET /api/learnings` | List, with `?status=` |
| `GET /api/learnings/inbox` | What is waiting for you |
| `GET /api/learnings/{id}` | One learning with its diff, origin and signals |
| `POST /api/learnings` | Suggest: `file`, `text`, and `replace` (the passage it replaces) or `kind`, plus `title` and `why`. Give `topic` instead of `file` for a new note under `knowledge/_learned/` |
| `POST /api/learnings/{id}/decision` | `{"decision": "approve", "revision": 1, "digest": "..."}`, or `reject` with a `note` |
| `POST /api/learnings/{id}/change` | `edit` (with `text`), `withdraw`, `retire` (Stop using, Undo). With `"now": true` plus the `revision` and `digest` shown, a reviewer's `retire` is approved at once (409 when they are not current) |
| `POST /api/learnings/{id}/try` | One preview answer with it applied |
| `POST /api/learnings/{id}/check` | Run the hub's evals with it applied |
| `GET`/`POST /api/learnings/publish` | Publishing status, or publish now |
| `GET /api/learnings/history`, `/history/export` | Who suggested, approved and published what. A learning's row has its `title`, `path`, `change` and `lines`, as they stood then |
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
