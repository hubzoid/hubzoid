# Usage telemetry

Hubzoid sends anonymous usage data to its makers. It tells us whether
installs start, reach a first useful answer and keep being used, which
commands and runs fail and where in Hubzoid's code, which versions and
systems are still running, and roughly where in the world Hubzoid is used.
That is how we decide what to fix first.

It never includes your prompts, replies, files, knowledge, names, emails or
keys. Telemetry is **on by default**, the same way Agno and Mastra work, and
you can turn it off with one command.

This page is about Hubzoid's own usage data. Exporting your agents' traces
to your own tools (OpenTelemetry, Langfuse) is a separate feature: see
[observability](OBSERVABILITY.md).

## Turn it off

Any one of these turns it off. Nothing is sent from that moment.

```bash
hubzoid telemetry off
```

Or set either variable, in your shell, the hub's `.env` or your hosting
provider's settings:

```bash
HUBZOID_TELEMETRY=0
DO_NOT_TRACK=1
```

`hubzoid telemetry off` takes effect at once, also in a hub that is running. A
change to a running hub's `.env` or environment takes effect when the hub
restarts. An off anywhere wins: `HUBZOID_TELEMETRY=0` in the hub's `.env` turns
it off even when your shell says otherwise.

`hubzoid telemetry on` undoes `hubzoid telemetry off`. `hubzoid telemetry status`
says whether it is on and what decided it.

It is also off, with nothing to set, when:

- the `CI` or `GITHUB_ACTIONS` variable is set (GitHub Actions, GitLab CI and most
  CI services set one), unless you point `HUBZOID_TELEMETRY_URL` at your own destination,
- Hubzoid runs inside a test run (pytest), unless the destination is on the same
  computer (a local test collector).

When a hosted hub cannot read its saved setting (its database is down), nothing
is sent until it can.

When Hubzoid's counts are off, Hubzoid also turns off the usage reporting of
the Claude Code CLI it starts for `claude-local`
(`DISABLE_TELEMETRY` and `DISABLE_ERROR_REPORTING`). A running hub passes this
to Claude Code when it next restarts. Codex analytics is always off in Hubzoid.

## See exactly what is sent

```bash
hubzoid telemetry show
```

prints your install id, the destination and example events exactly as they
would be sent. It sends nothing.

To watch the real events instead of sending them, use log mode. Each event is
printed to the terminal and nothing leaves your computer:

```bash
HUBZOID_TELEMETRY=log hubzoid doctor
```

## How you are told

- The first `hubzoid` command on a computer prints a short notice once.
- A running hub writes one line to its log at start while usage data is on.
- `hubzoid doctor` lists whether usage data is on (`telemetry.usage`).

## What is sent

Every event has these fields:

| Field | Example | Meaning |
|---|---|---|
| `schema` | `1` | Version of this event format |
| `hubzoid_version` | `2.1.4` | Your Hubzoid version |
| `python` | `3.12.7` | Python version |
| `os` | `darwin`, `linux`, `windows` | Operating system |
| `os_version` | `15.2`, `24.04`, `11` | macOS version, Linux distribution version or Windows release |
| `distro` | `ubuntu`, `debian`, `alpine` | Linux distribution, from a fixed list |
| `arch` | `arm64`, `x86_64` | Processor type |
| `install_method` | `pip`, `uv`, `pipx`, `uv_tool`, `editable` | How Hubzoid was installed |
| `container` | `false` | Whether it runs in a container (Docker, Kubernetes) |
| `hosting` | `railway`, `render`, `fly`, `cloud_run`, `ci`, `docker`, `local`, `other` | Hosting provider, from a fixed list of environment markers. Without one: `ci` on another CI service, `docker` in a container, `other` for a hosted hub on its own server, else `local` |
| `mode` | `local` or `hosted` | Laptop or a deployment with sign-in or a data folder |
| `project_id` | a random id | Random id for one hub on one deployment (hub events only) |
| `internal` | `false` | True only on Hubzoid's own test machines |
| `ci` | `false` | True when the `CI` or `GITHUB_ACTIONS` variable is set |

