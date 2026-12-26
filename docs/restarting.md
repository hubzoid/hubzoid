# Restarts and releases

Restart only what changed. This page has the steps for the two common setups
and says what people see during each one. The reasons behind the steps are in
[Deploying Hubzoid](DEPLOYING.md).

The **edge** is the public door: it serves the web app and passes each request
to the right agent. An **agent** is one hub folder, with its own process.

| Your setup | What runs | Steps |
|---|---|---|
| One server | One `hubzoid run` starts the edge and every agent: under systemd, in one container, or as one ECS task. | [One server](#one-server) |
| One edge and separate agents | The edge is one service. Each agent is its own service, started with `hubzoid run <agent> --behind <public URL>`, for example on ECS or Kubernetes. | [One edge and separate agents](#one-edge-and-separate-agents) |

## Short answers

| Question | Answer |
|---|---|
| What restarts first? | For a new Hubzoid version, the agents, then the edge. For any other change, only the part that changed. |
| With one edge and five agents, do all five restart before the edge? | Only for a new Hubzoid version, and then one at a time, checking each. A change to one agent restarts that agent alone, and the edge stays up. |
| Does a new edge wait for every agent? | Yes, when it starts beside the old edge. The old edge serves everyone meanwhile, so nobody notices the wait. For an agent that is down, see [If an agent is down](#if-an-agent-is-down). |
| Can one server restart with no downtime (blue-green)? | No. One `hubzoid run` has one edge and one copy of each agent, so a restart stops the old process, then starts the new one. Each agent still restarts on its own while the others keep working. |
| Do two edges double webhooks, workflows or schedules? | No. See [Two edges at once](#two-edges-at-once). |
| Is the first deploy of 2.2.8 different? | With separate agents, yes. Stop the 2.2.7 edge before the 2.2.8 edge starts. From 2.2.8 on, that edge can restart with no downtime. |

## One server

The edge and every agent are processes of one `hubzoid run`. There is no
second copy of either, so each restart stops the old process, then starts the
new one.

Run these commands from the deployment folder, or with `--data-dir`.
`hubzoid status` shows every agent's state before and after.

### Change one agent

For a change to the agent's files (instructions, skills, channels, connectors,
`tools_local/`) or its `.env`.

1. Put the change in the agent's folder: edit the files, or `git pull`.
2. Run `hubzoid reload <agent>`. It checks the folder first. A folder with
   problems is reported, and nothing restarts.
3. Run `hubzoid status`. The agent is `ready`.

**What people see.** That agent says "This agent is restarting" while it
starts, for seconds to a minute. The other agents keep working. Replies it was
writing get up to 120 seconds to finish first, and one cut off after that is
marked interrupted.

Workflow runs and approvals waiting for a person carry on afterwards. The
exception is a change to the workflow's own files: runs the old code left
unfinished are cancelled, so let important ones finish first.

To restart an agent whose files did not change, use `hubzoid restart <agent>`.

### Restart only the edge

This restarts the edge's process and leaves the agents running.

1. Run `hubzoid restart edge`.
2. Run `hubzoid status`.

**What people see.** The whole site is unreachable for a few seconds. The
agents keep running, and open chats reconnect.

The edge starts again with the agents it had. Adding, removing or renaming an
agent needs all of `hubzoid run` restarted, as in the next section without the
install.

### Install a new Hubzoid version

1. Read the release's section in [Upgrading](UPGRADING.md).
2. Back up each agent and check the backup ([Backup](BACKUP.md)):

   ```bash
   hubzoid backup <agent> --out pre-upgrade-<agent>.tar.gz
   hubzoid backup verify pre-upgrade-<agent>.tar.gz
   ```

3. Let important workflow runs and approvals finish. A new version cancels the
   runs older code left unfinished. `hubzoid schedule status <agent>` should
   show no run `PENDING` or `ENQUEUED`.
4. Install the new version and restart `hubzoid run`:
   - systemd: [Updating hubzoid](DEPLOYING.md#8-updating-hubzoid)
     (`pip install`, then `sudo systemctl restart hubzoid`).
   - Docker: stop, pull or build the new image, and start again
     ([Path B](DEPLOYING.md#path-b-docker)).
5. Run `hubzoid status`. Every agent is `ready`. Send each one a test message.

**What people see.** A short outage for everyone: 10 to 60 seconds while the
agents start, three at a time. The agents start first, then the edge, without
any step from you. Replies being written when `hubzoid run` stops get up to
15 seconds to finish.

To go back, see [Rolling back](rollback.md).

## One edge and separate agents

Each agent is its own service, and the edge only routes to them. Your platform
(ECS, Kubernetes) starts and stops each service: `hubzoid restart <agent>` on
the edge says to restart the agent in its own service.

### Deploy one agent

For a change to the agent's files, its settings or its image.

1. Deploy only that agent's service.
2. Check the new copy at its own address: its `/readyz` answers 200. Through
   the edge, `/b/<agent>/readyz` can still reach the old copy during an
   overlap.
3. Leave the edge alone. It checks every agent every 5 seconds and routes to
   the agent again as soon as it answers.

The service can replace its task in two ways:

| | Stop first | Overlap |
|---|---|---|
| What happens | The old copy stops, then the new one starts. | The new copy starts while the old one still runs, then the old one stops. |
| ECS settings for the agent's service | `minimumHealthyPercent` 0, `maximumPercent` 100 | `minimumHealthyPercent` 100, `maximumPercent` 200 |
| What people see | "This agent is restarting" until the new copy is up. | Chat keeps working. |
| Workflows and scheduled jobs | Stop with the old copy and start with the new one. | Pause for about 15 seconds after the old copy stops. |

Either way, the other agents are not touched. A reply the old copy was still
writing when it stops is marked interrupted and is not run again. With an
overlap, stop the old copy with the platform's normal stop, not a kill.
[Deploying an agent](DEPLOYING.md#deploying-an-agent) has the overlap steps
and what each part does while two copies run.

The edge needs a restart too only when the change is to what it routes: the
agent's address, its model label, or its webhook or MCP lines. Deploy the edge
[stop-first](#when-to-stop-the-old-one-first) then.

### Deploy only the edge

For a change to the edge's own settings. The agents are left alone.

1. Set the edge's service to start the new task before it stops the old one:
   [the settings for ECS and Kubernetes](DEPLOYING.md#settings-for-the-edges-service).
   This is done once.
2. Deploy the edge's service.
3. The new edge starts beside the old one and checks every agent. Its
   `/readyz` answers 503 until each agent has answered as itself, then 200.
4. The load balancer sends requests to the new edge. The old one finishes its
   requests and stops.

**What people see.** Nothing. Open chats reconnect on their own. Only a
request that is still running after the load balancer's drain plus 10 seconds
is cut: a large upload or download, a streamed `/v1/chat/completions` answer,
or a long MCP call.

This needs both edges on 2.2.8 or later, every agent as its own service,
PostgreSQL, `HUBZOID_SECRET_KEY` set, and a deploy that keeps the same agents,
database, sign-in, public address and deployment secret. Otherwise the new
edge refuses to start, before it changes anything, and says why. The old edge
carries on. Then deploy the edge
[stop-first](#when-to-stop-the-old-one-first).

### Release a new Hubzoid version

1. Read the release's section in [Upgrading](UPGRADING.md), and take a backup
   ([Backup](BACKUP.md)).
2. Let important workflow runs and approvals finish. A new version cancels the
   runs older code left unfinished.
3. Deploy the agents, one service at a time. After each, check that agent at
   its own `/readyz` before you start the next.
4. Deploy the edge last, as in [Deploy only the edge](#deploy-only-the-edge).
5. Check the public address: `/readyz`, each `/b/<agent>/readyz` and
   `/healthz/workflows` answer 200.

**What people see.** Each agent as in [Deploy one agent](#deploy-one-agent).
Nothing for the edge.

Agents go first because they run chat, workflows and the database upgrade.
Finish every service, the edge included: a copy still on 2.2.7 or older
refuses to start again once a newer release has upgraded the database.

**The first deploy of 2.2.8** is the exception in step 4. Stop the 2.2.7 edge,
then start the 2.2.8 edge: an outage of a few minutes. A 2.2.8 edge started
beside a 2.2.7 one refuses to start, before it changes anything.

To go back, see [Rolling back](rollback.md). From 2.2.8 to 2.2.7, stop every
2.2.8 edge before a 2.2.7 edge starts.

### If an agent is down

**At any other time.** After two missed checks, people see "This agent is
restarting" for that agent, and the other agents keep working. The edge routes
to it again as soon as it answers. The edge needs no restart.

**During an edge deploy.** The new edge waits for every agent, so it stays at
503 and the old edge keeps serving everyone. On ECS the deploy then rolls
back. Choose one:

1. Bring the agent back. The waiting edge then takes requests. If the deploy
   has already rolled back, deploy the edge again.
2. For an urgent fix, stop the old edge. The new one takes requests at once,
   and the agent that is down says "restarting" until it is back. This has the
   outage of a stop-first deploy.

The wait is deliberate for now. A new edge can't tell an agent that is down
everywhere from one it can't reach through its own mistaken settings, and
taking over in that case would cut off people who are working today.

## Two edges at once

During an edge deploy two edges run for a moment. Nothing is done twice:

| Part | With two edges |
|---|---|
| Webhooks | Not doubled. The load balancer gives each request to one edge, which forwards it once, and the agent stores each delivery once by its id. A request cut off on the old edge is answered 503, and the sender sends it again. |
| Workflows, schedules and replies | They run in the agents, not the edges, so an edge switch neither moves nor repeats them. |
| Workflow alerts | Alerts about an agent's workflows come from one edge at a time. |
| Chat | A browser's live connection moves to the new edge and shows the reply so far. A message sent at that moment is sent again with the same key, so it is posted once. |

[Deploying the edge with no downtime](DEPLOYING.md#deploying-the-edge-with-no-downtime)
has the full list.

## When to stop the old one first

Stop-first means the old copy stops before the new one starts (ECS:
`minimumHealthyPercent` 0, `maximumPercent` 100). For the edge it is an outage
of a few minutes. Use it for:

| Deploy | Stop first |
|---|---|
| The first deploy of 2.2.8 | The edge |
| A deploy that adds or removes an agent, or changes an agent's address, model label, or webhook or MCP lines | The edge |
| A deploy that changes the database, sign-in, public address or deployment secret | The edge |
| An edge that runs some agents itself, a database that is not PostgreSQL, or no `HUBZOID_SECRET_KEY` | The edge, every time |
| A state folder on a file system without `flock` between machines (EFS has it) | The edge, every time |
| Going back from 2.2.8 to 2.2.7 | The edge |
| An upgrade that skips a release, or starts from before 2.0.9 | Each service: its old copy stops before the new one starts |
| A release whose upgrade notes say older versions stop working on its database | Everything on the older version, the edge included |

A new edge started beside the old one refuses to start, before it changes
anything, when the old edge is on 2.2.7, when the setup does not allow two
edges, or when the agents, database, sign-in, public address or deployment
secret changed. A mistake there is safe. It does not compare an agent's
address or its webhook and MCP lines, so set stop-first yourself for those.
