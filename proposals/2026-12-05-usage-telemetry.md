# Usage telemetry: count installs that run

Founder-approved 4 Dec 2026 (HubzoidAgent decision D034, Linear HUB-188, roadmap
N1). Full research and peer comparison:
`HubzoidAgent/roadmap/analytics-tracking-plan-2026-12-04.html`. This file is
the build and test plan.

## Problem

Hubzoid cannot count a single install that runs. PyPI downloads say nothing
about first answers, repeat use or teams. The founders cannot tell where new
builders get stuck or whether a release made first use better.

## Why now

The roadmap starts with N1 so every later first-use change (N2 to N7) has a
before and after. The PostHog project and the `telemetry.hubzoid.com` proxy
are live (5 Dec 2026, checked with a test event).

## What should happen

Anonymous usage counts are on by default on laptops and hosted hubs, the Agno
and Mastra way, and one command turns them off. People are told the first time
they use the CLI, at every hub start, and once in the web app. Anyone can see
the exact payload before it is sent. Nothing sent can contain a prompt, a
reply, a file, a path, a name, an email or a secret. Telemetry can never slow
down, break or change the outcome of anything.

## Design

### Package `hubzoid/telemetry/`

| File | Job |
|---|---|
| `__init__.py` | Public API used by hooks: `cli_command`, `hub_started`, `run_finished`, `milestone`, `status`. Every function catches everything and returns `None`. |
| `switch.py` | `status(hub_dir=None) -> Status(mode, reason)`, mode `on`, `off` or `log`. Checked again right before every send. |
| `schema.py` | The one table of events, fields, types and allowed values. Drives sanitising, the docs check and the privacy test. |
| `state.py` | Install id, saved off, notice shown, milestone claims. `FileState` in the user config folder (`$XDG_CONFIG_HOME/hubzoid/telemetry.json`, else `~/.config/hubzoid/telemetry.json`) with `_file_lock`. `StoreState` in the operational store (`hz_auth_settings`, `setdefault` is race safe) for hosted hubs. |
| `sender.py` | Bounded queue (1,000), daemon thread, one `httpx.Client`, 3 s timeout, no retry, drop when full, PID check, `atexit` flush at most 0.5 s (CLI) or 2 s (server). Posts PostHog's `/batch/` body. |
| `hub.py` | Hub facts for `hub_started` (counts from folder listing through `_fs`), own-material check, the bridge loop (start line, `hub_started`, daily claim and `daily_summary`). |
| `routes.py` | `GET /api/telemetry/notice`, `POST /api/telemetry/notice/dismiss` for the web notice (admins only). |
| `cli.py` | `hubzoid telemetry status | show | off | on`. |

### Off: any one wins (order shown in `status`)

1. `DO_NOT_TRACK` is `1`, `true` or `yes`.
2. `HUBZOID_TELEMETRY` is `0`, `false`, `off` or `no`. `log` prints each
   event as JSON to stderr and sends nothing. Any other value means on.
3. Saved off: `hubzoid telemetry off` (user config file; on a hosted hub,
   when `HUBZOID_DATA_DIR` is set, also the operational store, so a redeploy
   cannot switch it back on).
4. `CI` is set, unless `HUBZOID_TELEMETRY_URL` points somewhere other than ours.

Read from the process environment, plus the hub's `.env` for CLI commands run
in a hub folder (bridge processes already load `.env` into the environment).
A bad value falls back to the default. When off, no id file is created and no
socket is opened.

### Destination

`https://telemetry.hubzoid.com/batch/` (PostHog managed proxy, project
"Hubzoid SDK", US, IP discarded, GeoIP off). The project key ships in the code
(write only, like Mastra). `HUBZOID_TELEMETRY_URL` plus
`HUBZOID_TELEMETRY_KEY` send to the owner's own PostHog or any receiver of
PostHog's batch format. Every event carries `$process_person_profile: false`
and `$geoip_disable: true`, so even a redirected receiver makes no profile or
location.

### Ids

- `install_id`: random UUID. Laptop: user config file. Hosted (`HUBZOID_DATA_DIR`
  set): operational store key `telemetry_install_id`, so a container redeploy
  is the same install.
- `project_id`: random UUID per hub in the operational store
  (`telemetry_project_id:<hub folder name>`; the name stays local).
- Never passed to child processes through env.

### Common properties

