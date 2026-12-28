# Deploying Hubzoid

`hubzoid run` is the production entry point. It serves Hubzoid's own web app,
runs every hub of the deployment and restarts a hub that stops. Wrap it in
systemd or a container platform, and put a reverse proxy in front of its
public port for TLS.

```bash
cd /opt/hubzoid/agents                 # the folder with hubzoid.yaml, or one hub folder
hubzoid doctor .                       # check before you start
hubzoid run --host 0.0.0.0 --port 3080 --no-open
```

To restart or release a deployment that already runs, follow
[Restarts and releases](restarting.md). For accounts, owners and permissions,
start with [ADMINISTRATION.md](ADMINISTRATION.md). Moving a 1.x deployment off
Open WebUI is in
[upgrading to 2.0](UPGRADING.md#upgrading-to-20-open-webui-removed). Test a
copy of the deployment before a production upgrade.

## Choose a path

| Path | Use when |
|---|---|
| [A. Native venv and systemd](#path-a-native-venv-on-a-single-linux-box) | One Linux box with one to three agents. Cheapest and simplest. Pick this unless you have a reason not to. |
| [B. Docker](#path-b-docker) | `pip install` fails on your target OS (Python version, missing system libraries), or you want the reviewed dependency set. |
| [C. ECS, Kubernetes or another orchestrator](#path-c-ecs-kubernetes-other-orchestrators) | Your organization requires infrastructure as code or a managed orchestrator, or you want each agent as its own service. The image from Path B is the entry point. |
| [D. A hosting provider (Railway, Maritime)](#path-d-a-hosting-provider) | You want no server of your own. |

## Supported topologies

| Topology | Databases | Notes |
|---|---|---|
| One hub on one machine (`hubzoid run` in the hub folder) | SQLite files under `<hub>/.hubzoid/` | The quick start. Back up with `hubzoid backup`. |
| Several hubs behind one web app on one machine (`hubzoid run` with a `hubzoid.yaml`) | One shared SQLite operational database in the deployment's state folder (`.hubzoid/`, or `--data-dir`), one SQLite DBOS file per hub | The common production shape. Each hub runs and restarts on its own. |
| Either of the above with PostgreSQL | `DATABASE_URL` for Hubzoid and DBOS | For production that needs managed backups or a separate database server. |
| The Docker image | SQLite on a volume, or PostgreSQL | See Path B. |
| Each hub as its own service behind one web app (ECS, Kubernetes) | PostgreSQL | One edge service runs `hubzoid run` with the deployment file. Each hub runs `hubzoid run <hub> --behind <public URL>`. See [Run an agent as its own service](#run-an-agent-as-its-own-service). |

For every shape:

- Each hub has one bridge process. Set your orchestrator to stop the old copy
  before it starts the new one.
- Keep SQLite files on a local disk. Use PostgreSQL when processes run on
  different machines.
- Give each hub its own SQLite DBOS file.

## Settings reference

Set these in the deployment's `.env` (next to `hubzoid.yaml`), the process
environment, or a hub's `.env` for that hub only.

| Setting | Default | What it does |
|---|---|---|
| `HUBZOID_AUTH` | off | `true` turns sign-in on. Required for any deployment other people reach. See [authentication](auth.md). |
| `HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK` | off | With sign-in off, only a request from this machine is the local owner. `true` keeps the earlier rule: anyone who reaches the port acts as the owner. Use it only on a network you trust. |
| `HUBZOID_PUBLIC_URL` | unset | The HTTPS address people open. In `hubzoid.yaml` deployments, set `public_url` there instead. |
| `HUBZOID_HOST` | `127.0.0.1` | Interface the public port binds to (or `--host`). `0.0.0.0` needs sign-in. The bridge stays on 127.0.0.1. |
| `PORT`, `BRIDGE_PORT` | `3080`, first free from `8000` | Public port and bridge port. Leave `BRIDGE_PORT` unset in a `hubzoid.yaml` deployment. |
| `HUBZOID_TRUSTED_PROXIES` | loopback and private networks | Proxies whose `X-Forwarded-For` is believed: addresses or networks, comma-separated, or `*` when the port is reachable only through your proxy. Setting it replaces the private-network default. |
| `HUBZOID_SECRET_KEY` | a `secret.key` file | The deployment key. See [secrets](secrets.md#the-deployment-key). |
| `HUBZOID_REQUIRE_SECRET_KEY` | off | `true` refuses to start without `HUBZOID_SECRET_KEY` instead of making a key file. `hubzoid secrets new-key` prints a key for your secret store. |
| `DATABASE_URL` | SQLite | PostgreSQL for Hubzoid and DBOS. |
| `HUBZOID_OPERATIONAL_DB`, `HUBZOID_DBOS_DB` | `DATABASE_URL` | Keep Hubzoid's tables and DBOS in separate databases. |
| `HUBZOID_DB_POOL_SIZE`, `HUBZOID_DB_MAX_OVERFLOW` | 5, 10 | Connections each process keeps, and how many more under load. Every bridge, the edge, the workflow owner's lock connection and DBOS add up: keep the total under the database's limit. |
| `HUBZOID_DB_POOL_RECYCLE` | no recycling | Seconds before a connection is replaced. Set it below the idle timeout of the database or a proxy. |
| `HUBZOID_DB_POOL_TIMEOUT` | 30 | Seconds to wait for a free connection. |
| `HUBZOID_DB_CONNECT_TIMEOUT` | driver default | Seconds to open a connection. |
| `HUBZOID_SLOW_REQUEST_MS`, `HUBZOID_CHATTY_REQUEST_SQL` | 1000, 100 | A request that takes longer, or runs this many SQL statements or more, is logged as a warning with its path, time and statement count. |
| `HUBZOID_SERVER_TIMING` | off | `1` adds each request's time and SQL statement count to a `Server-Timing` response header, for measuring. |
| `HUBZOID_LOG_FORMAT` | `text` | `json` writes one JSON object per log line, for CloudWatch Logs Insights or a SIEM. Under `hubzoid run` a JSON line from a hub or the edge is printed as it is. Text lines keep the `[name]` in front. |
| `HUBZOID_AUDIT` | `off` | `log`, `db` or `both` records every tool call, sign-in and admin change. See [the audit log](AUDIT.md). |
| `HUBZOID_BACKUPS` | `weekly` | `daily`, `weekly` or `off`. See [scheduled backups](BACKUP.md#scheduled-backups). |
| `HUBZOID_IN_APP_EDITING` | off | See [in-app editing](#in-app-editing). |
| `HUBZOID_DISABLE_WEB_SEARCH` | off | `true` removes the `web_search` tool from the agent. |
| `HUBZOID_DISABLE_HTTP_GET` | off | `true` removes the `http_get` tool from the agent. |
| `HUBZOID_HTTP_GET_PRIVATE_HOSTS` | unset | Hosts on a private or local address that `http_get` may reach, comma separated (an intranet page, a local test server). Without it `http_get` reaches public addresses only, and never a cloud metadata address. |
| `HUBZOID_DISABLE_PROMPT_CACHE` | off | `true` stops marking the agent's instructions for the provider's prompt cache. |
| `HUBZOID_CACHE_TTL` | `1h` | How long the provider keeps the prompt cache. `5m` is cheaper per write. |
| `HUBZOID_PASSWORD_HASH_CONCURRENCY` | `4` | How many password checks run at once. Lower it on a small machine. |
| `HUBZOID_FORWARDED_PROTO_HEADER` | unset | A header your front door sets to the scheme people used, trusted over `X-Forwarded-Proto` (`CloudFront-Forwarded-Proto` behind CloudFront and a plain-HTTP load balancer). Set it only when nothing else can reach the port. |
| `HUBZOID_START_CONCURRENCY` | `3` | How many hubs `hubzoid run` starts at once in a deployment of several hubs. Lower it on a small machine. |
| `HUBZOID_GATEWAY_BRANDING` | the first hub's `branding/` | Which logo and colours the shared web app uses when several hubs run together: a hub's slug, or a folder that holds a `branding/` folder. |
| `HUBZOID_IN_CONTAINER` | unset | Any value: treat this process as running in a container. With sign-in off and `HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK`, the web app then keeps warning that anyone who reaches the port acts as the owner, even when it listens on loopback inside the container. |
| `HUBZOID_VISION_MAX_EDGE`, `HUBZOID_VISION_MAX_IMAGES` | `1568`, `4` | Images shown to the model (`HUBZOID_VISION`, on by default): the longest side in pixels after resizing, and how many per message. |
| `HUBZOID_DISABLE_EDGE` | | No longer read. The start says it is ignored: the edge serves the web app. Remove it. |

Agent turns on Amazon Bedrock AgentCore ([AWS](deploy/aws.md)). The AWS template sets all of these:

| Setting | Default | What it does |
|---|---|---|
| `HUBZOID_RUNNER` | `local` | `agentcore` runs each agent turn and its tools on an AgentCore runtime, one microVM per chat. The hub service keeps chats, sign-in, channels, workflows, schedules and approvals. |
| `HUBZOID_AGENTCORE_RUNTIME_ARN` | unset | The runner's runtime. |
| `HUBZOID_AGENTCORE_QUALIFIER`, `HUBZOID_AGENTCORE_REGION` | `DEFAULT`, the ARN's region | The runtime's endpoint and region. |
| `HUBZOID_AGENTCORE_ENDPOINT` | unset | A runner's own address to call instead of the runtime ARN: it receives `POST <address>/invocations` directly, for a runner you host yourself. |
| `HUBZOID_MCP_HOST` | `local` | `agentcore`: the hub's MCP server also runs as an AgentCore MCP runtime, with this hub's sign-in. |
| `HUBZOID_MCP_AGENTCORE_URL`, `HUBZOID_MCP_RUNTIME_NAME` | unset | That runtime's address, or its name to look the address up. Sign-in issues tokens for it. |
| `HUBZOID_ROLE` | unset | Set inside the runtimes only: `runner` or `mcp` (`hubzoid runner start`). Such a process never migrates the database, schedules or answers channels. |
| `HUBZOID_IMAGE` | unset | The image tag. A runner runs a call only for the same Hubzoid version and image as the hub service. |

Sending your agents' traces to your own tools (OpenTelemetry) is in
[OBSERVABILITY.md](OBSERVABILITY.md). Hubzoid's own anonymous usage data, on
by default, and how to turn it off (`HUBZOID_TELEMETRY=0`) are in
[telemetry.md](telemetry.md).

## SQLite or PostgreSQL

SQLite is the default and needs no setup. It suits one machine with one bridge
per hub. Choose PostgreSQL for a managed database, point-in-time backups, or
processes on more than one machine.

```bash
pip install "hubzoid[postgres]"
# in the hub's environment, or the deployment's .env next to hubzoid.yaml:
DATABASE_URL=postgresql+psycopg://hubzoid:<password>@db.internal:5432/hubzoid
```

Use the `postgresql+psycopg://` form. Hubzoid installs the psycopg 3 driver
only.

| Tables | Owner | Upgraded by |
|---|---|---|
| `hz_*` (accounts, chats, connectors, access, audit, usage, workflow state) | Hubzoid | Hubzoid migrations |
| schema `dbos` (runs and checkpoints) | DBOS | DBOS |

Accounts, sessions, conversations, permissions and personal MCP connector
credentials use Hubzoid's operational database. Hosted MCP authenticates
through Hubzoid OAuth. Registered bridges fail on conflicting database
settings instead of falling back to another store.

- **SQLite in production.** The supported envelope is one host with durable
  local storage, one bridge per hub, one shared operational database and
  separate per-hub DBOS databases. Do not add bridge replicas or put these
  files on NFS. `hubzoid doctor` fails SQLite on a network filesystem
  (`db.network_fs`).
- **Sizing.** There is no certified maximum hub or user count. Size the
  machine for the actual workload.
- **Rehearse.** Before rollout, rehearse backup and restore, and killing a
  workflow mid-step, on a copy of the deployment. Completed steps must remain
  checkpointed and interrupted side effects must be idempotent.
- **Watch** disk space, backup age, workflow health and lock errors.
- **Moving from SQLite to PostgreSQL** is not automated in this release.
  Start PostgreSQL deployments fresh, or copy the data yourself. Back up
  PostgreSQL with `pg_dump` ([BACKUP.md](BACKUP.md)).

## Configuration layers and AWS secrets

Settings come in layers. Each layer is a local file or environment, plus an
optional JSON secret in AWS Secrets Manager. A deployment that names no secret
is unchanged: hub `.env` files load as before, boto3 is not imported and
nothing calls AWS.

### Precedence

Lowest first. A later row overrides an earlier one, for the processes it
reaches.

| # | Layer | Source | Secret named by | Reaches |
|---|---|---|---|---|
| 1 | Built-in | Hubzoid defaults | | every process |
| 2a | Deployment, 0.9.x compatibility | Sign-in keys (`OAUTH_*`, `OPENID_*`, `GOOGLE_CLIENT_*`, `ENABLE_SIGNUP`, `ENABLE_LOGIN_FORM`, `ENABLE_OAUTH_SIGNUP` and similar) and `HUBZOID_PUBLIC_URL` from hub `.env` files, only when 2b and 2c do not set them | | `hubzoid run`, and the hubs it starts |
| 2b | Deployment | The deployment's process environment and the `.env` next to `hubzoid.yaml` (systemd `EnvironmentFile`, shell). Standalone `hubzoid run`: the hub `.env` and the process environment | | see below |
| 2c | Deployment secret | JSON secret | `AWS_SECRET_NAME` in the deployment's environment. Standalone: in the hub `.env` or the environment | see below |
| 3a | Hub | `<hub>/.env` | | that hub's bridge, inbound, Slack and agent runtime |
| 3b | Hub secret | JSON secret | `HUBZOID_HUB_SECRET_NAME` in `<hub>/.env` | same as 3a |
| 4a | Restricted | `<hub>/restricted/.env` | | that hub's restricted tools, in the bridge process |
| 4b | Restricted secret | JSON secret | `HUBZOID_RESTRICTED_SECRET_NAME` in `restricted/.env` | same as 4a |

- **Within a layer, the secret wins over the file.** A key a secret overrides
  is logged by name, never by value.
- **Across layers, the more specific layer wins.** A hub in a deployment of
  several hubs applies the deployment secret before its own `.env`.
- **A standalone hub treats its `.env` as the deployment layer.** There the
  deployment secret is applied after the `.env` and wins over it: load `.env`,
  then let the secret override.
- **One hub cannot redirect the deployment.** In a deployment of several hubs,
  `AWS_SECRET_NAME` in a hub `.env` is ignored with a warning. Use
  `HUBZOID_HUB_SECRET_NAME` for a hub's own secret.
- **Secret names are read from their own layer only.**
  `HUBZOID_HUB_SECRET_NAME` is read from `<hub>/.env`.
  `HUBZOID_RESTRICTED_SECRET_NAME` is read from `restricted/.env`.
- `DATABASE_URL`, `DATABASE_SCHEMA` and `HUBZOID_OPERATIONAL_DB` fail on a
  conflict with the deployment manifest. A hub value of a deployment-wide key,
  such as an `OAUTH_*_ENCRYPTION_KEY`, that differs from the deployment's is a
  startup warning, not a failure, because older hub `.env` files carry these
  keys.
- Open WebUI's settings (`WEBUI_*` and the others listed in
  [upgrading to 2.0](UPGRADING.md#upgrading-to-20-open-webui-removed)) are
  never inherited. Those that decide sign-in stop the start wherever they are
  set. The rest are named as warnings.

### What each process gets

- **`hubzoid run`** reads the deployment secret once at start. It loads hub
  `.env` files only to plan ports and names, and never fetches a hub or
  restricted secret. It records the deployment secret's name and region
  (never a value) in `deployment.json` as `deployment_secret`.
- **Bridges** take only these keys from the deployment secret:
  `HUBZOID_ADMIN_EMAIL`, `HUBZOID_ADMIN_PASSWORD`, `HUBZOID_SECRET_KEY`,
  `HUBZOID_WORKFLOW_USER`, the `HUBZOID_SMTP_*`, `HUBZOID_EMAIL_DELIVERY`,
  `HUBZOID_EMAIL_FROM` and `HUBZOID_SES_*` settings, `HUBZOID_ARTIFACT_LINK_DAYS`, `HUBZOID_ARTIFACT_ALLOW_ORIGINS`,
  every `OAUTH_*_ENCRYPTION_KEY`, `DATABASE_URL`, `DATABASE_SCHEMA`,
  `HUBZOID_OPERATIONAL_DB`, `HUBZOID_PUBLIC_URL`, `HUBZOID_OTEL_ENDPOINT` and
  `OTEL_*`. `hubzoid run` names the other keys at start (they stay with the
  supervisor). A bridge turns the deployment `HUBZOID_PUBLIC_URL` into its own
  `<url>/b/<hub>` address. Each bridge fetches its own hub and restricted
  secrets.
- **Hubs `hubzoid run` starts** receive the deployment values from the
  supervisor and do not fetch the deployment secret again.
- **Agent child processes.** The `claude` CLI, and the stdio MCP servers it
  starts, get these variables blanked when present:
  - the secret names: `AWS_SECRET_NAME`, `HUBZOID_HUB_SECRET_NAME`,
    `HUBZOID_RESTRICTED_SECRET_NAME`
  - AWS credential material: `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`,
    `AWS_SESSION_TOKEN`, `AWS_SECURITY_TOKEN`,
    `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI`, `AWS_CONTAINER_CREDENTIALS_FULL_URI`,
    `AWS_CONTAINER_AUTHORIZATION_TOKEN`, `AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE`,
    `AWS_WEB_IDENTITY_TOKEN_FILE`, `AWS_ROLE_ARN`, `AWS_BEARER_TOKEN_BEDROCK`.
    These are kept for a Claude call on Bedrock (`MODEL=bedrock/...`, see
    [Amazon Bedrock](bedrock.md)), because the CLI then signs in with them.
    Hubzoid sets `CLAUDE_CODE_USE_BEDROCK` for that call's child itself, so do
    not set it by hand. A hub that still sets it with `MODEL=claude-local`
    keeps working as before.
  - Hubzoid service secrets: `BRIDGE_API_KEYS`, `HUBZOID_ARTIFACT_SECRET`,
    `HUBZOID_SECRET_KEY`, `HUBZOID_ADMIN_PASSWORD`, `HUBZOID_SMTP_USERNAME`,
    `HUBZOID_SMTP_PASSWORD`, every `OAUTH_*_ENCRYPTION_KEY`, `DATABASE_URL`,
    `HUBZOID_OPERATIONAL_DB`, `HUBZOID_DBOS_DB`, and the retired Open WebUI
    credentials `WEBUI_SECRET_KEY`, `WEBUI_ADMIN_PASSWORD` and
    `HUBZOID_GATEWAY_ADMIN_PASSWORD`
  - every key set by `restricted/.env` or the restricted secret. A key the hub
    layers also set gets the hub layer's value instead of a blank.

  The CLI's own `ANTHROPIC_*` and `CLAUDE_*` keys always pass, so
  `CLAUDE_CODE_OAUTH_TOKEN` and `ANTHROPIC_API_KEY` keep working.
  `AWS_PROFILE`, `AWS_REGION` and the AWS config file paths pass, because they
  select credentials rather than hold them. Other hub `.env` keys pass
  unchanged, so a stdio MCP server that reads, for example, `SLACK_BOT_TOKEN`
  still works. An MCP server that needs a blanked value can name it in
  `.mcp.json` (`"env": {"TOKEN": "${TOOL_TOKEN}"}`), which the bridge fills in.
  Restricted tools run inside the bridge process for every runtime, so they
  still see their values. The Codex runtime starts from a short allowlist, and
  the OpenAI runtime's stdio MCP servers get the MCP SDK's minimal
  environment. Agents run as the same OS user as the bridge, so this narrows
  what children inherit. It is not a filesystem sandbox.

### Using AWS Secrets Manager

Store each secret as a flat JSON object of `NAME: value` pairs:

```json
{"HUBZOID_SECRET_KEY": "...", "HUBZOID_ADMIN_PASSWORD": "...", "GOOGLE_CLIENT_SECRET": "..."}
```

Name it in the deployment's `.env`, and in hub and restricted `.env` files:

```bash
AWS_SECRET_NAME=prod/hubzoid/deployment
AWS_REGION=ap-south-1
HUBZOID_HUB_SECRET_NAME=prod/hubzoid/sales               # in sales/.env
HUBZOID_RESTRICTED_SECRET_NAME=prod/hubzoid/sales-tools  # in sales/restricted/.env
```

- Strings are used as they are. Numbers and booleans become strings (`true`,
  `false`). `null`, nested values and binary secrets are refused.
- A secret may not set `AWS_*` keys, the three secret-name keys, or
  process-control keys (`PATH`, `LD_*`, `DYLD_*`, `PYTHONPATH`, `PYTHONHOME`,
  `PYTHONSTARTUP`, `NODE_OPTIONS`). Credentials never chain through a secret.
- Name the region with `AWS_REGION` (or `AWS_DEFAULT_REGION`). A secret ARN
  carries its own region.
- **Credentials** come only from boto3's default chain: the instance, task or
  pod role on AWS. Elsewhere use `AWS_PROFILE`, or `AWS_ACCESS_KEY_ID` and
  `AWS_SECRET_ACCESS_KEY` (plus `AWS_SESSION_TOKEN` for temporary
  credentials). Hubzoid never passes keys itself.
- **IAM.** Grant `secretsmanager:GetSecretValue` on exactly the named secret
  ARNs, plus `kms:Decrypt` when the secret uses a customer-managed KMS key.
  With one instance role, every process on the host can read every secret
  that role allows. Hubzoid scopes secrets per hub in how it loads them, not
  in IAM. Per-hub IAM isolation needs a task role per hub, or a separate OS
  user per hub.
- **Failure is fatal.** A secret that cannot be read stops the process before
  it serves, with the secret name, the layer and the AWS error class (for
  example `AccessDeniedException` or `NoCredentialsError`). Values never
  appear in messages or logs. Logs show the key count at INFO and the key
  names at DEBUG.

### Rotation

Values are read once, when a process starts. After rotating a secret,
restart:

| Secret | Restart |
|---|---|
| The deployment secret | `hubzoid run`, then every bridge |
| A hub secret | That hub's bridge, inbound and Slack processes |
| A restricted secret | That hub's bridge |

Connector tokens are encrypted, and identity assertions signed, with the
deployment key (`HUBZOID_SECRET_KEY` or the key file). Rotating or losing it
means people connect their tools again. Keep it stable.

## Check a deployment

`hubzoid doctor <hub>` checks a hub and its deployment without changing
anything: files, configuration layers and secrets, the agent build,
schedules, database schema, bridge keys, chat sign-in, the public bind, model
credentials, backup age and scheduled work. Once the model's sign-in or key is
there, it asks the model one test question (`model.answers`), so a key that is
set but refused fails. That is a real call of a few tokens, made only for the
readable report unless you ask. It exits 1 when any check fails.

```bash
hubzoid doctor ./alpha                      # readable, with the test question
hubzoid doctor ./alpha --no-model-call      # readable, no test question
hubzoid doctor ./alpha --json               # for scripts and monitoring, no test question
hubzoid doctor ./alpha --json --model-call  # with the test question
hubzoid doctor ./alpha --skip-secret-fetch  # read no secret from AWS Secrets Manager
```

Each check has a stable id, such as `auth.bridge_keys`, `db.operational`,
`backup.age` or `scheduler.health`, and a status of `ok`, `info`, `warn` or
`fail`. New checks may be added. Existing ids are never renamed.

| Check | What it reports |
|---|---|
| `config.layers` | Every key a file or secret sets, with its layer and source. Never a value. |
| `secrets.deployment`, `secrets.hub`, `secrets.restricted` | Reads each named secret once to prove it is reachable. |
| `secrets.names` | A secret name set where it is ignored. |
| `auth.google_merge` | `GOOGLE_CLIENT_ID` set without `OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true`, which Google sign-in onto an existing password account needs. |
| `db.network_fs` | Fails when a SQLite database is on a network filesystem (NFS, EFS, SMB and similar). |
| `model.answers` | The hub's model answers the test question `hubzoid run` asks as it starts. A refused key or expired login fails here in the provider's or CLI's own words. No budget hold or usage row. Skipped when `model.credentials` already fails, without a test question, with `HUBZOID_RUNNER=agentcore` (the runner checks its own sign-in) and with backup Claude sign-ins set. |

### Health checks

Both the public port (the edge) and each bridge answer these:

| Path | Use it for |
|---|---|
| `/healthz` | Liveness, for a container health check. It does not touch the database, so a database outage does not make the platform replace healthy tasks. On the edge it says the edge process answers, and asks no hub. |
| `/readyz` | Readiness, for a load balancer's target group. On a bridge it answers 503 while the database does not answer, or its schema is behind or was made incompatible by a newer Hubzoid, so traffic waits and a bad deploy can roll back. A newer schema that the newer Hubzoid says this version keeps working on is ready (`"schema": "newer"`), so an older bridge stays in rotation during a rolling upgrade. On the edge it answers for the edge itself and asks no hub: taking the front door out of rotation can't help a hub that is down or restarting. The one exception is an edge that starts beside another during a deploy ([the edge with no downtime](#deploying-the-edge-with-no-downtime)): it answers 503 `{"status": "waiting"}` until every agent has answered as itself, and from then on 200. |
| `/b/<hub>/healthz`, `/b/<hub>/readyz` | The same for one hub, through the edge. |
| `/healthz/workflows` | On the edge: 200 when every hub's workflow engine is healthy. |

## Path A: native venv on a single Linux box

This walkthrough uses Ubuntu 24.04 on AWS EC2. The same steps work on Debian
or RHEL-derived systems with their package manager, and on any cloud or
on-premises VM. Sizing rule of thumb: 2 GB RAM minimum for one agent, 4 GB
comfortable for two or three on the same box.

### 1. Server prep

```bash
sudo apt update && sudo apt install -y \
  python3.12 python3.12-venv build-essential git curl
sudo useradd -r -m -d /opt/hubzoid -s /bin/bash hubzoid
```

The reverse proxy comes in step 6.

### 2. Firewall or security group

Allow only:

- 22/tcp from your admin IP (SSH)
- 80/tcp from anywhere. Most TLS certificate issuers, including Let's
  Encrypt, use it for the HTTP-01 challenge, and the proxy usually redirects
  80 to 443.
- 443/tcp from anywhere

Block everything else inbound. Hubzoid's bridge port (8000 by default) binds
to 127.0.0.1, so it is not reachable from outside the box even if the firewall
is permissive.

### 3. Install Hubzoid and the agents repo

```bash
sudo -iu hubzoid
git clone git@github.com:your-org/your-hub-agents.git agents
cd agents
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

The agents repo follows the layout in the [main README](../README.md): one
`requirements.txt` at the top (pin a specific Hubzoid version), one folder per
hub.

### 4. Configure each hub's `.env`

```bash
cd /opt/hubzoid/agents/devops-agent     # your hub's folder
cp .env.example .env
chmod 600 .env
$EDITOR .env
```

Required for production:

- `MODEL=`: a hosted provider with an API key
  (`MODEL=anthropic/claude-haiku-4-5` with `ANTHROPIC_API_KEY`,
  `MODEL=openrouter/...` with `OPENROUTER_API_KEY`, and so on), or
  `MODEL=claude-local` to run on a Claude Pro or Max subscription with a
  long-lived token. See
  [5b](#5b-running-claude-local-in-production-subscription-no-api-key).
- `HUBZOID_AUTH=true`, with an administrator created before people arrive:
  `hubzoid admin create you@example.com <hub> --owner`. Open its one-time
  sign-in link and choose a password. See [authentication](auth.md). Sign-in
  is off by default. With it off, only a request from this machine is the
  local owner, so other people get no access.
- `HUBZOID_PUBLIC_URL=https://devops.agents.example.com`, the HTTPS address
  people open. Keep the generated deployment `secret.key` protected and backed
  up separately ([backup](BACKUP.md)).
- `PORT=3080` and `BRIDGE_PORT=8000` for a standalone hub, each unique per hub
  on the same box. In a `hubzoid.yaml` deployment, leave them out: `hubzoid
  run` assigns bridge ports.

DNS: point `devops.agents.example.com` (an A record) at the box's public IP
before starting the reverse proxy. A proxy that issues certificates itself
(Caddy, certbot with nginx) needs DNS to resolve first.

### 5. systemd unit (one unit for every hub)

`hubzoid run` supervises every hub of the deployment in its own process. A hub
that stops is started again, and one hub is restarted, stopped or reloaded
with `hubzoid restart|stop|start|reload <hub>` while the others keep
answering. So one unit runs the whole deployment. Write it from the deployment
folder (the one with `hubzoid.yaml`, or the hub folder for one hub):

```bash
cd /opt/hubzoid/agents
sudo .venv/bin/hubzoid service install --port 3080 --host 0.0.0.0 --user hubzoid --write
```

Without `--write` the command prints the unit and a hint to save it. It
writes `/etc/systemd/system/hubzoid.service`:

```ini
[Unit]
Description=Hubzoid
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/opt/hubzoid/agents
ExecStart=/opt/hubzoid/agents/.venv/bin/hubzoid run --port 3080 --host 0.0.0.0 --no-open
Restart=always
RestartSec=5
KillMode=mixed
TimeoutStopSec=180
User=hubzoid

[Install]
WantedBy=multi-user.target
```

Add what your box needs under `[Service]`, for example:

```ini
# claude-local runs the `claude` CLI. The systemd default PATH
# excludes ~/.local/bin, so name it here. Harmless for API-key hubs.
Environment=PATH=/opt/hubzoid/.local/bin:/usr/local/bin:/usr/bin:/bin
OOMPolicy=stop
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
# /opt/hubzoid (the service user's home) must be writable: hubs keep state
# under agents/, and claude-local writes session and cache files under ~/.claude.
ReadWritePaths=/opt/hubzoid
# Do NOT enable ProtectHome: hiding ~/.claude breaks MODEL=claude-local
# (the CLI cannot read its token and config). Left off on purpose.
ProtectKernelTunables=true
ProtectKernelModules=true
RestrictSUIDSGID=true
LockPersonality=true
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now hubzoid
hubzoid status              # every hub: ready, restarting, failed or stopped
hubzoid logs <hub> -f       # one hub's output (also in journalctl -u hubzoid)
```

`TimeoutStopSec=180` is more than a stop needs: stopping `hubzoid run` gives
running replies up to 15 seconds. The two-minute grace period is for
`hubzoid restart`, `reload` and `stop` of one hub.

### 5b. Running claude-local in production (subscription, no API key)

`MODEL=claude-local` runs on a Claude Pro or Max subscription instead of a
metered API key. It works without an interactive login, with a long-lived
subscription token:

1. On any machine signed in to the subscription, make a token:

   ```bash
   claude setup-token        # prints an OAuth token valid for about a year (sk-ant-oat01-...)
   ```

   This is not an API key (`sk-ant-api03-...`) and is not billed per token.
   Usage draws on the subscription's limits. Treat it as a secret. Rotate by
   running `claude setup-token` again.

2. Put it in the hub's `.env` (already `chmod 600`) next to the model:

   ```bash
   MODEL=claude-local
   CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...
   ```

   Hubzoid loads `.env` into the environment, and the `claude` CLI reads
   `CLAUDE_CODE_OAUTH_TOKEN` itself. Nothing is passed on the command line,
   and no `claude login` is needed on the box.

3. Check the two things the default hardening would otherwise break:

   - The `claude` CLI must be installed for the service user and on the
     unit's PATH (the `Environment=PATH=` line). Install it as the `hubzoid`
     user (`sudo -iu hubzoid`, then your usual Claude Code install) and
     confirm `which claude` resolves under `~/.local/bin` or `/usr/local/bin`.
   - `claude` writes session and cache files under `$HOME/.claude`, so the
     service user's home must be writable (`ReadWritePaths=/opt/hubzoid`) and
     not hidden (`ProtectHome` left unset).

Make a new token when it expires. Heavy automated use shares the
subscription's rate limits with interactive Claude Code use. If latency or
limits are a problem, `MODEL=claude-local/haiku` answers about three times
faster to the first token, or switch that hub to a metered API-key provider.

#### Claude credential failover

Available from 1.3.2. Add up to two optional backups next to the primary in
the hub's `.env` or the host's environment. In a deployment of several hubs,
use the same slots for hubs that should share these credentials. Do not put
tokens in hub knowledge, chat, source control or agent instructions.

```dotenv
CLAUDE_CODE_OAUTH_TOKEN=<primary credential>
CLAUDE_CODE_OAUTH_TOKEN_SECONDARY=<first backup>
CLAUDE_CODE_OAUTH_TOKEN_TERTIARY=<second backup>
```

This needs an explicit primary and Claude OAuth authentication only. Remove
conflicting API key, auth token or other provider settings first. Hubzoid
refuses ambiguous authentication rather than charge another account without
saying so. Blank backup slots are ignored. Identical token values are tried
once. Without backups, sign-in works as before.

- Every attempt uses the same model, hub, caller identity and tools.
- Only structured Claude usage or rate-limit failures and authentication
  failures switch credentials. Warnings that a limit is near do not. Unknown
  errors, bad inputs, refusals, tool or MCP failures, timeouts and
  provider-wide outages do not.
- If the request fails before any content or tool activity, the next
  credential is tried within the same request. After work starts, the partial
  turn ends with the existing error, and the next request can use a backup.
  Never assume an interrupted action was undone, and never repeat it
  automatically.
- Each request tries at most three distinct credentials. SDK-internal retries
  still apply, within the calling surface's deadline. Failover can add
  latency, but does not wait hours for a limit to reset.
- A limited credential stays unavailable until its reported reset, or five
  minutes when no usable reset is given. One request probes recovery while
  others keep using backups. An inconclusive probe waits another five
  minutes. A crashed probe's lease expires after five minutes. Only a
  successful final SDK result restores the earlier credential's priority.
  There is no round-robin switching.
- A rejected login stays disabled until its token is replaced. Restarting
  with the same token does not clear the failure.
- Hubs sharing the operational database share cooldowns, keyed by a token
  digest. Raw credentials are never stored in this metadata. Separate
  standalone stores cannot coordinate: use one deployment (`hubzoid.yaml`) or
  a deliberately shared operational store.
- There are no alerts or admin screens for this. Logs name the slot (0 is the
  primary, 1 and 2 the backups), the failure category and the recovery,
  without printing token values.

To replace a token, change only its slot and restart the bridges. A new token
value starts eligible. A rejected old value stays disabled if put back. The
replacement must have access to the same model. Changing credentials does not
change hub files, conversation storage, caller access or tool grants. A bad
replacement can fail authentication or share an exhausted quota, so verify
one read-only request after restarting. To turn failover off, remove both
backup variables and restart. Other runtimes are unaffected.

Backups must be authorized for the deployment. Different tokens do not give
independent quota, and failover does not help in a Claude-wide outage.
Anthropic's [Agent SDK guidance](https://code.claude.com/docs/en/agent-sdk/overview)
requires prior approval for third-party products offering claude.ai login or
rate limits. This feature is not a claim of approved shared subscription
hosting.

### 6. Reverse proxy + TLS (optional, recommended)

Recommended for any deployment people reach over the internet. Skip it if the
hub is internal only (behind a VPN, on localhost, or through an SSH tunnel).
Without TLS, chat traffic is plain text, Google sign-in refuses to redirect,
and browsers drop secure cookies.

| Proxy | Trade-off |
|---|---|
| Caddy | One package, automatic Let's Encrypt certificates and renewal, the shortest config. A good default if you have no preference. |
| nginx with certbot | More configuration, certificate renewal by certbot. Pick it if you already run nginx. |
| AWS ALB, GCP load balancer or Cloudflare Tunnel | Managed TLS, no certificate work on the box. Higher cost or an extra account. Pick it if you already use the platform. |

Whatever you pick, the proxy must:

- Pass the client's address in `X-Forwarded-For`. A proxy on the same box is
  believed, and one on a private network too while `HUBZOID_TRUSTED_PROXIES`
  is unset. Setting it lists exactly which proxies to believe. A proxy or CDN
  on public addresses (Cloudflare without a tunnel, for example) must be
  listed in `HUBZOID_TRUSTED_PROXIES`, or the sign-in limits count everyone as
  the proxy's address.
- Terminate TLS on 443 and redirect 80 to 443.
- Forward to `127.0.0.1:<PORT>` (the public port of `hubzoid run`).
- Pass Server-Sent Events through without buffering. Streamed replies rely on
  it.
- Carry WebSocket upgrades (most proxies do this by default).

Example `/etc/caddy/Caddyfile` for two standalone hubs:

```caddyfile
devops.agents.example.com {
    reverse_proxy 127.0.0.1:3080 {
        flush_interval -1
        transport http {
            read_timeout 600s
        }
    }
}

sales.agents.example.com {
    reverse_proxy 127.0.0.1:3081 {
        flush_interval -1
        transport http {
            read_timeout 600s
        }
    }
}
```

`flush_interval -1` turns off buffering for streamed replies. `read_timeout
600s` covers long replies. Install with `sudo apt install caddy`, then `sudo
systemctl reload caddy`. In nginx, use `proxy_buffering off;` and pass the
`Upgrade` header. On an ALB this is the default on HTTP/1.1 target groups.

Then open `https://devops.agents.example.com`. You should see the sign-in
screen.

### 7. Backup

Each agent takes a verified backup weekly by itself, into its
`.hubzoid/backups` (`HUBZOID_BACKUPS=weekly|daily|off`, see
[BACKUP.md](BACKUP.md#scheduled-backups)). Copy those archives off the
machine.

For your own schedule, turn that off and use cron. `hubzoid backup` saves
each agent's databases, chat data and runtime state to one verified archive
while chat keeps working. The hub's markdown (AGENTS.md, skills/, knowledge/)
is in git and is not included. Save this as `/etc/cron.daily/hubzoid-backup`
(`chmod +x`):

```bash
#!/bin/sh
set -e
date=$(date +%F)
cd /opt/hubzoid/agents
for hub in */AGENTS.md; do
  name=$(dirname "$hub")
  .venv/bin/hubzoid backup "$name" --out "/var/backups/hubzoid-${name}-${date}.tar.gz"
done
# Ship offsite, for example:
# aws s3 cp /var/backups/ s3://your-bucket/hubzoid/ --recursive --exclude '*' --include "hubzoid-*-${date}.tar.gz"
find /var/backups -name 'hubzoid-*.tar.gz' -mtime +14 -delete
```

To restore: stop the service, run `hubzoid restore <archive>`, start it. Keep
the deployment key the same across restores. See [BACKUP.md](BACKUP.md) for
what is saved, moving to a new machine and PostgreSQL.

### 8. Updating hubzoid

Database migrations do not support rolling updates across versions on this
path. Back up first, then upgrade in place:

```bash
sudo -iu hubzoid
cd /opt/hubzoid/agents
for hub in */AGENTS.md; do .venv/bin/hubzoid backup "$(dirname "$hub")" --out "/tmp/pre-upgrade-$(dirname "$hub")-$(date +%F).tar.gz"; done
# Edit requirements.txt: hubzoid==<new-version>
source .venv/bin/activate
pip install -r requirements.txt
exit
sudo systemctl restart hubzoid
```

Expect 10 to 60 seconds of downtime while the hubs start (three at a time).
After changing only one hub's files, `hubzoid reload <hub>` restarts that hub
alone. See [UPGRADING.md](UPGRADING.md) for release notes, and
[Restarts and releases](restarting.md) for every restart on one server, step
by step.

### 9. Slack, WhatsApp, Telegram and webhooks (optional)

Channels turn on by a file in the hub's `channels/` folder, never a flag, and
run with their hub (restarting the hub restarts them). The Slack assistant
app uses Socket Mode, so it needs no public URL:

```yaml
# <hub>/channels/slack-assistant.yaml
version: 1
id: slack-assistant
provider: slack_assistant    # SLACK_BOT_TOKEN and SLACK_APP_TOKEN in the hub's .env
enabled: true
```

`provider: whatsapp_inbound`, `telegram` and `webhook` turn on the inbound
server for WhatsApp (`WHATSAPP_*`), Telegram (`TELEGRAM_*`) and generic
webhooks (`WEBHOOK_INBOUND_*`). They arrive on the public port at
`/webhooks/<hub>/...`. A file whose secrets are missing stays off, and the
start and `hubzoid channels list` say which are missing. See
[channels](channels.md) and the [Slack walkthrough](slack.md).

## Several hubs on one address (`hubzoid.yaml`)

One web app, one sign-in and one Settings page across all agents. Put a
`hubzoid.yaml` in the folder that holds the hub folders:

```yaml
version: 1
public_url: https://hub.example.com
sign_in: true
owner: admin@example.com
hubs:                 # the first also answers at /
  - sales-agent
  - support-agent
  - finance-agent
brand:
  identity:
    name: Example Hubs
```

Secrets and switches for the whole deployment (`HUBZOID_SECRET_KEY`,
`DATABASE_URL`, sign-in client secrets, `ENABLE_SIGNUP`, mail) go in the
`.env` next to it, which wins over the process environment. Each hub's `.env`
holds only that hub's settings. One that sets a deployment setting
differently stops the start. Then, in that folder:

```bash
export HUBZOID_ADMIN_PASSWORD='a-strong-bootstrap-password'   # first start only
hubzoid run --host 0.0.0.0 --port 3080
```

On a fresh deployment, sign in as the configured owner. Add people and grant
**Use this agent** and restricted capabilities in Settings. Administration
alone does not grant every agent or every tool.

- Hub folder names and model ids must be unique. Collisions stop the start
  with an explanation. A hub folder can't be named `edge`, the edge's own
  name.
- Bridge ports are assigned from 8000 up, skipping ports another program
  uses. A `BRIDGE_PORT` in a hub's `.env` is still honoured. `--bridge-port`
  is for `hubzoid run` on a single hub folder only.
- Hub commands in this folder (`hubzoid audit`, `hubzoid secrets list`,
  `hubzoid channels ...`) use the deployment's `public_url`, `sign_in`,
  `owner` and `in_app_editing`. In a deployment of one hub they act on that
  hub. With several hubs, name one: `hubzoid audit sales-agent`.
- Artifact downloads route per hub: each bridge advertises
  `<public-url>/b/<hub-slug>`, so its download links come back through the
  edge to the right bridge. Leave `HUBZOID_PUBLIC_URL` unset in each hub's
  `.env`. `public_url` in `hubzoid.yaml` sets it for every hub.
- A deployment shares one sign-in by design. Separate sign-in realms per team
  need separate deployments.

### Control a running deployment

Each hub is its own process. A hub that exits is started again after 1
second, doubling to 60 seconds. After 5 failed starts in 10 minutes it is
marked failed and stays stopped until `hubzoid start <hub>`. Meanwhile its
pages and API answer 503 "This agent is restarting", and the other agents
keep answering. A broken `tools_local` file fails only its hub.

Run these from the deployment folder, or with `--data-dir`:

| Command | What it does |
|---|---|
| `hubzoid status` | Each hub's state, restarts, last exit, and whether a reload is needed |
| `hubzoid restart <hub> [<hub>...]` | Drain, then restart those hubs one after the other |
| `hubzoid reload <hub>` | Check the hub folder, then restart it. A folder with problems changes nothing. |
| `hubzoid stop <hub>`, `hubzoid start <hub>` | Stop a hub until started again, or start a stopped or failed one |
| `hubzoid logs <hub> [-f]` | That hub's output |

A restart drains first. Webhooks to that hub wait (senders retry), its 1.x
channels finish what they acknowledged, it takes no new replies, and running
replies get `--grace` seconds (default 120) before the process stops. A reply
cut off then is marked interrupted and its queue is kept. Workflow runs and
approvals waiting for a person resume after a restart on the same code. An
upgrade cancels runs started by older code, so let them finish first.

Brand, chat defaults and diagnostics limits are sections of `hubzoid.yaml`
that every agent reads again when the file changes. Agents' own files
(instructions, skills, channels, connectors, `.env`, `tools_local/`) take
effect with `hubzoid reload <hub>`. `hubzoid status` says when a hub needs
one.

SIGTERM or Ctrl-C stops every hub (running work gets up to 15 seconds), then
the edge. If `hubzoid run` itself is killed, its children notice and stop, so no
process keeps a port. systemd (`KillMode=mixed` in the unit above) or the
container platform restarts the deployment.

`hubzoid gateway <hubs>` still works for one release: it prints the
`hubzoid.yaml` that says the same and runs it. `--no-bridges` and separate
units per hub are gone. `hubzoid restart` is the per-hub restart. To move a
running gateway, see [upgrading](UPGRADING.md#one-run-mode).

### In-app editing

Changing an agent's files from the browser is Beta and off by default. That
covers proposing and approving hub changes (instructions, knowledge, skills),
the agent's `propose_hub_change` tool, and saving channels,
settings, approval rules and budgets in Settings. People still read channels,
settings and approval rules there, and the CLI and your editor work as
before. An agent's instruction files show in Settings only while it is on,
under **Configuration**, **Instructions**.

```yaml
in_app_editing: true      # in hubzoid.yaml, or HUBZOID_IN_APP_EDITING=true
```

Restart `hubzoid run` (not just one hub) after changing it.

Turn it on where the agent folders are a working copy someone looks after,
such as a laptop or a server checkout you commit from. Settings then marks
these controls Beta. Files that come from an image (`HUBZOID_DATA_DIR` set)
are never written, whatever the switch says. Change them in the repository
and deploy again.

Connectors are the exception. Organization administrators add, edit, offer
and delete them on an agent's **Connectors** tab with the switch off too.
Each one is a YAML file under `connectors/`, so on a server checkout commit
the new file (or add it in the repository) before the next pull or deploy.

### Branding

The brand is the `brand:` section of `hubzoid.yaml`, with its images under
`branding/` next to it. Settings shows it read-only. Each hub's own
`branding/` logo and name identify it in the agent picker. See
[branding](branding.md).

## Path B: Docker

Build the image from the `Dockerfile` at the repository root. It installs the
checked-out source with the reviewed dependency set in `requirements.lock`, so
the image version is the version you checked out.

```bash
git checkout v<version>          # the release you want
docker build -t hubzoid:<version> .

docker run -d --restart unless-stopped \
  --name devops-agent \
  -p 3080:3080 \
  -v "$PWD/devops-agent:/hub" \
  --env-file "$PWD/devops-agent/.env" \
  hubzoid:<version>
```

- The image runs `hubzoid run /hub`. Pass other arguments after the image
  name, for example `hubzoid:<version> run /hub --port 3080`. Channels turn
  on by files in the hub.
- The image listens on all interfaces (`HUBZOID_HOST=0.0.0.0`), so the hub's
  `.env` needs `HUBZOID_AUTH=true`, or the start stops. To try it without
  sign-in, publish the port on this machine only (`-p 127.0.0.1:3080:3080`)
  and set `HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK=true`.
- State persists in the mounted hub folder.
- Publish only port 3080. The edge there serves the chat app, artifact
  downloads, the portal and MCP. The bridge stays on 127.0.0.1 inside the
  container.
- Put a reverse proxy in front of port 3080 as in
  [step 6](#6-reverse-proxy--tls-optional-recommended).
- Inside the image, use an API key provider for `MODEL=`.
- On Linux, the container runs as an unprivileged user, so the mounted hub
  folder must be writable by it (for example `chown -R 999:999 my-hub`, or
  run with `--user "$(id -u):$(id -g)"`).

Each release is also published as a multi-architecture image
(`ghcr.io/hubzoid/hubzoid:<version>`, amd64 and arm64), built by the release
pipeline from the tagged source. Building it yourself gives the same result.

### Docker Compose: SQLite or PostgreSQL

`docker/docker-compose.yml` does the same as the `docker run` above, with
sign-in on by default.

```bash
# SQLite (default): state lives in the mounted hub folder
HUB_PATH=$PWD/my-hub docker compose -f docker/docker-compose.yml up -d

# PostgreSQL: adds a database container. Its port is not published.
HUB_PATH=$PWD/my-hub POSTGRES_PASSWORD=<letters and digits> \
  docker compose -f docker/docker-compose.yml -f docker/docker-compose.postgres.yml up -d
```

`HUBZOID_IMAGE` picks the image (default `hubzoid:local`, built from this
checkout). Operator commands run inside the container:

```bash
docker compose -f docker/docker-compose.yml exec hubzoid hubzoid doctor /hub
docker compose -f docker/docker-compose.yml exec hubzoid hubzoid backup /hub --out /hub/backup.tar.gz
```

To upgrade: back up, stop, pull or build the new image and start again. The
new version upgrades its tables at start ([UPGRADING.md](UPGRADING.md)).

## Path C: ECS, Kubernetes, other orchestrators

The image from Path B is the entry point. Use PostgreSQL (RDS or another
managed PostgreSQL). SQLite on a network filesystem is not safe. On ECS
Fargate, never put SQLite databases (`.hubzoid/*.db` and the deployment's
state folder) on EFS. `hubzoid doctor` fails such a setup.

On AWS, the 2.2.1 template (`uvx hubzoid==2.2.1 deploy init aws`) is a CloudFormation template for a
single hub on ECS with RDS and EFS, and can run its agent turns on Amazon
Bedrock AgentCore: [deploy/aws.md](deploy/aws.md).

Choose one of two shapes:

| Shape | How | Trade-off |
|---|---|---|
| One service | `hubzoid run` with the deployment file, as in Path A. The web app and every hub in one task. | Simple. Every hub restarts with the task. |
| One service per hub | An edge service, plus one service per hub with `--behind` | Each hub has its own task size, image, secrets, restarts and deploys. |

Set these on hosted services:

```bash
HUBZOID_REQUIRE_SECRET_KEY=true     # every service must share HUBZOID_SECRET_KEY
HUBZOID_LOG_FORMAT=json
HUBZOID_AUDIT=log                   # optional, see AUDIT.md
HUBZOID_DB_POOL_RECYCLE=300         # below your database's or proxy's idle timeout
```

Size `HUBZOID_DB_POOL_SIZE` and `HUBZOID_DB_MAX_OVERFLOW` so all services
together stay under the database's connection limit
([settings](#settings-reference)). If you put RDS Proxy in front of the
database, check first how it treats session advisory locks: the workflow
owner and migrations hold one on a direct connection.

Point the container health check at `/healthz` and the load balancer's target
group at `/readyz` ([health checks](#health-checks)). ECS replaces a task that
fails its target group's health checks, not only its container health check.

### Run an agent as its own service

The edge service is the only public door. It runs `hubzoid run` with the
deployment file behind the load balancer. For each hub that runs as its own
service, that hub's `.env` names where it runs:

```bash
HUBZOID_BRIDGE_UPSTREAM=http://support.hubzoid.local:8000
HUBZOID_INBOUND_UPSTREAM=http://support.hubzoid.local:8100   # only with WhatsApp, Telegram or webhooks
```

Both take `http(s)://host[:port]` with no path, query or credentials. The
edge starts no process for that hub. It routes the hub's paths there and
checks its `/healthz` every 5 seconds. After two missed checks people see
"This agent is restarting" and the other hubs keep working. `hubzoid restart
<hub>` says to restart it in its own service.

The edge forwards `/webhooks/<hub>/...` to `HUBZOID_INBOUND_UPSTREAM` whenever
that line is set. The channel keys themselves (`WHATSAPP_*`, `TELEGRAM_*`,
`WEBHOOK_INBOUND_*`, `SLACK_*`) can stay in the hub's secret: the hub service
reads them, and the edge never reads a hub's secret. For the same reason the
edge sends the "workflows stopped" and "workflows are back" alerts from its
own settings: put `HUBZOID_ALERT_URL` (and `HUBZOID_ALERT_SECRET`) in the
edge's environment, the deployment secret or the hub's `.env`.

A hub service has no Git checkout, so what the hub changes about itself
(approved learnings, approved hub changes, the files a scheduled task commits)
is written to its repository by Hubzoid. Set `HUBZOID_LEARNINGS_REPO`,
`HUBZOID_LEARNINGS_SUBDIR` and `HUBZOID_LEARNINGS_TOKEN` for each hub service:
see [learnings.md](learnings.md#publishing). Deploy after a publish merges, so
the image has the files the hub is already using.

Each hub service runs:

```bash
hubzoid run /hubs/support --behind https://hub.example.com
```

with these in its environment:

| Setting | Why |
|---|---|
| `HUBZOID_BRIDGE_HOST=0.0.0.0` | Listen on the task's network address, not only on loopback. The inbound server, when the hub has one, listens on the same address. |
| `HUBZOID_TRUSTED_PROXIES=10.0.0.0/16` | The edge's network. The hub believes the client address the edge forwards from there only, so sign-in limits and audit records see each person's address. Required when the bridge listens on the network. |
| `HUBZOID_AUTH=true` | A hub on the network refuses to start with sign-in off, unless `HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK=true`. |
| `DATABASE_URL` (or `HUBZOID_OPERATIONAL_DB`) | The same database as the edge. Accounts, sessions and conversations are shared. |
| `HUBZOID_SECRET_KEY` | The same deployment key as the edge, so the hub can check who is asking and read stored secrets. |
| `HUBZOID_DEPLOYMENT` | The edge's `deployment.json` on the shared volume, so the hub knows the deployment (its slug, the other agents, sign-in). |
| `BRIDGE_API_KEYS` (in the hub's `.env`) | A random key, not the public `dev`, because the bridge listens on the network. The edge reads the same one. |
| `BRIDGE_PORT`, `HUBZOID_INBOUND_PORT` | Optional. Default the first free port from 8000, and 8100. Match the upstream addresses. |

`--behind` tells the hub what the edge tells a hub it starts: its public
address (`<public URL>/b/<hub>`), its MCP address, the web app mode and
sign-in. Missing settings stop the start with a message that names them. The
service ends when any of its processes ends, so the platform restarts it.

Share two things between the edge and every hub service, at the same paths in
each: the hub folders, and the edge's data folder (`--data-dir`, which holds
`deployment.json`). EFS works for both, with the databases in PostgreSQL. The
edge writes `deployment.json` and a pointer in each hub's `.hubzoid/` folder
at start, so it needs write access. An edge that starts beside another one
leaves them as they are. The edge reads each hub's `AGENTS.md`,
`.env` flags, branding and webhook routes.

### Restarts and releases

The steps for each setup, and what people see during each, are on their own
page: [Restarts and releases](restarting.md). In short:

- Restart only what changed. A change to one agent needs no edge restart, and
  a change to the edge's own settings needs no agent restart.
- For a new Hubzoid version, deploy the agents first, one service at a time,
  each checked at its own `/readyz` before the next. Deploy the edge last.
  Agents first is the safe order for a release: they run chat, workflows and
  the database upgrade.
- A change to what the edge routes (an agent's address, its model label, its
  webhook or MCP lines, adding or removing an agent) needs the edge restarted
  too, stop-first.

The next two sections are the detail behind those steps: what happens while
[two copies of one agent](#deploying-an-agent) run, and while
[two edges](#deploying-the-edge-with-no-downtime) run.

### Deploying an agent

Hubzoid runs one copy of each hub. A deploy replaces it in one of two ways:

| | Stop first | Overlap |
|---|---|---|
| What happens | The old task stops before the new one starts. | The new copy starts while the old one still runs. |
| ECS settings for the hub's service | `minimumHealthyPercent` 0, `maximumPercent` 100 | `minimumHealthyPercent` 100, `maximumPercent` 200 |
| What people see | "This agent is restarting" until the new copy is up. | Chat keeps working. Workflows and scheduled jobs pause for about 15 seconds. |

Stop first is the simple deploy. An overlap needs the hub to run as its own
service, and it is for a deploy only. Two copies are not a way to run a hub,
and an overlap is not zero downtime.

#### Steps for an overlap

1. Start the new copy. It upgrades the database if the release needs it.
2. Wait until its `/readyz` answers 200. Ask the new copy at its own
   address: through the edge, `/b/<hub>/readyz` can reach the old copy.
3. Stop the old copy with the orchestrator's normal stop (SIGTERM), not a
   kill. It gives up the workflow engine and closes its databases. What has
   not ended after 8 seconds is killed.
4. The new copy takes over workflows and scheduled jobs on its next try:
   within about 15 seconds of a clean stop. If the old copy was killed on
   PostgreSQL, its lease must run out first, so allow 2 minutes.

#### What an overlap guarantees

Guaranteed: a workflow or scheduled job never runs in both copies, a channel
reply and a learning publish are not done twice, and Dreaming runs once.

Not guaranteed:

- Workflows and scheduled jobs pause between step 3 and step 4.
- Work the old copy had not finished when it stopped is handled as after a
  crash:
  - A workflow continues from its last saved step under the new copy when
    the code is the same.
  - A deploy that changes Hubzoid's version, or the workflow's own files,
    cancels the runs the old code had not finished. They are never replayed
    on different code, and a workflow webhook event is marked failed for
    review instead. Let important runs and approvals finish before such a
    deploy.
  - A chat reply still being written is marked interrupted and is not run
    again.
  - A WhatsApp or Telegram message still being processed is lost.
  - MCP sessions are opened again.

#### What each part does with two copies

| Part | With two copies of one hub |
|---|---|
| Workflows and scheduled jobs | Safe. One copy owns the hub's workflow engine, through a database lock and a 90 second lease. The other copy runs no workflow and fires no scheduled job. It asks again every 15 seconds, and chat on it works meanwhile. |
| Chat | Safe. A reply is written by the copy that started it, under a lease in the database. The other copy leaves it alone. A person whose browser reaches the other copy sees that reply when it ends, not while it is written. |
| Slack (Socket Mode) | Slack gives each event to one of the open connections, so each copy receives some of them. Each event is stored once and routed by one copy. Slack promises no order across connections. The older Slack app (1.x) remembers a thread's files in each process, so the other copy fetches them again. |
| WhatsApp, Telegram and webhooks | Each message is taken once, through a marker file in the hub's data folder, which both copies must share. Two messages from one chat can reach different copies. These do not wait for each other, so the second may not see the first in its history. A WhatsApp or Telegram message is acknowledged before it is processed, so a copy killed in between loses it. A generic webhook event is acknowledged only after it is stored. |
| Sending a reply to a channel | Safe. Each part of a reply is one recorded write. When both copies reach the same reply, one sends it. The other sends nothing and reads the result on a later pass. If the sending copy dies during the call, the reply is looked for at the provider or marked uncertain about 2 minutes later. It is not sent again unless a person asks for that. |
| Publishing learnings | Safe. Both copies may try a publish. One does it and the other finds nothing to do. A publish cut off by a stop is taken up again only once it is abandoned. |
| Dreaming | Safe. One copy starts the run and the other is told Dreaming is busy, so the model is paid for once. |
| MCP sessions | A session lives in the copy that opened it. When the old copy stops, the assistant opens a new one. With `MCP_STATELESS=true` there is no session to lose, and no question through MCP. |
| The edge | A separate question: see [the edge with no downtime](#deploying-the-edge-with-no-downtime). A hub started with `--behind` is outside the edge's supervisor: the edge routes to it and checks its health, but your orchestrator starts, stops and restarts it. |
| Database upgrades | One copy upgrades at a time. The other waits for it. For two versions on one database, see [below](#two-versions-on-one-database). |

#### When not to overlap

Stop the old copy first for:

- The edge, except as described in
  [the edge with no downtime](#deploying-the-edge-with-no-downtime).
- A release that removes or renames a table or column the old version still
  uses: an upgrade that skips a release, or one from before 2.0.9.
- A release whose upgrade notes say older versions stop working on its
  database. Stop every copy on the older version first, the edge and any
  AgentCore runtime included: such a copy refuses to start again, but one
  that is already running keeps running until it is stopped.

#### Two versions on one database

A new version upgrades the database when it starts, while the old version may
still run. From 2.0.9, a release only adds tables and columns, and removes
one a release after the code stopped using it, so the old version keeps
working during the deploy. Read [UPGRADING.md](UPGRADING.md) for releases
before that.

An old copy that restarts during the deploy, or an old edge that the platform
replaces, finds a database the new version has already upgraded. What it does
then depends on its version:

| The old copy is on | On a database a newer version upgraded |
|---|---|
| 2.2.8 or later | Each upgrade records which older versions keep working on it. An old copy that is listed starts and reports ready (a bridge's own `/readyz` says `"schema": "newer"`). One that is not listed refuses to start, as when a release removes something the old version uses. |
| 2.2.7 or older | It refuses to start, because it does not read that record. Finish the deploy on every service, edge included, before anything on the old version restarts. |

See
[Rolling upgrades and older servers](UPGRADING.md#rolling-upgrades-and-older-servers).

### Deploying the edge with no downtime

The edge is the only public door, so stopping it before its replacement
starts is an outage of a few minutes. A new edge can instead start beside the
old one, take requests once it has checked every agent, and the old one then
stops.

#### When it works

All of these must hold:

- every agent runs as its own service (`HUBZOID_BRIDGE_UPSTREAM`), so the edge
  runs no agent itself;
- the database is PostgreSQL;
- `HUBZOID_SECRET_KEY` is set;
- the deploy leaves the deployment as it is: the same agents (folder, slug,
  model label and workflow database), the same database, sign-in, public
  address and deployment secret.

Anything else starts as before: the second edge refuses to start, so stop the
old one first. That includes the first deploy of a release with this feature
(the running edge is older and holds the deployment alone), and a deploy that
adds or removes an agent. The refusal comes before the new edge changes
anything: it has not upgraded the database or rewritten `deployment.json`, so
the old edge carries on. It names what the deploy changes ("agents removed:
sales").

The two edges must see the state folder through a file system that supports
`flock` between machines. EFS does. If yours does not, each edge believes it
is alone: keep stopping the old edge first.

#### Settings for the edge's service

On ECS:

| Setting | Value |
|---|---|
| Edge service `minimumHealthyPercent` / `maximumPercent` | 100 / 200 |
| Deployment circuit breaker | On, with rollback |
| Target group health check | `/readyz` |
| Target group deregistration delay | 60 seconds |
| Task `stopTimeout` | 30 seconds |
| Health check grace period | Long enough for the image to start |
| A deploy that changes the agents | Stop the old edge first (`minimumHealthyPercent` 0, `maximumPercent` 100), as before |

On Kubernetes the same holds: a rolling update with `maxUnavailable: 0`, a
readiness probe on `/readyz`, and a `terminationGracePeriodSeconds` of 30.

#### How the new edge takes over

1. **It decides how to start.** `hubzoid run` decides first, under
   `publish.lock` in the state folder. Start-ups wait for each other, up to
   2 minutes. Alone, it holds the deployment as before, then lets the next
   deploy's edge start beside it. Beside another edge, it changes nothing
   shared.
2. **It waits for every agent.** Its `/readyz` answers 503 until it has read
   its routing table and every agent has answered its health check as itself
   (its name and model). The old edge serves everyone meanwhile.
   - An agent that is down or still starting keeps it at 503: see
     [One agent down](#one-agent-down-during-an-edge-deploy).
   - An agent that answers as another, from a wrong configuration, keeps it
     at 503 too, so the load balancer never sends it anyone and the deploy
     rolls back.
   - It answers every other request 503 with `Retry-After`, except its own
     checks and `/b/<agent>/healthz` and `/readyz` (which ask that agent). So
     a request that reaches it anyway (a load balancer failing open, a
     direct call) is never served by a deployment nobody has checked.
3. **It takes requests.** `/readyz` answers 200, and it records where it
   listens (`listener.json`, for the links the CLI prints). From then on
   `/readyz` never looks at the agents again.
4. **The old edge stops.** See
   [When the old edge stops](#when-the-old-edge-stops).

If the old edge stops while the new one still waits, the new one takes
requests at once. An agent that is down then answers "restarting", as with
one edge. So stopping the old edge is also how to get a new edge in while an
agent is down.

`hubzoid upgrade` waits for every edge, and for one that is starting.

#### What two edges share

| Part | With two edges |
|---|---|
| Webhooks | Not doubled. The load balancer gives each request to one edge, which forwards it once, and the agent stores each delivery once by its id. A request cut off on the old edge is answered 503, and the sender sends it again. |
| Workflows, schedules and replies | They run in the agents, not the edges, so an edge switch neither moves nor repeats them. |
| An agent that answers as another | No request is sent to it, on any edge: people see "This agent is not available right now." `hubzoid status` shows it as `mismatch`. |
| Routing table, control socket, unit logs | Each edge keeps its own, in its own temporary folder. `hubzoid status` inside a task reaches that task's edge, from the deployment folder too when the state is kept elsewhere with `--data-dir`. |
| Workflow alerts | Every edge checks each agent's workflow engine, for its `/healthz/workflows`. One edge records and sends an agent's "workflows stopped" and "workflows are back" alerts: the one holding that agent's lock in the database. It gives the lock up when it stops, and the other edge takes over within about 15 seconds; if it was killed, when the database notices its connection is gone (about a minute). One alert is recorded per outage and destination. A webhook may be sent twice, with the same `Idempotency-Key`, if an edge stopped in the middle of sending it. |
| Chat | Safe. A reply runs in the agent, not the edge, and is stored as it goes. When the old edge stops, a browser's live connection to it closes and reconnects to the new edge, which shows the reply so far and continues it. A message sent at that moment is sent again with the same key, so it is posted once; so is the first message of a new conversation, with the conversation it creates. |
| Database upgrades | The new edge upgrades the database while the old one serves. Releases from 2.0.9 only add, so the old edge keeps working. A release whose upgrade notes say older versions stop working needs the old edge stopped first. |

#### When the old edge stops

A stopping edge lets requests in flight finish for up to 10 seconds, then
closes the live connections that remain.

- A request still waiting for its agent then is answered 503, which the web
  app sends again to the other edge.
- Anything longer than the load balancer's drain plus those 10 seconds is
  cut: a large upload or download, a streamed `/v1/chat/completions` answer,
  a long MCP call.
- A request cut this way may already have done its work in the agent, so its
  caller can't tell whether it did. Only chat messages, sent with a key, are
  safe to send again. Other callers should treat such a request as unknown,
  not failed.

Two log lines are expected:

- The stopping edge's log says
  `Cancel N running task(s), timeout graceful shutdown exceeded` once. N is
  mostly open conversations, which the browsers reopen on the new edge.
- When an agent restarts, the edge logs one warning,
  `edge: an agent closed a response before its end`, for each response that
  agent was sending at the time.

#### One agent down during an edge deploy

The new edge waits for every agent, so an agent that is down holds it at 503
while the old edge keeps serving everyone. On ECS the deploy then rolls back.
There are two ways on:

- Bring the agent back. The waiting edge then takes requests. If the deploy
  has already rolled back, deploy the edge again.
- To get the new edge in anyway (an urgent fix), stop the old edge. The new
  one takes requests at once, and the agent that is down answers "restarting"
  until it is back. The deploy then has the short outage of a stop-first
  deploy.

Waiting for every agent is deliberate for now: the new edge can't tell an
agent that is down everywhere from one it can't reach through its own
mistaken settings, and taking over in that case would cut people off who are
working today.

### What each process keeps in memory

Some settings are cached for a short time in each process, so a change made
in one service reaches the others within this time:

| What | For up to |
|---|---|
| Access decisions | Not cached: a grant or removal applies on the next check everywhere |
| Sign-in settings | 5 s |
| Embedded apps | 3 s |
| Group membership from `access.py` | 60 s |
| A person's connections | 60 s |
| Single sign-on provider metadata | 1 h |
| Secrets from AWS Secrets Manager | Until the service restarts |

The Claude runtime resumes a chat from the session files of the task that
answered before. A new task starts the conversation again from its stored
history. The answer is the same, but that one turn costs more.

For multi-hub setup, account ownership, migration preview, cutover and
rollback, see [Administration](ADMINISTRATION.md).

## Path D: a hosting provider

`hubzoid deploy init railway|maritime` writes a provider's deployment files,
and `hubzoid deploy verify <public URL>` checks the result.
[deploy/](deploy/README.md) has each provider's steps. Neither path is yet
verified on the provider's live service.

## Local Codex runtime

`MODEL=codex-local` works with Codex CLI 0.147.0 or newer. Hubzoid checks a
version it hasn't used before, once, against a stand-in model, and refuses one
that offers the model tools of its own (see
[providers](providers.md#local-codex)). Set `HUBZOID_CODEX_BIN` to use a Codex
binary that is not first on `PATH`.

- Follow the [provider setup](providers.md#local-codex) for file-backed login
  as the service account, model pinning and isolation details.
- The standard Docker image does not include Codex. Use a custom image with
  a pinned CLI and persistent private credential storage for the service
  account. Do not mount an operator's entire home.
- Hubzoid uses temporary per-request configuration and saves refreshed login
  tokens back to the configured credential store. It must be writable by the
  service account and kept out of hub data, backups shared with users, and
  source control.
- A new Codex version is checked when it is first used. The service account
  needs a writable home to remember the pass (`~/.hubzoid/codex-checks/`);
  without one, each process checks again.

## Troubleshooting

Run `hubzoid doctor <hub>` first.

| Symptom | Check |
|---|---|
| Scheduled tasks never run, and the log says the workflow engine did not start | `hubzoid doctor` `deps.sqlite`: on Python 3.12 the engine needs SQLite 3.42 or later. Use a Python build with a newer SQLite (python.org, uv, Homebrew, Debian 13, Ubuntu 24.04) or PostgreSQL. |
| `systemctl start` succeeds but the web app is not reachable | `hubzoid status`, then `hubzoid logs <hub>` (or `journalctl -u hubzoid -f`) for the ready line and startup errors. |
| The start stops: sign-in is off and the host is not loopback | Set `HUBZOID_AUTH=true` and create an administrator, or keep `--host 127.0.0.1`. |
| Other people get no access while sign-in is off | Expected: only a request from this machine is the local owner. Turn sign-in on. |
| One agent answers "This agent is restarting" | `hubzoid status`: it is restarting with backoff, or failed (with the reason). Fix it, then `hubzoid start <hub>`. The other agents keep running. For a hub in its own service, check that service and its `/healthz`. |
| `hubzoid run <hub> --behind` stops with a list of problems | Each line names the missing setting. See [Run an agent as its own service](#run-an-agent-as-its-own-service). |
| Everyone is locked out of sign-in together | The proxy's address is counted for everyone. List it in `HUBZOID_TRUSTED_PROXIES`. |
| The start stops: `HUBZOID_REQUIRE_SECRET_KEY is on` | Set `HUBZOID_SECRET_KEY` to the deployment's key ([secrets](secrets.md#the-deployment-key)). |
| A bridge's `/readyz` answers 503 | The database does not answer, a schema is behind, or a newer Hubzoid upgraded it in a way this version can't use (`"schema": "incompatible"`): finish the upgrade. Ask the bridge at its own address: its body says which (`"schema": "unknown"` when the hub's own database can't be read). Through the edge, `/b/<hub>/readyz` only says `unavailable`. |
| `db.network_fs` fails | A SQLite file is on NFS or EFS. Move it to local disk or use PostgreSQL. |
| The start stops naming an Open WebUI setting (`WEBUI_AUTH`, `WEBUI_URL`, `HUBZOID_UI=openwebui` and similar) | Rename or remove it as the message says. See [upgrading to 2.0](UPGRADING.md#upgrading-to-20-open-webui-removed). |
| TLS certificate never issues | DNS for the hostname has not propagated, or the box cannot reach the certificate issuer. Check the proxy's logs (`journalctl -u caddy`, `/var/log/nginx/error.log`). |
| Several agents conflict at start | Two hubs pin the same `BRIDGE_PORT` in their `.env`. Remove the line and let `hubzoid run` assign ports. |
| Chats are missing after an upgrade | Check the deployment database. Chats from a 1.x Open WebUI deployment need `hubzoid migrate openwebui`. Keep the pre-upgrade backup. |
| The Slack app loops on restart | `hubzoid logs <hub>`. Usually a missing token, or a stale bot token after reinstalling the app. See [Slack](slack.md). |
