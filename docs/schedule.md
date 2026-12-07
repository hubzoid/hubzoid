# Scheduled tasks — `<hub>/schedule/*.md`

A hub can declare background jobs the same way it declares skills and
knowledge: **one markdown file per job**. Frontmatter says *when* it runs and
*what the run may commit*; the body is plain-English instructions that the
hub's own agent executes unattended.

Hubzoid owns the mechanism — discovery, cron timing, the bounded run harness,
logging, scoped git capture. The hub author owns the policy — the schedule,
the instructions, the paths. There is no fixed built-in job: a sales hub may
keep `knowledge/` in step with code commits, an Odoo hub may document each
upgrade per repo, another hub may do something entirely different.

Tasks fire **inside `hubzoid run`** (the bridge process). Deploying the hub
is deploying its schedule — no extra systemd timers or crontabs.

For exact, step-by-step work in Python, see [code workflows](workflows.md).
Both run on the same engine and share run history and controls.

```
schedule/knowledge-refresh.md     <- you write this
        │  (cron match, hub idle)
        ▼
hubzoid scheduler                  <- tick every 30s, decides what is due
        │  queues one durable run
        ▼
the hub's workflow engine (DBOS)   <- one markdown run at a time per hub
  step: work                       <- rounds until STATUS: DONE, or the run: command
    agent = the hub's own Runtime  <- claude-local OR any OpenAI/LiteLLM model
    tools = run_git, write_hub_file <- injected for the run only, path-guarded
  step: commit                     <- only the declared paths, never the rest
  step: push                       <- pull --rebase, then push
  step: finish                     <- record the result, archive handled events
```

## A task file

`<hub>/schedule/knowledge-refresh.md`:

```markdown
---
schedule: "7 3 * * 1"        # 5-field cron, local server time (Mon 03:07)
timeout: 1800                 # seconds per round (default 1800)
max_rounds: 10                # fresh-context rounds per run (default 10)
max_turns: 40                 # agent turns within one round (default 40)
commit: ["knowledge/"]        # hub paths Hubzoid commits after DONE (optional)
push: true                    # pull --rebase + push after the commit (optional)
# write: ["knowledge/"]       # writable but NOT auto-committed — use instead of
                              # commit: while testing, then review the diff by hand
enabled: true                 # default true
# run_as: priya@company.com   # the account the run acts as (default:
                              # HUBZOID_WORKFLOW_USER, then the setup owner)
# publish_artifacts: true     # offer publish_artifact (a private report for that account)
# send_email: true            # offer send_email (to that account only)
---

Keep the docs in knowledge/ in step with the source repos under raw_data/.

- Pull every git repo under raw_data/ (run_git "pull").
- Your state file records the last-processed commit SHA per repo. Process
  everything from that SHA to HEAD. On the very first run (no SHA recorded),
  only look at the last 7 days of commits.
- For each new commit, read its diff (run_git "show <sha>") and update the
  relevant knowledge/*.md so they describe the CURRENT state of the system.
  Never write changelog-style "was X, now Y" sentences. Preserve each doc's
  frontmatter.
- A commit with no user-visible effect needs no doc change — just record it.
- After processing each repo, write its new SHA to your state file.
- You are done when every repo's recorded SHA equals its HEAD.
```

The filename stem (`knowledge-refresh`) is the task name. Frontmatter is
YAML; every task needs exactly one **trigger** — `schedule:` (a cron) or
`on_webhook:` (an event; see below). Cron is numeric 5-field (minute, hour,
day-of-month, month, day-of-week with 0=Sunday), evaluated in the server's
local time. Tip: pick an off-minute (`7 3` not `0 3`) — it makes log
correlation easier and avoids colliding with other on-the-hour jobs.

Each run acts as an ordinary account (`run_as:`, else `HUBZOID_WORKFLOW_USER`,
else the owner recorded at setup) and uses that account's permissions and its
own scratch folder: see [workflow-identity.md](workflow-identity.md). With
`publish_artifacts: true` / `send_email: true` the agent can publish an artifact
(a report or any file) for that person and email them a link:
see [reports-and-email.md](reports-and-email.md).