`schema` (1), `hubzoid_version`, `python` (major.minor), `os`, `arch`,
`project_id` (in a hub), `mode` (`local` or `hosted`: `HUBZOID_DATA_DIR` set
or sign-in on), `internal` (`HUBZOID_TELEMETRY_TAG=internal`), `ci`.
`distinct_id` is the install id.

### Events

| Event | Hook | Fields |
|---|---|---|
| `cli_command` | New `hubzoid.cli:main` wrapping `app` (script entry and `python -m hubzoid`). Skipped for long-lived and internal commands: `run`, `gateway`, `service`, `slack run`, `inbound run`, `runner`, `check-hub`, and no command. | `command` (allow-list else `other`), `duration` bucket, `outcome` (ok, error, cancelled), `error_type`. `init` also: `model_kind`, `key_saved`, `interactive`. |
| `hub_started` | Bridge lifespan, 3 s after ready, in a background task. | Counts (bucketed) of agents, skills, workflows, schedules, evals, knowledge files, MCP connectors. `runtime`, `provider`. Booleans: sign-in, hosted MCP, Postgres, sandbox, channels (Slack, WhatsApp, Telegram, email), gateway. |
| `run_finished` | Chat turn end (`server._record_turn`, every surface), workflow run end (`workflows/outcomes.finished`, not when parked), scheduled markdown task end (`ScheduleState.record_fired`), eval suite end (`evals/suite.arun_cases`). Capped at 200 per process per UTC day. | `kind` (chat, workflow, task, eval), `trigger`, `surface`, `runtime`, `provider`, `model` (known list else other), `outcome`, `duration` bucket, `error_type`. |
| `milestone` | Claimed in state before sending, once per install. | `name`: `installed` (install id created), `first_run` (first `hub_started`), `first_answer` (first ok chat or workflow run), `first_answer_own_material` (first ok answer while the hub has a knowledge file outside the starter sample, or a Source), `first_correction_saved` (`hub_changes.apply` applied), `first_schedule_ran` (scheduled task or workflow ended), `first_teammate_added` (`AccessService.create_account`). |
| `daily_summary` | Bridge loop: for each of the last 7 closed UTC days, the first process to claim `telemetry_day:<project_id>:<date>` in the operational store sends it, if the day had activity. Then hourly. | `day`, `people` bucket, `chat_turns`, `chat_errors`, `workflow_calls`, calls by trigger, `changes_applied`, `changes_rejected`, `tokens` per provider and model (input, output). From `hz_usage` and `hz_hub_changes`. |

Model: kept only when it is `claude-local`, `codex-local` or in LiteLLM's model
price table (prefix stripped), else `other`. Error type: the class name when
it is a builtin, a `hubzoid.*` class or from a known dependency (httpx,
anthropic, openai, litellm, sqlalchemy, dbos, pydantic, claude_agent_sdk,
agents, mcp, asyncio), else `other`.

### Notices

- CLI: the first command of an install while on prints three lines to stderr
  (what is counted, what is never sent, how to see and turn off, docs link).
  Stored as shown; never in `log` mode output twice.
- Every hub start while on: one log line with the off command.
- Web app: a dismissible notice for admins (the local owner is one), once per
  person, dismissal stored on the server.
- CHANGELOG and UPGRADING, the starter `.env`, Railway and Maritime
  `env.example`: a commented `# HUBZOID_TELEMETRY=0` line with the link.
- `hubzoid doctor`: `telemetry.usage` info check (mode and reason).
- Dependencies: Codex analytics already off. When ours is off, the Claude
  Code child gets `DISABLE_TELEMETRY=1` and `DISABLE_ERROR_REPORTING=1`
  (documented Claude Code switches). LiteLLM's own `telemetry` flag is set off.

### Docs

`docs/telemetry.md` in simple words, like Agno's and Mastra's pages: what and
why, every event and field (checked against `schema.py` by a test), never
sent, the four ways off, see the payload, where it goes, dependencies,
deletion on request. Linked from `docs/README.md`, CHANGELOG and UPGRADING.
Not in the README.

## Scope and non-goals

- No page views or web analytics, no update check, no feature flags, no
  sampling.
- Owner-facing usage stays on the Usage page. OpenTelemetry export to
  PostHog is a separate ticket.
- Flagship hubs' own sample files are not yet in the own-material list (they
  live in their own repos). Their knowledge counts as own material for now.

## Testing plan

Focused tests only on the laptop (`tests/test_telemetry*.py`). The full suite
runs in CI on the PR. `tests/conftest.py` and the CI workflows set
`HUBZOID_TELEMETRY=0`, and the sender refuses to post under pytest unless a
test points it at a local collector.

