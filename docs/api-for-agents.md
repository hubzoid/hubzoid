# The API for AI agents

This page is for an AI agent, or any program, that sets up, checks and runs a
Hubzoid deployment for a person: a coding agent such as Claude Code or Codex,
an agent framework, or your own script. It uses the same
[Hubzoid API](api.md) as everything else. This page is the map: how to sign
in, how to find the routes you may call, the conventions they share, and the
recipes for the common jobs.

To ask an agent a question or put the chat in your own app, see
[The Hubzoid API](api.md) and [Embedding](embedding.md) instead.

## Set up

The person makes a key for the agent and gives it two environment variables.

```bash
hubzoid auth login --server https://hub.example.com
hubzoid auth keys create "Coding agent" --operations read,manage --days 30
```

```bash
export HUBZOID_SERVER=https://hub.example.com
export HUBZOID_API_KEY=hzp_...   # printed once by the command above
```

| The agent should | Key operations |
|---|---|
| Only look: status, settings, evals, usage, audit | `read` (`--preset read`) |
| Also change the hub: settings, secrets, connectors, access, reload, run evals | `read,manage` |
| Also decide approvals and questions as the person | add `approve`. Leave it out unless the person wants exactly that |

A key acts as the person who made it, within their access at the moment of
each call. It never does more than they may. The key can also be made in the
web app, under Settings, Account, Security.

Check the key works:

```bash
hubzoid api GET /api/auth/session
```

`hubzoid api` reads `HUBZOID_SERVER` and `HUBZOID_API_KEY`, prints the answer
as JSON, and exits non-zero with the error as JSON when the call fails: 2
invalid input, 3 not allowed, 4 conflict, 5 unavailable. Any
HTTP client works the same way with `Authorization: Bearer $HUBZOID_API_KEY`.

## Find what you may do

| Call | Answers |
|---|---|
| `hubzoid api list [AREA]` | Every published route as JSON: method, path, stability, the key operations that may call it, and a summary. `AREA` keeps routes whose path contains it, for example `hubs`, `evals` or `access` |
| `hubzoid api METHOD PATH --schema` | One route's parameters, request body and responses, and calls nothing |
| `GET /api/me/access` | The agents the person may use and their capabilities on each |
| `GET /api/admin/capabilities` | What the person may do in Settings |
| `GET /portal/api/hubs` | The deployment's hubs (agents) the person administers |
| `GET /api/openapi.json` | The whole reference. `/docs` shows it to a person |

`hubzoid api list` and `--schema` read the deployment's own reference, so they
always match the version it runs.

## Conventions