## Event-triggered tasks — `on_webhook:`

Instead of a clock, a task can fire when a **generic webhook event** lands. The
[generic webhook surface](inbound-surfaces.md#generic-webhook-setup-alerting-ci-automations)
authenticates an inbound POST (Squadcast/PagerDuty downtime, a CI result, an Odoo
automation) and drops it in the hub's inbox; a task that declares `on_webhook:`
then runs to handle it.

```markdown
---
on_webhook: squadcast         # fires when a /webhooks/<hub>/squadcast event lands
commit: ["output/"]           # (optional) same commit/push/write/model keys apply
---

Read each event file this run was given (the harness lists them), and for each
downtime event notify the on-call coordinator. The runner archives the files
for you when the run finishes DONE.
```

- The value must match the receiver's `WEBHOOK_INBOUND_NAME` (the endpoint /
  inbox folder). `on_webhook: true` is shorthand for the default name `webhook`.
- A task is **either** `schedule:` **or** `on_webhook:`, never both.
- **Due-ness:** the task is due whenever an unprocessed event is waiting and no
  run of it is queued or running. The scheduler fires it (idle-gated, exactly
  like a cron task), and when the run finishes DONE archives the events it
  claimed into `.inbound/webhooks/<name>/.processed/` so they are not handled
  twice. A failed, incomplete or crashed run leaves the events pending, so the
  task is queued again once that run has ended and **retries**. This is
  at-least-once delivery. Events that arrive while a run is queued or running
  wait for the next run, never silently dropped.
- **Which events a run owns:** the scheduler claims the pending files when it
  queues the run, and only those are archived. An agent task finds the claimed
  files listed in its round prompt. A `run:` script finds them in the
  `HUBZOID_WEBHOOK_EVENTS` environment variable, one absolute path per line.
  Handle exactly those files. Any other file in the inbox arrived later and
  belongs to the next run. A manual `hubzoid schedule run` claims nothing, so
  the prompt has no list and the variable is not set.
- **Why not dispatch straight to the agent?** A machine event has no roster
  identity, so dispatching it into the chat path would force a synthetic
  privileged user on a public endpoint. Keeping the webhook as an authenticated
  inbox and letting a task act on it means the task runs as trusted hub code and
  chooses its own identity — the authorization decision stays out of the public
  receive path.

## How a run works (the harness contract)

When a task fires, Hubzoid runs the hub's own agent — same `AGENTS.md`
persona, same skills and read tools, same `MODEL` from `.env`. This works
identically on `claude-local` and on any OpenAI/LiteLLM model.

Each run is a loop of **rounds**. A round is one fresh-context agent session
fed: a harness preamble (operating rules below) + your task body + a carry
note from the previous round. Fresh contexts are what make big backlogs safe
— a 300-commit week is chunked across rounds automatically instead of
overflowing one session.

The agent must end every round with exactly one line:

```
STATUS: DONE — <one-line summary>        (the goal is fully met)
STATUS: CONTINUE — <what remains>        (anything is left)
```

That line is the **only** completion signal: the runner string-matches it.
`DONE` ends the run. `CONTINUE` (or a missing line) starts the next round.
Three hard caps bound every run — `timeout` seconds per round, `max_rounds`
rounds, `max_turns` agent turns per round — so a confused agent ends as
`incomplete`, never hangs.

**State file.** The preamble orders the agent to keep its progress in
`.hubzoid/schedule/<task>/state.json` and update it after every unit of
work. That file is the only continuity between rounds *and between runs*: a
run that ends incomplete (or a server that reboots mid-run) loses nothing —
the next fire resumes from the recorded state. Write your task body around
it ("your state file records X").

During a scheduled run, `read_file` and `list_files` can read its own account's
scratch folder, including progress state and working notes. `grep_data` uses
the same read boundary. This access follows the runner's verified identity
and ends with the run. Other jobs' and users' state remains private, as do
credentials, databases and restricted content inside the scratch folder.
No extra configuration is needed.

**Tools available during a run** (and only during a run — chat never sees
these):