1. Switch: each off route, `log`, saved off in file and store, CI with and
   without a custom URL, bad values, precedence and reason text.
2. Privacy: every builder's events against the schema, unknown fields dropped,
   values outside lists become `other`, no string over 64 characters, no
   path, email, URL or key shapes anywhere (nested too), error type and model
   allow-lists.
3. Never break work: endpoint refused, hanging, 500 and full queue. No
   exception escapes, CLI exit code unchanged, exit wait within 0.5 s, PID
   change starts a new sender.
4. State: install id created once, not created when off, survives a new
   process; hosted store id survives a "restart"; a milestone claimed by two
   processes is sent once; two bridges send one `daily_summary` per day.
5. CLI: `telemetry status`, `show` (sends nothing), `off`, `on`; notice once;
   excluded commands send nothing; `main()` keeps exit codes.
6. Hooks: chat turn, workflow end, eval suite, scheduled task, hub change
   apply and account create each produce the right event with a fake sender.
7. Docs: `docs/telemetry.md` names every event and field in the schema.

## End-to-end plan

A. Laptop, on a copy of `HubzoidTestHub/test-hub` with `HOME` and
`XDG_CONFIG_HOME` isolated:

1. `log` mode: payloads printed, a local collector receives nothing.
2. Local collector (`HUBZOID_TELEMETRY_URL` to a small capture server):
   every event type and its exact body.
3. Real PostHog (`telemetry.hubzoid.com`, tagged internal): init notice and
   `installed`, start line, `hub_started` and `first_run`, an answer from the
   sample (`first_answer`), an answer after adding a knowledge file
   (`first_answer_own_material`), a saved correction, a scheduled run, a
   teammate added, an eval suite, and a `daily_summary` for a seeded past day
   (labelled synthetic). Checked through the PostHog API and shown in
   PostHog's UI.
4. Off routes: `telemetry off`, `HUBZOID_TELEMETRY=0`, `DO_NOT_TRACK=1`,
   `CI=1`: nothing received, no id file on a fresh home.
5. Outage: unreachable and hanging endpoints, command times compared.
6. Web notice: shown to the owner, dismissed, gone after reload.

B. Server, the GCP VM `hubzoid-1` (local hosted mode if unavailable): branch
wheel, `HUBZOID_DATA_DIR` and sign-in on, systemd start. Start line in the
journal, events arrive with `mode=hosted`, the install id is the same after a
restart, a saved off survives a restart, `on` brings it back.

C. PostHog: a "Hubzoid SDK usage" dashboard with the funnel, weekly
retention, installs that ran, team use and errors, internal installs
filtered out.

Proof: `proof.html` with screenshots of PostHog and the web app, terminal
output for each case, and one line of unit test results.

## Definition of done

- Every event above is sent from laptop and hosted runs with only schema
  fields, and seen in PostHog.
- Each off route stops all sending at once, `log` prints and sends nothing.
- With the endpoint down or hanging, commands keep their exit code and finish
  within 0.5 s of their normal time.
- Notice on first CLI use, at every start and once in the web app.
- `docs/telemetry.md` lists every field, checked by a test.
- Hubzoid's own tests and CI send nothing.
- Reviewed once by Codex and once by an independent Claude agent, agreed
  fixes applied. Proof on the test hub and the server.

## Addendum, 5 Dec 2026: closer to Agno and Mastra

Founder direction: send about as much as Agno and Mastra, never chat content,
skip command options and web app usage, no web app notice. Reviewed with an
independent agent until both agreed.

- Location: rough location from the IP at the destination (GeoIP), IP not
  stored. Postal code and coordinates are dropped there. Needs the project's
  GeoIP step on.
- Errors: `error_where` and `error_line`, the deepest frame in Hubzoid's own
  code. No error text: many Hubzoid messages quote outside text (pg_dump
  output, provider errors, file names). With the version, the line points at
  the exact message in public source. A failed command's error is found
  behind its `typer.Exit` through `__cause__` and `__context__`.
- Exact `seconds` next to the duration buckets.
- System: full Python version, OS version, Linux distribution, install
  method, container, hosting provider (fixed lists). `caller` on CLI commands
  (Claude Code, Codex, Cursor, VS Code, terminal).
- `hub_stopped` with uptime and runs, per process. A crash sends nothing.
- Chat `tool_calls` count. Hub `tools` count.
- Daily: `active_hours`, median first-token time and chat time, cache-read
  tokens. No cost (derivable from tokens, notional on claude-local).