| Convention | What to do |
|---|---|
| Hub-scoped routes | `/api/hubs/{hub_id}/...` takes the hub key: the lowercase hub folder name, as `/portal/api/hubs` lists it. A deployment of several hubs sends each to the right hub |
| Errors | JSON with a `detail`: `{"code": "...", "message": "..."}`, or a sentence. Act on `code` |
| Revisions | Settings, policies, budgets and the administration config return a `revision` when read, and secrets and access grants take one too. Send it back as `expected_revision` when you write (`absent` for something new). `409` means someone changed it since: read again, then decide again |
| Validate first | Settings, approval policy (`/api/hitl/config`), workflow access, budgets and the administration config each have a `validate` route that checks a change without writing it |
| Plans | The administration config changes by plan: `POST /api/admin/config/plans` returns a plan with a diff and a `digest`, and `POST /api/admin/config/plans/{id}/apply` applies exactly that plan |
| Long work | Reloads and eval runs answer `202` with a URL to poll, and never block the call |
| Idempotency | Starting a run or a reply accepts an `Idempotency-Key` header. The same key returns the same run |
| Stability | `beta` routes may change in any release, and the changelog says when. See [Stability](api.md#stability) |

## Check and run a hub

### Is it up?

```bash
hubzoid api GET /api/hubs/support/status
```

```json
{"hub": "support", "supervised": true, "state": "ready", "pid": 4123,
 "since": 1797531754.4, "restarts": 1, "last_exit": "", "error": "",
 "retry_in": null, "reload_needed": []}
```

`state` is `starting`, `ready`, `draining`, `restarting`, `stopped` or
`failed`. `reload_needed` names files changed since the hub started that it
reads only at start. `supervised: false` means the hub runs without
`hubzoid run` or `hubzoid gateway`, so reload and the log are not available
(`409 not_supervised`).

### Read its log

```bash
hubzoid api GET "/api/hubs/support/logs?lines=200"
```

The last 1 to 1000 lines of the hub's output, with secrets and tokens
redacted. Only organization administrators read a log, because it can hold
what people asked, and each read is recorded in the access audit.

### Apply a change: reload

After a change to the hub's files, `.env` or settings, restart the hub:

```bash
hubzoid api POST /api/hubs/support/reload --data '{"grace": 30}'
```

The hub's folder is checked first, the way `hubzoid reload` does. A folder
with problems answers `422 hub_has_problems` with the `problems` and the hub
keeps running. Otherwise the answer is `202` with the status URL, and the hub
finishes its current replies (up to `grace` seconds, 0 to 600) and restarts.
Poll the status until `state` is `ready` with a new `pid`. While the hub is
down the status itself can answer `503` for a few seconds: keep polling. A
second reload within a few seconds answers `409 reload_running`.

### Run its evals

```bash
hubzoid api POST /api/hubs/support/evals/runs --data '{"cases": ["refund-window"]}'
hubzoid api GET /api/hubs/support/evals/runs/<run_id>
```

Leave `cases` out to run every enabled case, and send `"judge": false` to skip
the judge. The start answers `202` with the `run_id` and a `Location`. The run
ends as `passed`, `failed`, `error` or `cancelled`, with `passed`, `total`,
the `failed` case names and a `result` link to every case's checks and
answers. One run goes at a time (`409 eval_running`). See
[Evals](evals.md#start-from-the-api).

### Check its setup

`POST /api/hubs/{hub_id}/doctor` runs the hub's checks. `GET
/api/hubs/{hub_id}/get-started` shows its Get started cards, when it has any.
See [Hub settings](hub-settings.md).

## Change a hub

| Job | Routes | Notes |
|---|---|---|
| Settings | `GET`, `PUT /api/hubs/{hub_id}/settings`, `.../settings/schema`, `.../settings/validate` | Validate, write with `expected_revision`, then reload. [Hub settings](hub-settings.md) |
| Hub files | `GET /api/chat/authoring/files`, `.../files/content?path=`, `.../files/versions?path=` | Read. To change a file, propose it with `POST /api/hub-changes` or commit it to the hub's Git repository |
| Secrets | `GET`, `PUT`, `DELETE /api/hubs/{hub_id}/secrets/{name}`, and `/api/secrets/{name}` for the whole deployment | Lists show names and status, never values. [Secrets](secrets.md) |
| Connectors | `/portal/api/connectors`, `.../{id}/test`, `.../{id}/agents/{hub}` | Add, test, and give an agent a connector. `GET /api/connections` lists the person's own logins |
| Approval policy | `GET`, `PUT /api/hitl/config`, `POST /api/hitl/config/validate` | Which tools need an approval. [Approvals](approvals-and-hub-changes.md) |
| Workflow access | `/api/workflow-access` and its `validate`, `diff`, `explain`, `resources`, `subjects` | Who may run which workflow. [Workflow identity](workflow-identity.md) |
| Access | `GET /portal/api/access`, `POST /portal/api/access/grant`, `.../revoke`, `.../apply`, `GET /portal/api/people` | A grant above the person's own ceiling becomes a change request for a person to confirm. [Access management](access-management.md) |
| Budgets | `GET`, `PUT /portal/api/hubs/{hub}/budgets`, `.../validate` | [Budgets](budgets.md) |
| Schedules | `GET /portal/api/schedules`, `.../{schedule_id}/runs`, `POST .../{schedule_id}/{action}` | [Schedules](schedule.md) |
| Knowledge | `/api/chat/retrieval/collections`, `.../collections/{cid}/jobs`, `/api/chat/retrieval/queries`, `.../health` | Collections an agent searches |
| Administration config | `GET /api/admin/config`, `.../validate`, `.../plans`, `.../plans/{id}/apply`, `.../export` | Organization administrators only |
| Usage and audit | `GET /portal/api/usage`, `.../usage/people`, `/portal/api/audit`, `/portal/api/access-changes` | [Audit](AUDIT.md) |

Run `hubzoid api list <area>` for the exact routes and `--schema` for their
bodies.

## What stays with a person

Some steps always need the person, whatever the key holds:

- A key never signs in or out, changes a password or two-step sign-in, or
  makes or revokes keys.
- A key never confirms or rejects an access change request.
- Approvals and questions need the person's session, or a key with `approve`.
- A hub change proposed with a key always waits for review in the web app.
- Secret values are write-only: no route returns one. When the agent does
  not need to see a value, the person sets it themselves with
  `hubzoid secrets set` or in Settings, so it never passes through the agent.

## Troubleshooting

| You see | Why |
|---|---|
| `401` | No key, or it expired or was revoked |
| `403 key_not_allowed` | The key lacks the operation (`read`, `manage`, `approve`) the route needs |
| `403 permission_denied` | The person may not do this, for example read a log without being an organization administrator |
| `404` on `/api/hubs/{hub_id}/...` | The hub key is wrong, or the person does not administer that hub |
| `409 not_supervised` | The hub runs without `hubzoid run` or `hubzoid gateway`, so it cannot be reloaded or its log read here |
| `409 reload_running`, `409 eval_running` | Wait for the reload or run in progress, then try again |
| `409` with a revision | Someone changed it since you read it. Read again |
| `422 hub_has_problems` | The reload was refused. Fix the `problems`, then reload again |
| `503` while polling status | The hub is restarting. Poll again |