| Tool | What it allows |
|---|---|
| `run_git(repo, args)` | Read/sync git on checkouts inside the hub: `pull`, `fetch`, `log`, `diff`, `show`, `status`, `rev-parse`, `ls-files`, `branch`, `shortlog`, `describe`, read-only `remote`. Mutating verbs are refused. |
| `write_hub_file(path, content)` | Create/overwrite a file, but only under the task's `write:` + `commit:` paths + its own scratch dir. `.env`, secrets, `raw_data/` clones, `AGENTS.md` are physically unreachable. |
| `publish_artifact(path, title)` | Only with `publish_artifacts: true`. Publish a file under the writable paths as a private report owned by the account the run acts as. |
| `send_email(subject, body, artifact_ids)` | Only with `send_email: true`. Email the account the run acts as (no other recipient), at most 5 per run. |
| the usual read tools | `read_file`, `list_files`, `grep_data`, knowledge/skill tools — whatever the hub already has. |

Need something deterministic or bespoke (call an API, run a build)? Add a
normal `tools_local/*.py` tool to the hub and mention it in the task body —
no platform change needed.

## Commit and push — done by Hubzoid, not the agent

After a `DONE` round, if the task declares `commit:` paths, Hubzoid stages
and commits **exactly those pathspecs** — message
`schedule(<task>): <agent's one-line summary>` — and with `push: true` does
`git pull --rebase` then `git push`. A run that changed none of its paths
makes no commit and pushes nothing, so it never publishes other local
commits. A rebase conflict aborts cleanly: the
commit stays local, the run is recorded as `error`, a human resolves.

**A hub with no Git checkout** (one built into an image) has nothing to
commit to. When publishing points at a repository (`HUBZOID_LEARNINGS_REPO`,
see [learnings.md](learnings.md)), Hubzoid hands the changed files under
`commit:` to the publisher instead. The hub uses them at once. They reach the
repository in the publisher's commit, by a push or a pull request.

- Hubzoid notes what each file was before the run. The publisher writes a
  file only if the repository still has that text. If someone changed it
  there meanwhile, the whole run's change is left out and reported as needing
  review. Nothing is overwritten blindly.
- Text files only, at most 100 files and 1 MB a file from one run. Never
  access, approval or run settings (`hubzoid.yaml` and the other settings
  files at the top of the hub), the `schedule/` folder, connector settings,
  workflow code or tools, and never a file with a new key in it. A run that
  breaks one of these ends as `error` and hands nothing over.
- Only real files inside the hub are published. A link, or a folder reached
  through one, is never read.
- A run that did not finish hands nothing over. The run that ends `DONE`
  hands over everything written since. That holds after a crash too: what a
  cut-off run wrote is handed over by the next run that ends `DONE`.
- An agent task writes its `commit:` paths with `write_hub_file` as usual,
  also on a hub whose own files are otherwise read-only (a separate data
  folder). Other hub files stay refused there.
- `hubzoid schedule run` says "its files are sent for publishing" with the
  hub change's number. The change is listed with the agent's other changes,
  proposed by `schedule:<task>`.
- For a very large `commit:` tree (over 2,000 files or 50 MB) the text from
  before the run is not kept for the review screen. The files are still
  published and still checked against the repository.
- Deploy after the publish merges. A hub restarted on the old image gets the
  old files back, and the next run would then start from them.
- `push:` has no effect here: the publish setting decides.

The scoping is the safety property for unattended servers: a dirty tree
elsewhere (source clones in `raw_data/`, a stray `.webui_secret_key`, local
edits) is **never** swept into the commit. The agent itself cannot commit or
push at all.

Prereqs on the box, once: the hub's repo has a remote + tracking branch,
`git config user.name/email` set, and credentials that work non-interactively
(credential store or SSH deploy key).

## Timing model

* The scheduler ticks every 30 s inside the bridge and re-reads
  `schedule/*.md` each tick — edits apply live, no restart.
* **Idle gate**: a due task won't start while a chat request is in flight;
  it fires on a later tick.