PostHog also works out a rough location (country, region, city and time zone)
from the connection the event arrives on, then throws the IP address away.
On a hosted hub this is the location of its data centre. `hubzoid telemetry
show` cannot display it, because it is added at the destination.

Each event also carries a random install id, made on first use and kept in
`~/.config/hubzoid/telemetry.json` (on a hosted hub, in its own database).
Delete that file for a new id. The id is random and is not linked to you,
your computer or your account.

There are eight events.

### Loops and repeats

A schedule every minute, an assistant that runs `hubzoid status` in a loop or
a hub that keeps restarting should not send thousands of identical events.
So repeats are folded:

- Two events are the same kind when everything but their numbers matches,
  such as a `status` command that worked, or a scheduled workflow run on one
  model that failed at one place.
- Each kind is sent as it happens the first 3 times in a UTC day.
- Later ones are counted, and go out at most once an hour per kind as one
  event of the same name with `count` (how many it stands for). Its numbers
  (`seconds`, `tool_calls`, `uptime`, `runs`) are then totals, and
  `seconds_max` is the slowest. An event without `count` stands for one.
- The counts are kept next to the install id (in
  `~/.config/hubzoid/telemetry-folds.json`, or the hosted hub's database), so
  short commands and restarts are counted too. What a process held goes out
  with the next event, command or hourly check.

A new kind of event, such as a new error, is always sent at once. A
scheduled workflow that runs every minute sends about 27 events a day and
they add up to all 1,440 runs.

### `cli_command`

One per `hubzoid` command you run. Long-running commands (`hubzoid run`,
`gateway`, `service`, `runner`, the Slack and inbound listeners) are counted by
the hub itself instead. The test question `hubzoid run` asks its model as it
starts is counted as `check-model`: a failed one sends `error_type`
`claude_code_missing` (Claude Code missing or signed out), `codex_not_ready`
(Codex missing, signed out, or a version Hubzoid won't use) or
`model_no_answer`.

| Field | Values |
|---|---|
| `command`, `subcommand` | The Hubzoid command name, such as `init` or `doctor`. Anything else becomes `other` |
| `duration` | `under_1s`, `1_5s`, `5_30s`, `30s_2m`, `2_10m`, `over_10m` |
| `seconds` | How long it took, to a tenth of a second |
| `outcome` | `ok`, `error`, `cancelled` |
| `error_type` | The error's class name, such as `TimeoutError`, when it comes from Python or a known library. Otherwise `other`. A command that printed its problem and exited with no error behind it sends `exit_1` (its exit code), or a fixed kind the command names, such as `invalid_case` |
| `error_where`, `error_line` | Where in Hubzoid's own code the error surfaced, such as `hubzoid.workflows.runtime:start` and `212`, or for a plain exit the command's function, such as `hubzoid.cli:doctor`. With the version, this points at one line of Hubzoid's public source. Never the error message |
| `failed_checks` | `doctor` only: the ids of the checks that failed, such as `hub.agents_md` or `model.credentials`. Only ids from Hubzoid's own list of checks are sent; anything else is sent as `other`. A check the hub names itself is sent by its kind only: `eval.case` for an eval case, `probe.check` for a `hub.manifest.yaml` probe. With it, `error_type` is `not_a_hub` (the folder has no AGENTS.md), `checks_failed` or `evals_pending`. A failed `eval run` sends `case_error`, `judge_error` or `cases_failed` |
| `caller` | What started the command: `claude_code`, `codex`, `cursor`, `vscode`, `terminal` or `other` |
| `model_kind` | `init` only: `claude-local`, `codex-local`, `openrouter`, `anthropic`, `openai`, `bedrock` or `other` |
| `key_saved` | `init` only: whether a provider key was saved. Never the key |
| `interactive` | `init` only: whether it ran at a terminal |
| `count`, `seconds_max` | Folded repeats only (see above) |

No arguments, paths, hub names or option values are sent.

### `hub_started`

One each time a hub starts. Counts and yes/no answers only. File and agent
names are never sent.

| Field | Values |
|---|---|
| `agents`, `skills`, `workflows`, `schedules`, `evals`, `knowledge_files`, `connectors`, `tools` | How many there are |
| `runtime` | `claude-local`, `codex-local`, `litellm`, `bedrock` |
| `provider` | The model provider, such as `anthropic` or `openrouter`, from a fixed list |
| `sign_in`, `mcp_server`, `postgres`, `sandbox`, `slack`, `whatsapp`, `telegram`, `email`, `gateway` | Whether each is turned on |
| `own_material` | Whether the hub holds knowledge files beyond the starter sample |
| `model_ready` | Whether the hub's model has its sign-in or key, as `hubzoid doctor`'s `model.credentials` finds it: a signed-in Claude Code or Codex, or the provider's key. No model call is made for it, and nothing leaves the machine. Absent for a Bedrock model (its check asks AWS) and when it could not be checked. Whether the model then answered is the `check-model` command (see `cli_command`) |
| `count` | Folded restarts with the same setup only (see above) |

### `page_opened`

One each time a browser loads a page of the hub's web app, with repeats
folded (see above). Only the kind of page is sent, never its address, a
conversation or who opened it.

| Field | Values |
|---|---|
| `page` | `chat` (the chat page, a conversation or a new chat), `shared` (a shared conversation), `sign_in`, `account`, `console` (Settings), `workspace` (sources, requests, inbox, workspace) |
| `count` | Folded repeats only (see above) |

### `message_sent`

One when a chat message reaches the hub, before any answer, with repeats
folded (see above). With `run_finished` it shows a message that never got an
answer. Background tasks handed to the hub are not messages, and neither is
answering one again (regenerate, continue, compare); an edited message is.
Never the message itself.

| Field | Values |
|---|---|
| `surface` | As in `run_finished`: `web` for the chat page, `api` for an API key or an embedding app, or the channel |
| `runtime`, `provider`, `model` | As in `run_finished`, for the hub's model |
| `attachments` | Whether the message carried a file or an image. Never which |
| `count` | Folded repeats only (see above) |

### `run_finished`

One per finished chat turn, task handed over through MCP, workflow run,
markdown task or eval run, with repeats folded (see above). A run that waits
for a person is counted when it finishes.

| Field | Values |
|---|---|
| `kind` | `chat`, `workflow`, `task`, `eval` |
| `trigger` | `chat`, `schedule`, `manual`, `event`, `mcp`, `eval`, `api`, `tool`, `cli`, `console`, `ci` |
| `surface` | `web`, `api`, `slack`, `whatsapp`, `telegram`, `email`, `mcp`, `workflow`, `github` |
| `runtime`, `provider` | As in `hub_started` |
| `model` | The model's family, built from fixed words and version digits: `claude-sonnet-4`, `gpt-5-mini`, `o3`, `gemini-2.5-flash`, `llama`, `claude-local`, `codex-local`. Anything else, such as a custom deployment name, becomes `other`; the name itself is never sent. A run that names no model (a workflow) reports the hub's own |
| `outcome` | `ok`, `error`, `cancelled`, `stopped` (a workflow that stopped itself cleanly, or a markdown task that ended without finishing its work). An eval run with a failed case is `error` |
| `duration`, `seconds` | As in `cli_command` |
| `error_type` | As in `cli_command`, or a fixed failure kind such as `rate_limit` |
| `error_where`, `error_line` | As in `cli_command` |
| `tool_calls` | Chat only: how many tool calls the answer made. Never which tools |
| `cases`, `cases_failed`, `cases_errored`, `cases_answered`, `judge_errors` | Eval runs only: how many cases ran, did not pass, broke while running, ran to an answer (a judge timeout included), or had a judge that could not grade them. A failed eval run's `error_type` is then `case_error`, `judge_error` or `cases_failed`. Never a case's name, answer or reason |
| `case_errors` | Eval runs only: how many cases (`stage` `case`) and judges (`stage` `judge`) broke with each cause: `error_type` (the error's class, or a fixed kind such as `timeout`, `judge_timeout`, `unfaked_mcp`, `unparsed_verdict` or an agent failure kind such as `usage_limit`), `error_where` and `count`. The ten most common. Never a message |
| `count`, `seconds_max` | Folded repeats only (see above) |

### `hub_stopped`

One when a hub process stops cleanly. It is queued as soon as the process is
asked to stop, so a hub held open by a web app tab still sends it. A crash
sends nothing. A deployment
with several hub processes sends one per process. A hub that stops within
seconds of starting, before its `hub_started` went out, sends `hub_started`
first, so every stop has its start.

| Field | Values |
|---|---|
| `uptime` | How long the process ran, in seconds |
| `runs` | Runs it finished |
| `reason` | `stopped` |
| `count` | Folded repeats only (see above) |

### `milestone`

Sent once per install, the first time each of these happens. A milestone
counts as sent only when the destination accepted it, so one lost to a
command that ended mid-send, or to a destination that was down, goes with
the next event. Its id is fixed per install, so a repeat is kept once.

| `name` | When |
|---|---|
| `installed` | The first event from a new install, whichever command sends it |
| `first_run` | A hub started |
| `first_page_opened` | A page of a hub's web app was opened in a browser |
| `first_message_sent` | A chat message reached a hub |
| `first_answer` | A chat, workflow or task finished well, an eval case ran to an answer, a hub tool answered over MCP, or `hubzoid test` got a reply |
| `first_answer_own_material` | The same, on a hub with your own knowledge files |
| `first_correction_saved` | A proposed hub change was applied |
| `first_schedule_ran` | A scheduled task or workflow ran |
| `first_teammate_added` | Another person was given access |

### `daily_summary`

A running hub sends one per finished UTC day it was used, counted from its own
usage records. It is one row per hub: an install that runs several hubs sends
one for each, with the same install id and each hub's own `project_id`, so
add them up per install for the install's day.

| Field | Values |
|---|---|
| `day` | The date, such as `2026-12-05` |
| `people` | How many people used it: `0`, `1`, `2_5`, `6_20`, `21_plus` |
| `chat_turns`, `chat_errors`, `workflow_calls`, `workflow_errors`, `scheduled_calls`, `mcp_calls`, `eval_calls` | Counts |
| `changes_applied`, `changes_rejected` | Hub changes decided that day |
| `active_hours` | How many hours of the day it was used |
| `median_first_token_ms`, `median_chat_seconds` | How fast chat answers started and finished, as the middle value |
| `tokens` | Tokens per model: `provider`, `model` (as in `run_finished`), `input`, `output`, `cache_read` |

## What is never sent

- Prompts, replies, messages, tool names or tool results
- File names, file contents, knowledge, agent, skill, workflow, connector or hub names
- People's names, emails, accounts or how many accounts exist beyond the `people` bucket
- IP addresses (the destination uses them for a rough location, then drops them),
  exact locations (postal code, coordinates), hostnames or paths
- Keys, tokens, passwords or any setting's value
- Command arguments or options, error messages or stack traces

## Where it goes

Events go to `https://telemetry.hubzoid.com`, a PostHog project run by the
Hubzoid team. The project works out a rough location, then discards IP
addresses, postal codes and coordinates. No person profiles are made. Sending happens on a background thread with a
3 second limit and no retries: a slow or failing destination never slows or
stops Hubzoid. A command waits at most half a second at exit (a second and a half when its last events are already being sent), a server at most
two seconds.

To send the events to your own PostHog instead, set
`HUBZOID_TELEMETRY_URL` and `HUBZOID_TELEMETRY_KEY`.

`HUBZOID_TELEMETRY_TAG=internal` marks events from the Hubzoid team's own
machines (`internal: true`), so they can be left out of the counts.

## Questions

Open an issue at [github.com/hubzoid/hubzoid](https://github.com/hubzoid/hubzoid/issues).
To have the events of an install id deleted, include the id from
`hubzoid telemetry status`.