* **Catch-up**: next-fire is computed from the task's last fire (or first
  discovery). If the server was down over Monday 03:07, the task fires once
  on the first tick after boot — once, not once per missed week.
  The count of skipped slots goes into the task's `missed_log` in
  `.hubzoid/schedule-state.json`, kept for 31 days.
* A brand-new task file anchors at discovery: it first fires at its next
  *future* cron match (use `hubzoid schedule run` to test immediately).
* One markdown run at a time per hub, across processes (the engine's queue),
  so two tasks never commit or push over each other.
* Each run is durable and appears in the run history in Settings (named
  `md:<task>`) next to code workflows.
* A run interrupted by a restart or crash is not repeated: its work step
  reports the interruption and the task runs again at its next slot. A run that
  finished its work but was stopped before commit or push resumes from there.
* The push step retries once on its own; a rebase conflict fails the run and
  leaves the commit local for a human.
* Kill switch: `HUBZOID_DISABLE_SCHEDULE=1` in the environment.

## Observability

Every run appends JSONL to
`.hubzoid/schedule/<task>/runs/<timestamp>.jsonl` — run/round boundaries,
every `run_git`/`write_hub_file` call, the agent's full reply per round, the
parsed STATUS, commit/push results, errors with tracebacks. Flushed per
event, so `tail -f` follows a live run. The scheduler also mirrors the
important lines to the process log, and
`.hubzoid/schedule-state.json` records `last_fired`/`last_result` per task.

```bash
hubzoid schedule list <hub>      # tasks, cadence, next fire, last result
hubzoid schedule status <hub>    # recorded history per task
tail -f <hub>/.hubzoid/schedule/<task>/runs/*.jsonl
```

Add `.hubzoid/` to the hub's `.gitignore` (the `hubzoid init` template
already has it) — it's runtime state, not content.

## Pausing, resuming and cancelling

Run controls are on the server command line only. Settings shows paused
tasks and every control in Activity, but has no buttons for them.

```bash
hubzoid schedule pause <hub> <task>       # stop new runs; a running one finishes
hubzoid schedule resume <hub> <task>      # one catch-up run if a slot was missed
hubzoid schedule cancel <hub> <run-id>    # e.g. md:<task>:20260925T0300
```

The same commands take a code workflow's name. A pause is stored in the
operational database, so every bridge on a shared database sees it. Each
control is written to the access audit with the operator as
`cli:<user>@<host>`. Cancelling a queued run stops it before it starts. A
running run stops at its next step, and work already done is not undone.

## Testing a task (do this before trusting the cron)

```bash
# 1. No-LLM checks: frontmatter + cron parse, and the exact prompt the agent gets
hubzoid doctor <hub>
hubzoid schedule run <hub> <task> --dry-run

# 2. Real end-to-end run, bounded tight while you iterate on the wording.
#    While testing, declare `write:` instead of `commit:` so the run edits
#    the files but leaves the diff for you to review by hand.
hubzoid schedule run <hub> <task> --timeout 300 --max-rounds 2

# 3. Inspect what it did
tail -f <hub>/.hubzoid/schedule/<task>/runs/<ts>.jsonl   # during
git -C <hub> diff                                         # after (drop commit: while testing)
```

`schedule run` queues the task on the same engine and queue as a scheduled
fire (so it waits for a scheduled run in progress, never overlaps it) and waits
for the result — if it works manually, the cron fire is the same thing on a
timer. Exit code 0 means the agent reported DONE.

## Production

Nothing extra. The same systemd service (or container) that runs
`hubzoid run <hub>` runs the schedule. New knowledge committed by a task is
picked up by chat on the hub's next restart.

**Migrating from `hubzoid knowledge refresh` (≤0.5.x):** that subsystem
(`knowledge plan/pending/mark-done/status/refresh`, the `.knowledge-sync/`
cursor, the separate weekly timer unit) is gone. Replace it with a
`schedule/knowledge-refresh.md` like the example above, delete
`<hub>/.knowledge-sync/` and the timer unit, and let `hubzoid run` do the
rest. The example body reproduces the old behavior — including the
7-day first-run window and the current-state-not-changelog rule — and is
now fully editable per hub, e.g. make it write per-repo upgrade notes
instead.
