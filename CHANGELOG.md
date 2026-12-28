# Changelog

All notable changes to Hubzoid. Versions follow the package version in
`pyproject.toml`; each release tag `vX.Y.Z` must have a section here.

## [Unreleased]

A newer Codex or Claude Code just works. Hubzoid accepts any Codex CLI from
0.147.0 on once its own check of that version passes, instead of two fixed
versions, so a signed-in Codex is no longer reported as missing. A failed
Claude call says what the CLI said ("Invalid API key"), `hubzoid init` asks
again after it was stopped at the key question, and `hubzoid doctor` asks the
model a test question, so a key that is set but refused fails there. No
database change.

### Changed

- **Codex: any version from 0.147.0 on, checked before first use.** Before it
  uses a Codex version for the first time, Hubzoid runs one turn of it against
  a stand-in model on the machine (no account, no usage): the model must be
  offered only Hubzoid's tool, and in code mode the sandbox must reach nothing
  else (no `process`, `require`, `fetch`, module imports or other tools). A
  pass is kept in `~/.hubzoid/codex-checks/` until Codex or Hubzoid changes,
  and takes a few seconds the first time. A version that offers the model
  tools of its own, such as web search, is refused with the tools it offered
  and a tested version to install; a check that can't run is tried again a few
  minutes later. Every real turn is watched too: a Codex that runs a tool of
  its own has that turn stopped and the version refused, in every Hubzoid
  process on the machine; something Hubzoid doesn't know yet stops the turn
  only. Every request also
  turns off the features 0.180.0 added that reach outside the hub. Tested with 0.147.0, 0.163.0 and 0.180.0; CI runs the
  oldest and the newest, and a nightly run checks the latest release.
- **`hubzoid doctor` asks the model one test question** (`model.answers`) once
  its sign-in or key is there: a key that is set but refused, or an expired
  login, fails with the provider's own words and the fix. It is a real call of
  a few tokens, with no budget hold and no usage row, so doctor still doesn't
  open the hub's database. `--no-model-call` skips it, and `--json` (scripts,
  monitors) asks it only with `--model-call`.
- **`hubzoid run` stops when the hub's Codex can't be used** (not installed,
  signed out, too old or refused), with the reason and the fix, as it does for
  a missing Claude Code. Usage data counts it as `codex_not_ready`.

### Fixed

- **A failed Claude call says why.** `check-model`, `init`, doctor and
  stations showed "claude run ended with success" for a refused key, and on
  Python 3.12 two tracebacks after it. They now show the CLI's words, such as
  "Invalid API key · Fix external API key", and close Claude Code before the
  loop ends.
- **`hubzoid init` asks again after Ctrl-C.** Stopping at the API key question
  left a hub with no `.env`, and running the same command again saved
  `MODEL=claude-local` without asking. The model is now chosen before anything
  is written, so a stopped init leaves nothing behind ("Nothing was saved"),
  and a hub folder an earlier init left without a `.env` is asked again.
- **`hubzoid init` keeps keys out of git.** In a cloned hub whose
  `.gitignore` doesn't list `.env`, init adds it before writing `.env`, and
  says so. Where git tracks `.env`, doesn't answer, or can't be made to leave
  it out, neither a pasted key nor the random `/v1` API key is written, and
  init says why. It no longer writes through a link (`.env`, or a starter
  file even with `--force`), or over a `.env` created while it was asking,
  and `--force` replaces `.env` with a private file.

## [2.2.8]

The edge can be restarted with no downtime, keeps working with many chats
open, and stays in the load balancer while agents restart. A new edge starts
beside the running one during a deploy and takes over once every agent answers
as itself ([#258](https://github.com/hubzoid/hubzoid/pull/258)). The edge
keeps up to 1,000 connections to its agents instead of 100, and says busy
instead of waiting ([#256](https://github.com/hubzoid/hubzoid/pull/256)). Its
`/readyz` is its own, and an older server can restart on a database a newer
one upgraded, for upgrades from this release on
([#254](https://github.com/hubzoid/hubzoid/pull/254)). Settings › MCP servers
shows each agent's MCP address and how to connect Claude Code, Codex and
Claude ([#257](https://github.com/hubzoid/hubzoid/pull/257)). Reasoning effort
gains `xhigh` and `max`, passed to Claude as its own effort
([#253](https://github.com/hubzoid/hubzoid/pull/253)). The dashboard takes its
colours from the Hubzoid app theme
([#251](https://github.com/hubzoid/hubzoid/pull/251)). pypdf is 7.4.2, and
`hubzoid upgrade` uses the hub's own settings
([#252](https://github.com/hubzoid/hubzoid/pull/252)). No database change:
the schema stays at `op_0102`, as in 2.2.7. See
[Upgrading to 2.2.8](docs/UPGRADING.md#upgrading-to-228) for the deploy order.

### Added

- **Settings › MCP servers: connect an agent over MCP.** Everyone who may use
  an agent over MCP finds, under Settings › Personal › MCP servers, the agent's
  real MCP address with a Copy button, and steps for Claude Code
  (`claude mcp add`, then `claude mcp login`), Codex (`codex mcp add --url`)
  and Claude (custom connector; shown only for a public HTTPS address), plus
  what any other assistant needs. **Connected assistants › Manage** opens the
  page that lists and revokes connections. When MCP is off, people who use the
  agent are told an administrator can turn it on, and people who manage it see
  the `.env` lines. `GET /api/hubs/<key>/mcp` answers only people OAuth
  consent would let in (404 otherwise), and is left out of the published
  OpenAPI contract. `hubzoid run` prints the same server name the page shows.

- **The edge restarts with no downtime.** A new edge can start beside the
  running one during a deploy, take requests once every agent has answered as
  itself, and the old one then stops. It works when every agent runs as its
  own service, on PostgreSQL, with `HUBZOID_SECRET_KEY` set, and the deploy
  leaves the agents and settings as they are; otherwise the new edge refuses
  to start, before it upgrades the database or rewrites `deployment.json`.
  Each edge keeps its routing table, control socket and logs to itself, and
  one edge at a time records and sends an agent's workflow engine alerts, so
  an outage is reported once. A stopping edge lets requests in flight finish
  for up to 10 seconds. The first deploy of this release still stops the old
  edge first. See "Deploying the edge with no downtime" in `DEPLOYING.md`.
- **Restarts and releases, step by step.** A new page,
  [docs/restarting.md](docs/restarting.md), has numbered steps for one server
  and for one edge with separate agents: changing one agent, restarting the
  edge, installing a new version, what people see during each, and what to do
  when an agent is down.

### Changed

- **The dashboard takes its colours from the Hubzoid app theme.** The
  built-in palette is now Hubzoid Studio's exported app theme
  (`hubzoid/chat/hubzoid-theme.json`) instead of colours written out in
  `theme.py`: in light, a lighter muted grey (#6B6B70), warmer hover rows,
  12 px cards and information in the accent colour; dark and black barely
  move. The portal, first paint (now including black), built-in cards, the
  connect pages and the offline page read the same palette. **A deployment
  whose `branding/theme.json` overrides colours keeps its look:** each mode it
  overrides is still filled from the palette its colours were checked
  against. Cached card hashes change once.
- **The edge's `/healthz` is the edge's own.** It answers while the edge
  process runs, and asks no agent, as its `/readyz` already does. Ask
  `/b/<agent>/healthz` for one agent.
- **A message that got no answer is sent again with the same key.** When the
  connection breaks (also after the answer began), or the front door has no
  agent to hand it to, the web app tries again up to three times in about 10
  seconds, with the same `Idempotency-Key`, so the message is posted once. The
  first message of a new conversation is covered too: the conversation is
  created with the same id each try. Stop pressed meanwhile ends the tries, and
  a run the message still started is stopped.
- **A hub folder can't be named `edge`.** It is the edge's own name: the start
  stops and says so.

- **Two more reasoning levels, and Claude takes the level as its own effort.**
  `REASONING_EFFORT` and `hub.call_llm(..., effort=)` accept `xhigh` and `max`
  as well as `low`, `medium` and `high`. On Claude the level is now passed as
  Claude's effort setting, on claude-local and Bedrock. Before, it was only a
  thinking budget, which Claude Code reads as plain "thinking on" on newer
  models, so `low`, `medium` and `high` all ran at Claude Code's own default
  effort there. Claude Code moves a level a model doesn't offer to the nearest
  one below it (`xhigh` to `high` before Opus 4.7), and a hub's level now wins
  over a `CLAUDE_CODE_EFFORT_LEVEL` the server inherits. Older models that
  think only with a budget keep the same budgets, and use high's for `xhigh`
  and `max`. Codex, OpenAI/Azure and other LiteLLM models get the level as
  before, and refuse one the model lacks: `xhigh` on
  `anthropic/claude-sonnet-4-6` through LiteLLM, `max` on some OpenAI models.
  **Upgrading:** on Claude 4.6 models and later (Opus and Sonnet) through
  Claude Code, a hub with `REASONING_EFFORT` set now runs at that level instead
  of Claude Code's default, so cost and depth can change: `low` and `medium`
  usually spend less, and `high` can spend more or less depending on the
  model's default.
- **A level hubzoid doesn't know is no longer ignored quietly.** The server
  logs it as an error, `hubzoid doctor` fails on it with the levels to use,
  and `hub.call_llm` raises a `ValueError` that lists them.

### Security

- **pypdf 7.4.2.** 7.1.1 could use a lot of memory on a crafted PDF while
  loading its character maps (CVE-2026-150312, GHSA-vxwm-8m4v-3m2w, fixed in
  7.2.0). Hubzoid reads uploaded PDFs with it. 7.3.1 to 7.4.2 add more limits
  for crafted PDFs (character maps, named destinations, outlines, articles and
  the ASCII85 filter). Hubzoid only reads page text, which hasn't changed.

### Fixed

- **An agent that answers as another gets no requests.** The edge used to keep
  sending its requests while the health check said they would reach the wrong
  agent. It now answers "This agent is not available right now", and
  `hubzoid status` shows the agent as `mismatch`, until it answers as itself
  (a check it misses meanwhile doesn't make it reachable again).
- **Files on a shared volume are written under names of their own.** Two
  containers with the same process id could write the same temporary file for
  `deployment.json`, the routing table, `listener.json` or a branding image.
  `bridge.key` is made only when the edge starts agents itself, and never
  overwrites one another start made, including when an older start left it
  empty. A branding image's type is written whole too: one left empty was
  served with no type.
- **Workflow alerts are recovered and sent by whoever owns them.** An edge
  resets only its own agents' interrupted engine alerts, and an agent only its
  own other alerts; the edge used to reset every agent's in the database.
- **The edge's stop keeps to its time limit,** also when the workflow alert
  monitor is slow to give its database locks back.
- **An older server can restart during a rolling upgrade.** Each database
  upgrade records the oldest release that keeps working on it. An older server
  on such a release starts on the upgraded database and its `/readyz` answers
  200 (`"schema": "newer"`) instead of 503, so it stays in rotation. A release
  that removes something older code uses excludes it, and a database that is
  behind is still not ready. This protects upgrades from this release on:
  servers on 2.2.7 or older still refuse to start on a database a later release
  has upgraded.
- **The edge's `/readyz` answers for the edge.** It used to repeat the first
  agent's answer, so one agent that was not ready took the only edge out of the
  load balancer, and the platform replaced it. `hubzoid run` now waits for it
  when it starts the edge, so an edge whose agents all run elsewhere starts
  while they are down.
- **`/b/<agent>/readyz` and `/b/<agent>/healthz` ask that agent.** They asked
  the first agent instead. An agent the deployment doesn't serve answers 404,
  and a stopped one 503.
- **A bridge's `/readyz` checks the hub's own database too,** not only the
  shared one.
- **More than 100 open conversations no longer stall the edge.** Each open
  conversation keeps a connection from the edge to its agent for its live
  replies, and the edge allowed only 100, so the 101st held every later page,
  sign-in and message until one closed, with no limit on the wait. The edge
  now keeps up to 1,000, and a request that still finds none free within 3
  seconds is answered 503 with `Retry-After` instead of waiting. A health
  check through the edge says `busy` the same way, at once, instead of
  waiting for each agent in turn.
- **`hubzoid upgrade` sees a running hub whose data folder is set only in its
  `.env`.** With a `hubzoid.yaml` in the hub's own folder, it checked the lock
  in the hub folder while the hub ran from `HUBZOID_DATA_DIR`. It now checks
  where the hub runs, the hubs of a deployment that run on their own, and the
  gateway a hub is registered in (its lock is beside the gateway's manifest,
  not in the hub's folder).
- **No false "workflows stopped" alert during an agent's deploy overlap.** The
  new copy, waiting for the old one to hand over the workflow engine, wrote
  "waiting" into the agent's shared workflow health, so the edge saw a working
  engine as stopped and sent a stopped alert, then a recovered one. The
  waiting copy now leaves that record to the owner.
- **The edge raises its open-file limit at start.** Each chat through the edge
  holds two sockets, so with Linux's usual limit of 1,024 open files the edge
  dropped visitors and failed `/healthz` at about 500 chats. `hubzoid run` and
  the edge now raise the soft limit to the hard limit (up to 65,536), which
  agents started from `hubzoid run` inherit, and log a warning when it stays
  below 4,096.
- **`hubzoid upgrade` reads stored secrets with the hub's own deployment key.**
  Connector secrets and typed keys were decrypted with this shell's settings,
  so a `HUBZOID_SECRET_KEY` or `HUBZOID_DATA_DIR` set only in `.env` could
  leave values out while the export was still marked done. The hub's `.env`
  (and the deployment's) now decides the key, no new key file is made, and a
  value the key can't read stops the upgrade before anything is written. The
  message names it, never its value.

## [2.2.7]

A Learnings page you can read at a glance, and sign-in that is easier to run.
Each learning is one row with its status, Edit and Stop using, and Dreaming
says what each run read, found and did
([#223](https://github.com/hubzoid/hubzoid/pull/223)). Adding someone who
already has an account gives them the access, an invitation that ran out can be
made again, and an organization can have everyone sign in with Google
([#225](https://github.com/hubzoid/hubzoid/pull/225)). Dreaming weighs how
strong the evidence is instead of counting corrections
([#232](https://github.com/hubzoid/hubzoid/pull/232)), and agent managers keep
their own people's names and phone numbers up to date. The database changes only
add columns (`op_0101` and `op_0102`), so a 2.2.6 server that is
running keeps working while others upgrade. It can't start again on the upgraded
database.

### Changed

- **The Learnings page reads like the Agents list** (HUB-216). A find box,
  filter tabs with counts (In use is the default), and one row per learning
  with its note, who suggested it and a coloured status: Waiting for review,
  In use, Stopped or Rejected. An edit or a stop is no longer a second
  "Retire:" or "Edit:" learning. To review, Dreaming and History are tabs.
- **Everything to review is in To review**, and only there. Each item is
  marked New learning, Edit or Stop using in its own colour, and says in one
  line what it changes ("Changes line 12 in returns.md") and why. View details
  opens the full change, with Try it, Reject and Approve always in reach.
- **A change reads like a Git change**, on its page and in chat: the file's
  path, the lines around it with their numbers, a red minus for what goes and a
  green plus for what comes, and New note or Note removed when that happens. It
  is worked out from the text the agent reads now, so an edit is compared with
  the text in use, and a stop shows only what it takes out or brings back
  (it used to say "Adds 1 line"). Try it, Reject and Approve sit in one bar.
  `GET /api/learnings/{id}` and the inbox carry it as `changes`.
- **Suggested by stands out and opens.** Learnings, To review and History
  name the person, with their initials, or Dreaming, with its own mark. A
  person links to them in People, or to what they suggested; Dreaming links to
  the run.
- **People's full names.** Learnings, Dreaming, Conversations, Memory and Team
  schedules name a person as People does ("Ana Smith", not "ana"), through
  `GET /api/learnings/people`.
- **History is a table by day**: who, what happened, the learning, what that
  step changed in one line, and View. Download CSV shows only for managers. A
  setting says what was turned on or off. `GET /api/learnings/history` carries
  `title`, `path`, `change` and `lines`.
- **Conversations** lists chats, and who read them, the same way.
- **Administrators' chat reads stay in the owner's log.** A read of someone's
  chats by an organization administrator is still logged, and marked admin in
  Who read what and its CSV, but no longer listed in that person's Who opened
  your chats, which now says so. A reader who is an administrator is told this
  on the Conversations page. Reads logged before this release are listed as
  they were. `GET /api/review/log` rows carry `admin`, and
  `GET /api/review/notice` carries `admin` for the caller.
- **Titles are short and plain.** A learning saved from a chat or an offer
  takes the first heading or line of its text as its title, not its first
  300 characters, with no Markdown marks and nothing cut mid-word. Code, file
  patterns and formulas keep every character. Older titles are cleaned when
  shown, so nothing is migrated.
- **Stop using and Edit** on a learning's page. Stop using (no longer
  "Retire") asks first and, for a reviewer, applies at once, but only to the
  version on screen (`revision` and `digest` are required with `"now": true`;
  an older one is refused with 409). Stopping an instruction or skill this way
  reloads the agent like any approval. Edit sends the new text for review
  while the current text stays in use. A learning's page lists what became of
  earlier edits and stops (approved, rejected, withdrawn).
- **Dreaming judges evidence instead of counting it.** It reads whole chats,
  notices trouble people said, showed or didn't mention, groups the same
  problem however it was worded, and suggests a learning when the strength of
  the evidence reaches 70 of 100 (new setting `min_score`, 0.70). Five people
  with one problem, two people correcting the same fact, or a reviewer once is
  enough. Only a team member's own words supply a fact; otherwise it asks a
  reviewer, at most 5 new questions a run. `min_incidents` and `min_people`
  now default to 1; a hub that sets them keeps them as extra floors. Findings
  from earlier versions still count, as signs and never as facts.
- **A topic Dreaming got approved is done.** It leaves the topics being
  watched, its run says Suggestion approved, and Dreaming only looks at the
  topic again after a new correction. The rule for a suggestion is a hover on
  Close to a suggestion.
- **Dreaming says what it did.** The status card holds the weekly switch and
  says in one sentence whether weekly runs are on and whether a run is going;
  Run now gives way to Stop while one is. Each run says what it read, what
  it found and whether anything was suggested or changed, and opens to its
  topics with their strength against the bar and the reasons, with
  Suggest on each, and its own notes under Details (why a ready topic got no
  suggestion). A run that stopped part way never claims nothing was
  suggested. "Open the chat" goes through Review conversations, so a
  teammate's chat is read in the logged view, and only people who may read
  other people's chats get the link. Runs carry their kind (preview, manual,
  weekly) and each topic's numbers (`summary.topics`); the sentences in
  `summary.progress` stay for the CLI.
- **A link to a learning or a chat names its agent**, so it opens there also
  with several agents. An edit or a stop says how the
  learning it changes stands now (`target_status`), and someone who sees only
  learnings in use no longer gets an old edit of a stopped one.
- **Clearer lines in chat**: "Correction sent to reviewers. They use it to
  improve <agent>." with Undo, and "Learning suggested: <title> · Waiting for
  review", "Learning added: <title> · In use". A stop or an edit asked in
  chat says so ("Stop using suggested", "Learning stopped"), and Open goes to
  the learning on the same agent.
- **Adding someone who already has an account gives them the access.** Add user
  used to stop at "already has an account". It now gives the access you
  reviewed and leaves the account, and how they sign in, as they are. The API
  is unchanged: `POST /portal/api/accounts` still answers 409 `account_exists`.
- **People who manage an agent have People in Settings**, and can open the
  profile of anyone who holds access to their agents, with how that person
  signs in now, or that they haven't used their sign-in link yet.
- **Manage access is now called Agent manager.** It runs an agent's settings,
  people, runs and schedules. The `manage_access` id and everyone's access are
  unchanged.
- **Add user and Edit access show the same list** of what someone can do: the
  same groups, order, help and labels, and what isn't set up in the agent is
  folded away. Each row's help is a button, not a hover. A choice that is no
  longer allowed is marked in place and holds back Review. Boxes you can tick
  are easy to see in dark, and a locked one says who can change it
  ([#246](https://github.com/hubzoid/hubzoid/pull/246)).
- **One back arrow.** A learning, a Dreaming run, a chat you read and a shared
  change have the same arrow button beside the title, which says where it goes,
  and Learnings keeps its tabs while one is open: pressing the open tab goes
  back to its list ([#244](https://github.com/hubzoid/hubzoid/pull/244)).
- **Buttons look like buttons.** Quiet buttons get a soft fill, and Download
  the export is a button. Account, Profile shows Sign out near the top, the
  password fields only after Change password, and your phone number, read-only.
- **Schedules fit the page.** The last result starts with its state (Updated,
  Failed) and the rest wraps under it, so nothing is cut off at the right.
- Sign-in messages say what to do next: a wrong password also points to the
  other sign-in buttons when there are any, and an expired link says to ask the
  person who sent it.

### Added

- **Agent managers change the name and phone of their own people**
  ([#234](https://github.com/hubzoid/hubzoid/pull/234)). Someone whose access is
  all in agents the manager manages, and within what the manager could give, can
  have their name and WhatsApp and Telegram number changed by that manager, on
  People or when they're added. For anyone who also uses other agents, the
  details stay with organization administrators, who can now change anyone's
  name too. A number a manager records works at once, in every agent the person
  uses, with no approval step
  ([#245](https://github.com/hubzoid/hubzoid/pull/245)).
- **How people sign in**, one setting for the organization (Settings,
  Organization, Sign-in). Off by default. On, everyone who would use a password
  signs in with Google: no password form, links or sign-up. Existing people
  move over at their next sign-in with their own Google and keep their
  account, chats and access. A Google account linked earlier under another
  email never ends the account's password. An
  administrator must be signed in with Google to turn it on, and `hubzoid admin
  sign-in-method any` turns it off from the server. Turning it off in Settings
  asks first too, and says how many people have no password and keep signing in
  with Google ([#243](https://github.com/hubzoid/hubzoid/pull/243)). Nobody joins by signing
  in with any provider, and people who already use Microsoft or single sign-on
  keep doing so.
- **Make a new sign-in link** for someone who was invited and never signed in,
  from Add user or `POST /portal/api/accounts/{email}/invitation`. The earlier
  link stops working. Organization administrators can use it, and so can the
  manager who invited them.
- **Unlink a sign-in** under Account, Security
  ([#228](https://github.com/hubzoid/hubzoid/pull/228)), such as a Google
  account linked by mistake. It asks for a recent sign-in, ends the sessions
  that used it (and, for one linked under another email, every API key and
  assistant connection, since whoever owned it may have made them), and never
  takes away the last way into an account that still works (a password while
  password sign-in is off, or a provider no longer set up, doesn't count). Linking now
  needs the provider's verified copy of your own email (for Microsoft, the
  `xms_edov` claim); a link made earlier with another email shows a warning.
  Administrators see each person's linked sign-ins in People, flagged when the
  email isn't theirs, and can unlink them. Organization, Sign-in lists such
  links before everyone moves to Google
  ([#231](https://github.com/hubzoid/hubzoid/pull/231)).

### Fixed

- A Dreaming run on Claude could stop with `error_max_turns` when the model
  wrote something before its structured result, or had to correct it.
- Try it on a stop answers without the learning, as an approval would.
- What people save or forget in their own memory is no longer in a learning
  reviewer's History or its CSV.
- A spending limit reads in plain words in Try it and Dreaming, and a call it
  refused isn't counted as a model call.
- An answer to a Dreaming question always becomes a learning to review. If
  the learning can't be made (the file is locked, say), the question and what
  you typed stay, to change and send again.
- Connecting an outside account comes back to Settings, Connected accounts.
  `/account/connections` opens it too.
- An edited learning no longer keeps a title that says what the edit took out
  ("Quotes are valid for 30 days" over a text that says 45).
- The password fields on the set-password page have a visible border.
- **A deleted person's phone number is free again.** Deleting someone kept
  their number on the record Hubzoid keeps for history, so giving it to anyone
  else, such as the same person's other account, said "This number already
  belongs to someone else." Deleting now clears the number, and a number still
  held by someone whose account is gone (deleted earlier, removed from the
  account directory, or an older record with no email) goes to whoever an
  administrator gives it to. A blocked person, a sign-up awaiting approval, or
  someone given access by email who has no account yet keeps theirs. When the
  number really is someone else's, the message says whose, so an administrator
  can remove it there.
- After deleting someone in People, the next person opened no longer shows the
  delete box with the previous email still typed in.
- The docs say who gives Suggest learnings and Review learnings: an
  organization administrator, or a manager of the agent who was given that
  permission too. Managing an agent alone lets someone suggest and review, but
  not give these to others.
- **`hubzoid backup` finds a PostgreSQL database named in the hub's `.env`.**
  It used to read only the shell's environment, so on a hub whose
  `DATABASE_URL` was set in its `.env` it saved the files, left out the
  database and still said the archive was verified. It now reads the hub's
  `.env` and secrets as the hub does when it runs, in scheduled backups and
  for every hub of a gateway too. When it still finds no operational
  database, it stops and says so instead of writing an archive without
  accounts or chats (`--without-database` saves the rest anyway).
  `hubzoid upgrade` reads them the same way, and no longer makes an empty
  SQLite file, even with `--dry-run`, when it can't find the database.
- Once Dreaming's learning on a topic is approved, only people who correct
  it afterwards count toward the topic again. A new correction on an answer
  that was also corrected before the approval used to bring the earlier
  people and their notes back with it.

## [2.2.6]

Email without a stored password, a shorter setup path, and an easier way to
contribute. Workflow, list and alert email can go out through Amazon SES with
the server's AWS role, or from a Gmail or Microsoft 365 mailbox connected with
OAuth, so no IAM user key or SMTP password is needed. Thanks to Thangaraj for
the proposal ([#218](https://github.com/hubzoid/hubzoid/pull/218)). The
builder skill now shows a first answer in the web app before asking anything,
and a contribution is sent as code, with a short proposal on top only for a
bigger change. No database change.

### Added

- **Email without a stored password**
  ([#217](https://github.com/hubzoid/hubzoid/pull/217)). `HUBZOID_EMAIL_DELIVERY=ses` sends
  workflow, list and alert email through the Amazon SES v2 API with the
  server's AWS role (ECS task role, EC2 instance role, EKS pod identity), so no
  IAM user or SMTP password is needed. `HUBZOID_EMAIL_DELIVERY=mailbox` sends
  from a Gmail or Microsoft 365 mailbox connected with OAuth, reusing the email
  channel's consent; an email channel can be outbound only (`enabled: false`,
  no `workflow`). `HUBZOID_EMAIL_FROM` names the sender for `smtp` and `ses`
  (`HUBZOID_SMTP_FROM` still works); a mailbox always sends as itself.
  `hubzoid doctor` reports email delivery, the kind of AWS credential found,
  the SES account's sending and sandbox status, the mailbox consent, and
  Bedrock agents that share the role. See
  [docs/reports-and-email.md](docs/reports-and-email.md#sending-without-a-stored-password).

### Fixed

- Two workers running the same email step can no longer both send it: each
  attempt is claimed in the delivery record first, and a worker whose claim
  was taken over stops before handing the message over. A replay waits for a
  worker that is still sending and reports its outcome.
- A recipient must be one plain address for every transport (an address list
  such as `a@x.org, b@company.com` passed the company-domain check before).
- An alert email that may already have gone, or was refused, is no longer
  retried. After a restart, an interrupted one is not sent again if it had
  been handed to the mail service, and is retried if it had not.
- A list email whose sends all had an unknown outcome reports `ambiguous`, and
  one whose sends were all refused reports `failed`, not `refused`; list results count accepted, previewed, unknown and failed
  sends separately.
- A replayed email step returns its recorded outcome even after the email
  settings changed.

### Changed

- **One setup path, first answer before any question**
  ([#219](https://github.com/hubzoid/hubzoid/pull/219)). The copy prompt in
  the README, the website and the Quickstart is one sentence that points at
  the builder skill. The skill installs Hubzoid, checks the model, builds the
  first agent from what it already knows about the person's work, and opens
  the web app with a question already typed. It doesn't scan home or
  Downloads folders, skips secrets, and never overwrites a hub. `hubzoid
  doctor` runs only when a step fails. See [Quickstart](docs/quickstart.md).
- **Contributing: send code as code**
  ([#220](https://github.com/hubzoid/hubzoid/pull/220)). A small fix or a clear
  feature is a PR with the code. A bigger change is one draft PR with a short
  proposal at the top. A `proposals/` file alone is only for an idea to agree
  on before writing code. See [CONTRIBUTING.md](CONTRIBUTING.md).

## [2.2.5]

Getting-started and sign-in fixes since 2.2.4. A file sent in Slack or another
channel reaches the agent again, instead of the message never being answered.
Commands run on a folder that
isn't a hub say so with the fix, the builder skill and the website's setup
prompt get one answer before asking about the person's own agent, an
administrator can switch an existing account to Google sign-in only, hosted
MCP tools carry read-only and destructive hints with every argument
described, and usage telemetry follows a new install from start to first
message. An AI agent or a script with an API key can check, reload, read the
log of and evaluate a hub, and the routes behind Settings are in the API
reference. No database change.

### Added

- **Switch an existing account to Google sign-in only** ([#213](https://github.com/hubzoid/hubzoid/issues/213)).
  In Settings > People, `hubzoid admin set-sign-in <email> --google-only`, or
  `POST /portal/api/accounts/{email}/sign-in`. The password is cleared and the
  person is signed out everywhere. An account that has been used and has no
  Google identity linked can't sign in with Google: **Switch back to password**
  (`--password`) gives a one-time link. Recorded as `account_sign_in_changed`.
  Refused for an account that also signs in with Microsoft or another single
  sign-on, and switching back is refused while password sign-in is off. Once
  set, another provider can't sign the account in or be linked to it. The
  setting belongs to the account id, not the email, is saved before the
  account is created or switched, and a sign-in that can't read it is refused.
  One change to an account's sign-in runs at a time; another sent meanwhile
  answers `409 sign_in_change_running`.
  `hubzoid admin create --google-only` records it too. An account made Google
  only before 2.2.5 is restricted once it is switched again.
- **Run a hub over the API.** Four routes for a program or an AI agent with no
  shell on the server, for the hub's administrators:
  `GET /api/hubs/{hub_id}/status` (state, pid, restarts, files that need a
  reload), `POST .../reload` (checks the folder first, answers `422
  hub_has_problems` with the problems, otherwise `202` and a drained restart),
  `GET .../logs?lines=` (organization administrators only, redacted) and
  `POST .../evals/runs` with `GET .../evals/runs/{run_id}` (one run at a time,
  recorded with the new eval trigger `api`; a stop or reload waits for a
  running one, and none starts while the hub is stopping). Reloads, log reads and eval runs
  are recorded in the access audit as `hub_reload`, `hub_logs_read` and
  `eval_run`. Writes need an API key with `manage`.
- **The routes behind Settings are in the API reference**, as beta: hub
  status, settings, secrets, doctor and Get started, evals, connectors,
  approval policy, workflow access, people and access, budgets, schedules,
  usage, audit, knowledge collections and the administration config. The
  reference now lists 224 operations. Key creation, two-step sign-in,
  diagnostics, domains and confirming access change requests stay out.
- **`hubzoid api list [AREA]` and `hubzoid api METHOD PATH --schema`** list
  the published routes as JSON, with stability and the key operations that
  may call them, and print one route's shapes, both from the deployment's own
  reference.
- **The API for AI agents** (docs/api-for-agents.md): set up a key, find the
  routes, the shared conventions, recipes for checking, reloading, changing
  and evaluating a hub, and what stays with a person. Linked from `llms.txt`
  and the builder skill.

### Fixed

- **A file sent in Slack or another channel reaches the agent again**
  ([#216](https://github.com/hubzoid/hubzoid/pull/216)). A channel message
  with a file attached was never answered: storing the file failed on every
  try, so the delivery was routed again and the file downloaded again without
  end. The file is now attached to the message the agent reads. If a file
  can't be stored, or the chat refuses it for good (a storage allowance, too
  many files), the agent gets the message with a note that the file wasn't
  added, instead of the message waiting forever.
- **`hubzoid test`, `eval run` and `schedule run` on a folder that isn't a hub**
  say so with doctor's fix (`hubzoid init my-hub`), instead of a traceback or
  "no eval cases". `hubzoid test` on a Claude Code hub with no Claude Code stops
  with the install and `claude auth login` steps, as `init` and `run` do.
- **The builder skill gets one answer before asking anything**: install on Mac,
  Linux or Windows, Claude Code's install step when `claude` is missing, the
  starter's first answer with `hubzoid test`, then the web app in the browser.
- **`hubzoid run` shows the start-up check's own line** (`… answered a test
  question`), not a warning or a log-mode usage event the check wrote to stderr.
- **`hub_stopped` is sent when a web app tab is open.** It is queued as soon as
  the hub is asked to stop, instead of after open connections close.
- **`hubzoid run` stops in seconds with a web app tab open.** On Ctrl+C or
  SIGTERM, running work (chat and API answers, and now hosted MCP tool calls,
  which a drain didn't wait for) gets up to 15 seconds, as `hubzoid stop`
  drains it, then what is still open (a tab's stream) is closed after 5 seconds,
  instead of the hub waiting until it is killed. A deployment's hubs stop the
  same way.
- **Prices in answers no longer show as math.** A single `$` is text, so
  "$500 … $650" isn't drawn as an italic formula with its spaces dropped. A
  formula goes between `$$` and `$$`.

### Changed

- **Usage telemetry counts `hubzoid run`'s start-up model check**, with
  `error_type` `claude_code_missing` or `model_no_answer` when the hub's model
  could not answer.
- **Usage telemetry has no blind spot between a start and an answer**
  (docs/telemetry.md). `hub_started` says whether the hub's model has its
  sign-in or key (`model_ready`). Two new events: `page_opened` (the kind of
  web app page a browser loaded, never its address) and `message_sent` (a chat
  message reached the hub, before any answer, never the message), with the
  milestones `first_page_opened` and `first_message_sent`. Repeats fold as the
  other events do. `daily_summary` is documented as one row per hub.
- **Hosted MCP tools are easier for an assistant to use.** Every tool now
  carries MCP hints: a read (`hubzoid/tool_classes.py`) is
  `readOnlyHint: true`, and a built-in tool that only adds a suggestion or
  proposal for review is `destructiveHint: false` (memory tools, which can
  replace an entry, keep the default). A hub's
  own tool gets only the class it declares, even when it has a built-in
  tool's name. Hints grant nothing;
  access is still checked on every call. Every built-in tool's arguments are
  described, and the shortest descriptions (`write_artifact`, `read_file`,
  `grep_data`, `web_search`, `list_knowledge`, `load_skill`, `eval_status` and
  others) now say when to use them. A hub's own tool can declare itself
  read-only with `declare(tool, "read")`. See docs/mcp-server.md, which now
  lists every tool.
- **`note_correction` and `offer_to_keep` are no longer offered over MCP.**
  They need the chat's last message and its one-tap cards, so over MCP one
  always refused and the other made an offer nobody saw. Assistants use
  `save_memory` and `save_learning` when the person asks.

## [2.2.4]

Bug and first-run fixes since 2.2.3. The eval judge works on Claude, the
Workflow permissions page and every other page load quickly on a large hub,
the Runs page loads on Postgres before anything has run, a sign-up awaiting
approval is named as one, Windows consoles no longer crash on ✓ and ✗, `init` and `run`
stop with the fix when Claude Code is missing, and chat requests and uploads
have size caps and storage allowances. Learning limits can be set per hub in a
multi-hub deployment, a cut-off Dreaming run no longer shows "Running"
forever, and usage telemetry says why commands and evals failed. No database
change.
**Upgrading:** an API client that reads a full storage allowance as 429, or a
pending sign-up as 409 `account_exists`, should read 403 `quota_exceeded` and
409 `pending` (see docs/UPGRADING.md).

### Added
- **Storage allowances for uploads** (hubzoid#6): a new
  `files.limits.quota_bytes_per_conversation` beside the existing
  `files.limits.quota_bytes_per_person`, both now documented in the `chat:`
  settings. Unset or `0` is off. Going over one answers 403 `quota_exceeded` with
  `remaining_bytes`, and nothing is stored. The check and the write hold a
  lock per person or conversation (a Postgres advisory lock across processes).
  See docs/chat-config.md.
- **The prompt-injection and moderation pre-check can run on Jev**
  (`guardrails.model: jev`, or `jev/<model>`): one `noul` question per check,
  on `JEV_OPENROUTER_API_KEY` only. A hub without that key does not start, and
  `hubzoid doctor` fails its `guardrails.model` row. A retried check logs the
  HTTP status only, never the provider's error text. See docs/guardrails.md,
  which also shows a Gemini checker on a Claude hub.
- **`hubzoid run` asks the hub's model one test question as it starts** and
  prints the reply, while the bridge starts. The question is one real model
  call, so a hub on an API key pays for a few tokens each start. `--no-check`
  skips it.

### Changed
- **A personal storage allowance that is full now answers 403
  `quota_exceeded`**, not 429. The upload screen reads every 413 as "file too
  large".
- **Invite-only access.** With self sign-up off (`ENABLE_SIGNUP` and
  `ENABLE_OAUTH_SIGNUP` unset, the default), access can no longer be given to
  an email that has no account, because that person could never sign up to use
  it. The portal, the API and the agent's access tools refuse it with
  `409 no_account` and point to Add user, which creates the account, its access
  and a sign-in link. Accounts, service identities and removing access are
  unchanged, and so is a hub with sign-up on. See docs/auth.md.
- **Telemetry** (docs/telemetry.md):
  - A failed command carries `error_type` and `error_where` also when it only
    exits with a code. A failed eval run counts its cases' errors by class and
    Hubzoid location (`case_errors`), never their messages.
  - `installed` and the other milestones are kept as sent only once the
    destination accepts them.
  - `first_answer` also counts an eval case that answered, an MCP tool answer
    and `hubzoid test`.
  - A hub stopped in its first seconds sends `hub_started` before
    `hub_stopped`.
  - `model` is a coarse family (`claude-sonnet-4`, `gpt-5-mini`, …) with the
    provider taken from the LiteLLM prefix, and `hosting` is always set.
  - `GITHUB_ACTIONS` turns telemetry off, as `CI` does.

### Fixed
- **The eval judge works on Claude.** It no longer sends `temperature=0` to
  Claude or to reasoning models (gpt-5, o-series), which refuse it, and asks
  once more without it when another provider refuses the setting
  (hubzoid#200).
- **Windows: `eval run`, `doctor` and other commands no longer crash** with
  `UnicodeEncodeError` on a console that can't print ✓ or ✗; it prints `?`.
- **`init` and `run` stop with the fix when Claude Code is missing or signed
  out**, with the install and `claude auth login` steps. Claude Code counts as
  installed when claude-agent-sdk carries its own copy, which is the one the
  SDK runs. The supervisor's check reads a hub's `.env` only, never its named
  secret. A `claude auth status` that times out or gives no readable answer
  does not stop `run`: the test question decides.
- **Chat requests are capped before they are read in full** (hubzoid#6):
  `/v1/chat/completions` at 8 MiB, as `/api/chat` is, and settings documents
  (chat settings, branding, Diagnostics) at 1 MiB. Above it they answer 413.
- **The Workflow permissions page loads quickly on a large hub.** Both of its
  requests read the workflow files, the grants and the account markers once,
  not once per workflow, action and person (hubzoid#207).
- **Every API reads each thing once per request.** What #207 did for one page
  is now the default for every endpoint, new ones included: grants, accounts,
  settings and files are read once per request, and a workflow or definition
  file is parsed again only when it changes. On Postgres with 300 people the
  Access page went from 3,981 SQL statements to 39, Summary from 301 to 138,
  Workflows from 267 to 107 and Runs from 109 to 41, and no page's statements
  grow with the number of people any more (a test now fails if one does).
  A write, or an answer more than 2 seconds old, is read again, so a long
  request still sees a block or a grant made meanwhile. A request slower than
  `HUBZOID_SLOW_REQUEST_MS` (1000) or running `HUBZOID_CHATTY_REQUEST_SQL`
  (100) statements or more is logged as a warning; `HUBZOID_SERVER_TIMING=1`
  adds a `Server-Timing` header (docs/DEPLOYING.md).
- **The Runs page loads on Postgres before anything has run.** Until the
  workflow engine first starts there, DBOS has no tables yet, and Runs,
  personal runs and run counts answered 503 "Run history unavailable". They
  now show no runs, as on SQLite.
- **A sign-up awaiting approval is named as one** (hubzoid#208). Add user,
  Save and the server say the person signed up and is awaiting approval, with
  a new `pending` code, instead of "already has an account" or "removed". An
  organization administrator gets **Approve and give access**; anyone else is
  told to ask one. People and the agent's Access tab show "Awaiting approval"
  instead of "unavailable (removed or not found)". **Approve** keeps the
  access the administrator unchecked unchecked, and an approval followed by a
  refused access change says the account was approved.
- **A workflow that imports a package the hub doesn't have** fails with the
  workflow, the package and "add it to the hub's requirements.txt", whether
  the import is in a step or at the top of the file.
- **Learning limits in a multi-hub deployment** (hubzoid#201): the `learning:`
  block is read from the deployment's `hubzoid.yaml`, and `learning.hubs.<hub>`
  overrides it for one hub. A single hub is unchanged. See docs/learnings.md.
- **A Dreaming run no longer stays "Running" forever** when it was cut off by
  a restart (HUB-216): a run older than 30 minutes is marked as interrupted,
  also when Dreaming's schedule is off.
- **The Learnings page** tags Retire and Edit rows instead of starting their
  titles with "Retire:" and "Edit:", cuts long titles at a word with the full
  title on hover, and Dreaming says "Schedule off · a run is in progress"
  instead of "Off" and "Running".
- **`hubzoid telemetry status`** answers when the home folder, the config
  folder, the install id or the current folder can't be read.

## [2.2.3]

Security and first-run fixes since 2.2.1. `http_get` reaches public addresses
only, dependencies are updated for published advisories, a guardrail model the
hub cannot run stops the hub, `hubzoid doctor` names the fix, and a workflow's
`hub.call_llm` takes a reasoning effort. There is no 2.2.2: the version number
was skipped. No database change.
**Upgrading:** a hub whose `http_get` reaches an intranet or `localhost` site
must also list that host in `HUBZOID_HTTP_GET_PRIVATE_HOSTS` (see Security).

### Added
- **`hub.call_llm(..., effort=)`** sets one call's reasoning effort (`low`,
  `medium` or `high`), mapped as `REASONING_EFFORT` is for chat: a thinking
  budget on claude-local, Codex's effort, LiteLLM's `reasoning_effort`. Unset,
  nothing is passed, as before (hubzoid#197).

### Security
- **`http_get` reaches public addresses only.** It now uses the connectors'
  address rule: a private, local or link-local address is refused, checked on
  the addresses a name resolves to when connecting (the connection goes only
  to those), and again on every redirect, which it follows itself (at most
  five). A cloud metadata address is never reached. An IPv6 address that
  carries an IPv4 one (mapped, 6to4, NAT64, SIIT or the old `::a.b.c.d` form) is
  checked as that IPv4 address, for connectors too.
  `HUBZOID_HTTP_GET_PRIVATE_HOSTS` lists hosts on a private address it may
  still reach, such as an intranet page. A body is read up to 2 MB.
  **Upgrading:** `HTTP_ALLOWLIST` alone no longer lets `http_get` reach a
  host on a private address (an intranet site, `localhost`): list it in
  `HUBZOID_HTTP_GET_PRIVATE_HOSTS` too. `HTTP_ALLOWLIST` now applies to every
  redirect, so an allowed site that redirects to another domain (a CDN, a
  sign-in host) is refused unless that domain is listed as well.
- **The bridge's trace intercept (`/otel/v1/traces`) answers only this
  machine.** It is on only with `HUBZOID_OTEL_NORMALIZE` on the Claude
  runtime, and the edge never routed it; a request from another address to
  the bridge port now gets a 404. A batch is limited to 8 MB, sent or
  unpacked.
- **The learnings activity export (CSV) keeps formulas inert.** A cell that a
  spreadsheet would read as a formula gets a leading quote, as the feedback
  export already did.
- **Dependency updates for published advisories.** litellm 1.108.28
  (GHSA-w4c7-34wj-hqm8, GHSA-2rwg-2wh4-7c4f, CVE-2026-145671; all in
  litellm's proxy server, which Hubzoid does not use), pydantic 2.14 (CVE-2026-133426), pypdf 7.1.1
  (GHSA-j9r2-rv26-5qv2), authlib 1.9.11 (GHSA-cg3f-7pqx-v33v) and filelock
  4.4.1 in the lock. pypdf 7 is a major version; Hubzoid only reads page text
  with it. LiteLLM's price table no longer lists OpenRouter models, so
  Hubzoid prices `openrouter/...` names under the provider's own spelling
  (`openrouter/anthropic/claude-haiku-4.5` as `claude-haiku-4-5`) for cost
  estimates, dollar limits and telemetry.
- **Images.** The Hubzoid image takes Debian's security updates and a current
  pip when it is built; the sandbox image pins uv. The Dockerfile that
  `hubzoid deploy init` writes states the base image's user and health check.

- **Web app dependencies.** Mermaid 11.17.2, KaTeX 0.18.2 (one copy, for
  Mermaid too), DOMPurify 3.5.1, parse5 8 (through hast-util-from-html
  2.1), uuid 14, lodash-es 4.18, zod 4.6.7, and Vite 8.4 for the build:
  `npm audit` reports none. Diagrams still render with Mermaid's strict
  security; a new journey checks a diagram with a hostile label, link and
  click callback, and block and inline maths.

### Removed
- **The AWS deploy template left the package.** `hubzoid deploy init aws`
  now says where it is: write the files with the 2.2.1 release
  (`uvx hubzoid==2.2.1 deploy init aws . --image <image>`), see
  [docs/deploy/aws.md](docs/deploy/aws.md). Like other agent frameworks,
  cloud infrastructure templates live outside the core package. Hubzoid's
  AgentCore support (`HUBZOID_RUNNER`, `HUBZOID_MCP_HOST`, `hubzoid runner`)
  is unchanged.
- **`examples/embed-agui`** moved out of the main tree; docs link to it at the
  v2.2.1 tag. It was never part of the package or the image.

### Fixed
- **Codex hubs log a refused tool call.** A call to a tool that is not offered
  to the caller is written to the audit log as `deny` with `not offered`, as on
  Claude. Codex is also refused at start when `codex-code-mode-host` is missing
  next to a `codex` binary installed on its own; before, every tool call then
  failed inside Codex with nothing logged. An npm install includes it
  (hubzoid#193).
- **A guardrail `model` the hub cannot run stops the hub instead of turning
  the checks off.** A bare `haiku` on an OpenAI or Codex hub failed every
  prompt injection and moderation check, and with `on_error: allow` every
  message went through unchecked. The hub now refuses to start and names the
  full id to write. `hubzoid doctor` adds a `guardrails.model` row when the
  checking model needs its own key or Codex login, and checks a Bedrock hub's
  checking tier.
  [Choose the checking model](docs/guardrails.md#choose-the-checking-model)
  says which names work on which hub, and why a small model keeps replies fast.
- **Evals on OpenAI reasoning models.** The judge asked for `temperature=0`,
  which gpt-5 and the o-series refuse, so every judged case on them reported a
  judge error. The judge now drops settings a model does not take.
- **`hubzoid doctor` in the wrong folder.** Run where there is no `AGENTS.md`,
  doctor now reports one failure that names the hubs it finds nearby (or
  `hubzoid init`) and exits 2, instead of a list of follow-on failures.
- **`hubzoid doctor --json`** no longer starts with LiteLLM's provider banner
  when `MODEL` names a provider LiteLLM does not know. That model now fails
  `model.credentials` with the fix, instead of passing.
- **Ollama in doctor.** `ollama/` and `ollama_chat/` models pass without
  `OLLAMA_API_BASE`, as they run with LiteLLM's default address.

### Changed
- **Doctor names the fix.** Failed checks carry a `fix` (also in `--json`),
  printed as a `Fix:` line: which key to add to which `.env`, or how to sign in.
- **Usage data says why a first run failed.** A failed `doctor` sends the ids
  of the checks that failed and `not_a_hub`, `checks_failed` or
  `evals_pending`. A failed eval run sends case counts and whether a case
  broke, the judge broke or answers fell short. A command whose last events
  are already being sent waits up to 1.5 s at exit, so its own count is not
  lost. More LiteLLM providers are named instead of left out. See
  [docs/telemetry.md](docs/telemetry.md).
- **Sign-in is checked before the request body.** Routes that need sign-in or
  a key now check it as a FastAPI dependency, with the same checks in the same
  order, so who may call what is unchanged. An anonymous request with an
  invalid body now gets the sign-in refusal instead of a 422.

## [2.2.1]

Fixes from the 2.2.0 review. Suggesting learnings now needs a grant, the
Access screen is regrouped, saving to GitHub can use the machine's own Git
login, and the People tab loads quickly on Postgres. No database change.

### Changed
- **Suggest learnings is a grant.** People need **Suggest learnings** on an
  agent to suggest a change to its knowledge. Reviewers and managers have it
  without one. Without it there is no Suggest button and no team offer in
  chat, and corrections and ratings are still kept for Dreaming.
  `learning.suggest: everyone` in hubzoid.yaml keeps the 2.2.0 behaviour.
- **Access screen.** A new **Learning** group holds Suggest learnings,
  Review learnings and Read other people's chats (was Review conversations).
  **Hubzoid tools** is now **Built-in tools**, with sub-headings Chat
  features, From chat, Sharing, Assistants and Workflows. `curator` reads
  **Edit this agent from chat**, and no longer gives suggesting.
- **Saving to GitHub with the machine's own login.** On the hub's own
  checkout, with no `HUBZOID_LEARNINGS_TOKEN`, publishing signs in with the
  machine's Git credential helper or SSH agent, as `git push` from that
  folder would, and opens the pull request with the same GitHub login. No
  other Git setting from the machine applies, and Git never prompts. A hub
  built into an image (`HUBZOID_LEARNINGS_REPO`) still needs the token.
  `hubzoid learning status` says which login is used.

### Fixed
- **A hub with no Git folder** no longer says "Couldn't save to files".
  Settings says the learnings are kept in the agent, not in its files.
- **A hub built into an image** shows learnings as saved once a save
  reached the repository, without waiting for the next deploy. Settings
  offers **Retry** after a failed save and **Check again** while a pull
  request waits.
- **Stop using** shows on approved learnings.
- **A phone number at the end of a sentence** is caught by the learning
  checks.
- **Error messages** show the error icon, not the success one.
- **History, lists and Slack use plain words:** "sent for review" for a
  pull request, the agent change's title, no repeated name or day in a row,
  note names instead of file paths, Now and After instead of a diff in the
  Slack digest, the agent's name in the weekly Dreaming message, correct
  plurals, and origin words in the Memory download.
- **People tab** reads access for everyone in a few queries instead of
  several per person and agent, so it opens in under a second on Postgres
  (hubzoid#183).
- **Workflows "Runs as"** comes from each hub's own process. Another hub's
  workflows no longer show this process's account with "Can't run". A hub
  that has not reported yet shows "Status not available".

## [2.2.0]

The agent learns from the people who use it, with review. Each person gets
their own memory, and the team teaches the agent through learnings a reviewer
approves. Corrections and ratings become signals, an optional weekly Dreaming
run suggests improvements, and chats can be reviewed with every read logged.
Also anonymous usage telemetry, on by default. One database migration
(`op_0100`, new tables only).

### Added
- **Memory.** Each person's own notes for an agent, saved only when they ask
  ("remember that I prefer tables") or tap Keep on an offer. A quiet line
  under the answer shows what was kept, with Undo. People see, edit, download
  and delete their notes in Settings, Memory. Notes from the old one-block
  personal memory are brought in once. [docs/memory.md](docs/memory.md).
- **Learnings.** Anyone who uses an agent can suggest a change to its
  knowledge, and a reviewer approves it. The reviewer reads what changes in
  plain words (Now and After), can Try it first, and approves in one tap,
  tied to the exact text shown. An approved learning is used from the next
  answer and saved to the hub's files as one Git commit by Hubzoid. Skills,
  sub-agents and instructions need a manager. Six settings for the owner, in
  the database, each change logged. [docs/learnings.md](docs/learnings.md).
- **Signals and offers.** Corrections, thumbs, regenerates and undos are
  recorded as signals. When something is worth keeping, one quiet line under
  the answer offers to remember it for the person or suggest it to the team,
  and never blocks the chat. Based on shows what an answer read, with Report
  as wrong. Each person can opt out in Settings, Memory, Privacy.
  [docs/signals.md](docs/signals.md).
- **Dreaming.** A weekly run, off until the owner turns it on, that reads how
  the agent was used and suggests learnings with their evidence, or asks a
  reviewer when nobody said what is right. It never applies anything.
  Preview shows the model calls a run would use. [docs/dreaming.md](docs/dreaming.md).
- **Reviewing conversations.** People granted Review conversations can read
  chats with an agent, read only. Every chat says so under the message box,
  every read is logged for the owner, and each person sees who opened their
  chats. [docs/reviewing-conversations.md](docs/reviewing-conversations.md).
- **Anonymous usage telemetry, on by default.** Hubzoid sends anonymous
  usage data (commands, hub starts and stops, finished runs, first-time
  milestones and one summary per day, with versions, system details, where
  in Hubzoid's code an error surfaced and a rough location from the IP) so
  its makers can see whether installs work and what fails. Never prompts,
  replies, files, names, error messages or keys. Turn it off with
  `hubzoid telemetry off`, `HUBZOID_TELEMETRY=0` or `DO_NOT_TRACK=1`; it is
  also off in CI and test runs. `hubzoid telemetry show` prints exactly what
  is sent, and `HUBZOID_TELEMETRY=log` prints each event instead of sending
  it. Repeats are folded, so a loop or a restarting hub sends each kind of
  event 3 times a day and then one counted event an hour at most. Every
  event and field: [docs/telemetry.md](docs/telemetry.md).

- **Publishing from a hub with no Git checkout.** A hub built into an image
  now keeps what it changes about itself. The image has Git. With a
  protected `main` Hubzoid publishes through a pull request: it pushes the
  agent's own branch (`hubzoid/publish/<agent's folder>`) and, on GitHub,
  opens and labels the pull request. `learning.publish` picks `auto`,
  `push` or `pull_request`. In a repository that holds several agents each
  has its own branch, so one never drops what another has waiting. Merging
  stays the repository's job, with an example Action in
  [docs/learnings.md](docs/learnings.md).
- **Scheduled tasks publish the same way.** A task with `commit:` on a hub
  with no checkout hands its changed files to the publisher instead of
  failing. A file someone changed in the repository meanwhile is never
  overwritten. [docs/schedule.md](docs/schedule.md).
- **Publishing says where it stands.** Settings, Learnings says in plain
  words when approved learnings are sent for review and not saved to files
  yet, or that the last attempt could not save, and Retry says what
  happened instead of "Saved to files" every time. For whoever runs the
  hub, `hubzoid learning status`, `hubzoid learnings publish` and
  `hubzoid doctor` name the pull request or the reason in one line.
  `hubzoid schedule run` says when a task's files were sent for publishing.
- **A learning and a hub change on the same file go in one publish.** The
  approved learnings are written on top of the change's text, so a file
  needs one pull request, not two. A file that differs from the approved
  text only by approved learnings counts as holding it.
- **`hubzoid.learnings.read_text`** gives a hub's own tool a file as the
  agent reads it, with approved learnings applied.

### Changed
- **Channel keys can live in a hub's secret.** The edge forwards
  `/webhooks/<hub>/...` to any hub whose `.env` names
  `HUBZOID_INBOUND_UPSTREAM`, and a hub run on its own reads its WhatsApp,
  Telegram, webhook and Slack keys through its settings layers. The edge
  never reads a hub's secret.
- **Deploys.** [docs/DEPLOYING.md](docs/DEPLOYING.md) says what each part
  does while two copies of one hub overlap, and how to deploy that way.
- **The GitHub star comes back after a week.** The first X hides it for 7
  days and the second for good. It warms once after a first complete answer.

### Fixed
- **The edge's workflow monitor no longer reads a hub's secret.** It failed
  every cycle where it was refused, and the "workflows stopped" alert never
  went out. It now uses the edge's own alert settings or the hub's `.env`,
  and says so once when there are none.
- **JSON log lines stay JSON under `hubzoid run`.** A line from a hub or the
  edge is printed as it is, without `[name]` in front.
- **Two copies of one hub during a deploy.** A copy no longer treats a
  channel reply the other copy is sending, or a publish it is running, as
  interrupted, and Dreaming cannot start twice.
- **Safari** shows generated pages in the Documents pane. Settings' Back to
  chat is a full row, and a checkout shows its version.

## [2.1.4]

Slack answers no longer start with a separate "Accepted" message. No database
change.

### Changed
- **Slack acknowledgement.** A request in Slack gets the eyes reaction on the
  person's message and then the answer, without the separate `Accepted.
  Request 3f2a91c0.` message before it. The request id is in the hub's log
  instead. Set `ack_message: true` in the connection's `provider_config` to
  post the line again. Other channels are unchanged.

## [2.1.3]

A bug-fix release for Slack open mode, the Documents pane, chat tables and
multi-hub gateways. The Documents pane gains table previews for CSV and Excel
files and shows PDFs in the browser's own viewer. No database change and no new
setting.

### Fixed
- **Slack open mode.** A person with a Hubzoid account but no access to this
  hub, including one with a linked Slack account, now gets a guest answer
  instead of a refusal. Blocked and pending accounts are still refused, and an
  access-store outage makes the message wait. A guest made from an account is
  checked again when its run starts, when a queued message is taken from the
  queue and on each tool call, so blocking the account stops a queued reply
  before the model runs. An outage at that point answers 503 "access check
  unavailable", not a revocation.
- **Ratings in Slack** follow hub access. A member matched by email can rate an
  answer without linking Slack, and guests are told their ratings are not
  saved.
- **`hubzoid channels doctor`** no longer fails with a TypeError on a Socket
  Mode connection (slack_sdk 3.48 takes `app_token` as a keyword only).
- **Charts in the Documents pane.** A page wider than the pane is scaled down
  to fit, to a 60% minimum, and fitted again as content arrives after load. A
  Fit button switches to actual size. A page that tries to load code, images or
  data from another site, which previews block, now says which site was
  blocked and what kind of request it was. The dashboard skill tells agents to
  build pages that fit.
- **Copying tables.** Tables in chat answers and in Markdown documents copy
  HTML plus tab-separated text, so a paste into a spreadsheet keeps rows and
  columns. Copy as Markdown and Download CSV sit beside it. Cells that look
  like a formula are pasted as text. If the clipboard is refused, two fallbacks
  still copy the table.
- **Gateway (#171).** With several hubs behind one edge, a hub with
  `MCP_SERVER=true` and no `MCP_PUBLIC_URL` gets `<public_url>/b/<slug>/mcp`,
  as `hubzoid run <hub> --behind` already gave it, instead of stopping the edge
  with "MCP_PUBLIC_URL requires HTTPS". A hub's own value still wins. With no
  public address and a network bind, the edge stops with a message naming the
  hub and what to set.

### Added
- **CSV, Excel and PDF previews.** CSV, TSV, XLSX and XLSM files show as
  tables in the Documents pane and on published pages, one tab per sheet.
  They are read on the server with bounded work (a zip-bomb guard, a streaming
  pre-scan that limits the cells read, and caps on rows, columns and
  characters), and a preview says what it left out. PDFs open in the browser's
  own viewer. The file API keeps `kind` and adds `preview` (`table` for these
  spreadsheet types) and `?as=table`. See `docs/api.md`.

## [2.1.2]

A bug-fix and hardening release across Slack and channels, the web app,
workflows and schedules, and access and approvals. Slack connections gain an
opt-in open mode. The test suite gains property tests, a nightly coverage run
and lint checks. One additive database change (`op_0092`).

### Fixed
- **Schedules (#159).** Per-minute schedules no longer skip about one slot in
  seven: the dispatcher never ticks before the minute. Every skipped slot logs
  a warning with its reason. A slot inside a short restart runs on resume. A
  bridge stopped mid-backup no longer pauses every schedule for up to three
  hours. Catch-up skips paused workflows and waits out a backup hold, and each
  workflow's missed count is its own. A retried step that runs out raises its
  own error.
- **Approvals and access.** Someone who lost access to an agent can no longer
  approve, answer or request changes, and is offered only Reject. A workflow
  waiting on an approval stops when its own account loses access. A running
  MCP call stops when its connection is revoked. An approved signup works at
  once. `read_hub_file` and hub changes no longer follow a link into
  `restricted/`. Hub changes to `prompts/` work. An interrupted access change
  link shows as failed.
- **Slack and channels.** Every refusal gets a clear notice instead of a raw
  HTTP error or silence, including the 1.x Slack, Telegram and WhatsApp
  bridges. Refusal notices in Slack channels are private to the person who
  asked and survive rate limits. A sender from another Slack workspace is
  refused even when Slack leaves out the shared flag. A brief access-store
  error retries instead of refusing. Socket Mode reconnects after a CLI apply,
  a token change or a dropped connection. Channel runs show under their
  channel in Usage. Long replies keep code blocks closed.
- **Web app.** Charts render in the Documents pane (#161): the pane allows
  scripts and styles from jsDelivr, cdnjs and unpkg and still blocks every
  request out (`HUBZOID_ARTIFACT_ALLOW_ORIGINS` replaces the list, `none` turns
  it off). Documents get an Open button and a list that stays current. Live
  replies recover after a restart or a background tab (#127). Sends keep their
  order, Stop right after Send works, a refused send keeps the typed text, and
  document edits detect conflicts. A finished reply can no longer be reported
  as interrupted by the server. The upload limit follows
  `HUBZOID_MAX_UPLOAD_BYTES`.
- **CLI.** `hubzoid chat operations submit` no longer crashes. `hubzoid
  workspace drafts` commands point to `hubzoid hub-changes`. `--json` errors
  are JSON.
- Four regular expressions that took quadratic time on long input, including
  the redaction of tool output.

### Added
- **Slack open mode (off by default).** An organization administrator can let
  anyone in a connection's own Slack workspace ask its agent. People whose
  confirmed Slack email matches an account keep that account's access.
  Everyone else is a Slack guest: unrestricted content and read-only built-in
  tools only, no approvals or workflows, and a daily cap. `hubzoid channels doctor`
  warns while it is on. See `docs/ADMINISTRATION.md`.
- Previously undocumented operator settings are documented (#45), and a test
  fails on any new undocumented `HUBZOID_*` setting.

### Testing
- Hypothesis property tests, ruff bug rules and a web type check in PR CI.
- A nightly workflow with coverage (90% of statements, floor 85%) and large
  property-test runs.

## [2.1.1]

A hub's agent turns can run on Amazon Bedrock AgentCore, one microVM per chat,
while the hub service keeps chats, sign-in, channels, workflows, schedules and
approvals. The hub's MCP server can run there too, with the hub's own sign-in.
`hubzoid deploy init aws` writes one CloudFormation stack for all of it,
verified end to end on AWS. Everything is off unless set: one new empty table is
the only change for existing deployments.

### Added
- **Agent turns on Amazon Bedrock AgentCore (off unless set).** With
  `HUBZOID_RUNNER=agentcore` and `HUBZOID_AGENTCORE_RUNTIME_ARN`, the hub
  service keeps everything it owns (chats and history, sign-in, channels,
  workflows, schedules, approvals, migrations) and sends each agent turn and
  its tools to an AgentCore runtime, one microVM per chat. The same image
  serves it (`hubzoid runner serve`, chosen by `HUBZOID_ROLE=runner`). The hub
  service records every call first (`hz_runner_calls`, one new table); the
  runner runs only a call it can claim once with an identical request, checks
  it before every tool step and stops within seconds when it is cancelled.
  Runners never migrate the database or start schedules. Evals, titles and
  `hub.call_llm` stay in the hub service. A tool on the runner that would start
  a workflow says to start it from the hub service.
- **The hub's MCP server on AgentCore (off unless set).** `hubzoid runner mcp`
  (`HUBZOID_ROLE=mcp`) serves it as an AgentCore MCP runtime with the hub's own
  sign-in: AgentCore checks the token's issuer, Hubzoid the person's grant and
  that the token was issued for that address (`HUBZOID_MCP_AGENTCORE_URL`).
- **`hubzoid deploy init aws`.** A CloudFormation template for the hub service
  on ECS Fargate behind a load balancer and CloudFront, PostgreSQL on RDS, the
  hub's data on EFS, an arm64 image build in CodeBuild, and the AgentCore
  runner and MCP runtime with a resource policy that lets only the hub service
  invoke the runner. [docs/deploy/aws.md](docs/deploy/aws.md).
- `hubzoid doctor` and Settings > Diagnostics check the runner when it is on.
- `HUBZOID_FORWARDED_PROTO_HEADER` (off by default): the edge trusts a front
  door's own scheme header, so sign-in cookies stay `Secure` behind CloudFront
  and a plain-HTTP load balancer.

## [2.0.9]

An assistant connected over MCP (Claude Code, Claude) can now do what chat
does, and gets the apps a person connected in Settings. Amazon Bedrock is an
opt-in model provider. The Hubzoid API is published with JWT access tokens and
machine callers. Hosted deployments can run each hub as its own service, with
an audit log of tool calls and sign-ins. Guardrails and a CI release gate are
new and off unless set. The Usage page shows where usage comes from, and a
resumed Claude chat's cost is no longer counted again on every turn. Plus
fixes from a team that built an IT helpdesk agent on 2.0.8, and dependency
updates with published security advisories.

### Security
- **Only a key with the new `approve` operation decides.** A personal API key
  with `manage` could approve, deny or resolve work-item operations through
  Settings, while approvals and questions refused every key. Now `approve`, in
  no preset, is the one operation that reaches `/api/requests/.../decisions` and
  work-item approve, deny and resolve. The decision records the key
  (`decided_via: api_key`, the key id in the settle event, `via` on work-item
  decisions). Hub changes stay person-only. Portal actors keep their credential
  kind, so a key can no longer pass the session-only check on access changes.
- **Sign-in off: only this computer is the owner.** A request through a tunnel
  or proxy, from another machine, or from another site's page is no longer the
  local owner. A raw TCP forward (`ssh -R`) adds no header and still looks
  local: turn sign-in on before using one. `hubzoid run` and doctor warn when
  a public URL is set with sign-in off. See [docs/auth.md](docs/auth.md#local-mode) and the upgrade notes.
- **A connector's `tools:` allow-list hides the other tools on Claude too**,
  and a call outside it is refused.
- **Credential query values (`?api_key=`) are redacted in access logs.**
- Dependencies with published advisories are raised (Pillow, pypdf, authlib,
  cryptography, mcp, fastmcp, litellm and the Docker lock; #142). OIDC, Google
  and Microsoft sign-in work when authlib runs on httpx2.

### Added
- **Each hub as its own service behind one web app.** A hub's `.env` may set
  `HUBZOID_BRIDGE_UPSTREAM` (and `HUBZOID_INBOUND_UPSTREAM`) to where its bridge
  runs. The edge routes that hub there and checks its health, so people see
  "restarting" while it is down and the other hubs keep working. The hub's own
  service runs `hubzoid run <hub> --behind <public URL>`, listens on
  `HUBZOID_BRIDGE_HOST` and trusts forwarded client addresses only from
  `HUBZOID_TRUSTED_PROXIES`. It refuses to start on the network with sign-in
  off, or without the shared database, deployment key or trusted proxy range.
  See docs/DEPLOYING.md, Path C.
- **Audit log for security teams** (`HUBZOID_AUDIT=off|log|db|both`, off by
  default). One redacted record per tool call (who, which tool, allowed or
  refused, outcome, duration, result size, argument names and identifiers),
  per sign-in event (failures, lockouts, API key use) and per admin change.
  `log` writes JSON lines for CloudWatch or a SIEM, `db` keeps them for the
  Activity page (`HUBZOID_AUDIT_RETENTION_DAYS`, default 90).
  `HUBZOID_AUDIT_ARGS=redacted` keeps argument values after the credential
  scrub and masks personal data. See docs/AUDIT.md.
- **Activity: Tool calls and Sign-in events**, with filters for agent, time,
  person, allowed or refused, finished or failed, tool and channel, and an
  **Export** button.
- **Audit export.** `GET /portal/api/audit/export` (admins) and `hubzoid audit
  <hub> --export` write every stored record, oldest first, as JSON lines.
- **JSON logs.** `HUBZOID_LOG_FORMAT=json` writes every log line as a JSON
  object with the hub, person, surface, chat, workflow run, client address and
  trace id, through the credential scrub.
- **`/readyz`** beside `/healthz`, on the bridge and the edge: 503 while the
  database does not answer or its schema is behind. For a load balancer's
  target group.
- **Hosted deployment settings.** `HUBZOID_REQUIRE_SECRET_KEY` refuses to make
  a key file (`hubzoid secrets new-key` prints a key), `HUBZOID_DB_POOL_SIZE`,
  `_MAX_OVERFLOW`, `_POOL_TIMEOUT`, `_POOL_RECYCLE` and
  `HUBZOID_DB_CONNECT_TIMEOUT` size the database pool, `HUBZOID_OTEL_SIGNALS`
  chooses traces, metrics and logs, and `HUBZOID_OTEL_CONTENT` (none, tools,
  full) caps the content telemetry carries. With a tracer set up, every tool
  call is an `execute_tool` span.
- `hubzoid doctor` fails a SQLite database on a network filesystem (EFS), and
  `hubzoid status` from another container says where the deployment runs.
- **Guardrails** (`proposals/2026-11-20-release-gate-and-guardrails.md`,
  [docs](docs/guardrails.md)). A `guardrails:` key in the main agent's
  `AGENTS.md` turns on checks on what people send and what the agent replies:
  a prompt-injection check and a moderation check (one small model call per
  message, Haiku on Claude hubs) and personal-data masking (email, phone, card
  numbers and the hub's own patterns, in and out). Each is off, warn or block,
  and personal data can also be redacted. A blocked message never reaches the
  agent and is left out of later history. Decisions go to the access log and
  the Activity page, never with the message text. Off unless set; workflows,
  images and tool results are not checked.
- **`hubzoid eval run --required`**: the CI release gate. It runs exactly the
  cases `quality/manifest.yaml` requires, chosen as doctor chooses them, and
  exits 2 when the gate cannot be trusted (no manifest, nothing required, a
  name that matches no case, a required case that is off or checks nothing,
  or `--tag`, `--case`, `--no-judge` or `--model` with it). Every results file
  and JUnit report now records the Hubzoid version and the hub's Git commit.
- **MCP access tokens are JWTs** (RFC 9068, RS256) that outside verifiers such
  as AWS AgentCore can check from the issuer's metadata (`jwks_uri`) or an
  OpenID-style discovery document. The live grant check still runs on every
  call. One key set per deployment, encrypted in the operational database or
  operator-managed (`HUBZOID_MCP_SIGNING_KEY`), with
  `hubzoid mcp signing-keys list|rotate [--now]`. Refresh tokens, API keys and
  sessions stay opaque.
- **Machine callers with their own JWT.** An `apps:` entry with an `api:` block
  lets a CI job or cloud workload call the API with a token from its own issuer
  (GitHub Actions, a workload identity). It acts as one fixed account, every
  token must carry the required claims, it gets a key's operation rules
  without `approve`, and removing or disabling the app stops its running work.
- **Start a "Run for me" report over the API:** `POST /portal/api/my/runs`, as
  the caller, with `Idempotency-Key`, `confirm` for workflows that ask for a
  yes, and the run in the person's history (`trigger: api`).
- **The API reference lists exactly the published routes** with `stable` or
  `beta`, the key operations that may call each one and the main request,
  response and event shapes. It adds the chat engine, runs, hub changes,
  memory, notification webhooks, workflow runs and work-item decisions, and a
  snapshot test guards it.
- **`my_requests` over MCP** lists the approvals and questions waiting for the
  person, with the Inbox link. Read only.
- `hubzoid auth keys create --operations` and an "Also decide approvals and
  questions" option in Settings.
- **MCP at par with chat** (`proposals/2026-11-20-mcp-parity.md`). Over hosted
  MCP:
  - `write_artifact`, `make_excel`, `make_pdf`, `make_word` and
    `list_artifacts` work in each person's own file space and return the same
    download link as chat, plus an MCP resource link the assistant can read
    back. Only the person who made a file can read it.
  - `upload_file` hands the hub a file the person gave their assistant (up to
    2.5 MB), for `read_upload`, `read_upload_full` and the hub's own tools.
  - `ask_question`, approvals and a workflow run's questions are asked in
    place through MCP elicitation when the client supports it (Claude Code
    does). An approval or a workflow run's answer is recorded in the inbox as
    the person's decision, and an `ask_question` answer goes straight back to
    the assistant. Otherwise the result says to ask the person, or where to
    approve.
  - `remember` and the hub change tools work with chat's gate (Save shared
    knowledge or managing the hub, in-app editing on): a member's change is
    reviewed in Settings, Hub changes.
  - Core skills such as `dashboard` are listed.
  - Sub-agents that run on their own `model:` are offered as `handover_<name>`
    to people with the new grant **Use sub-agents on this agent's model from
    an assistant** (`mcp_delegates`), because the agent pays for those model
    calls. Usage is recorded under the person, on surface `mcp`.
  - The endpoint keeps a session per connected assistant, which elicitation
    needs. `MCP_STATELESS=true` keeps the earlier one-request mode, without
    elicitation.
- **Amazon Bedrock as a model provider** (`proposals/2026-11-20-bedrock-provider.md`,
  [docs/bedrock.md](docs/bedrock.md)). Opt in per hub with
  `MODEL=bedrock/sonnet` (or `opus`, `haiku`, a Bedrock id or ARN) and
  `AWS_REGION`. Claude runs on the same Claude runtime, billed by AWS; other
  Bedrock models run on LiteLLM. `claude-local` with the subscription stays the
  default and is unchanged. A bare `model: opus` follows the hub's provider and
  `claude-local/opus` or `bedrock/opus` picks one on purpose, so a hub can mix
  them per task, each call with only its own credentials. The tiers are pinned
  to what they mean on `claude-local`, as profiles for the region. A hub
  without a region does not start. Doctor and Settings diagnostics check the
  region, AWS identity and model, the web search switch hides on Bedrock, and a
  dollar limit stops when the CLI reports no cost for a Bedrock call.
- **Connected apps reach assistants over MCP.** An assistant connected to an
  agent's hosted MCP endpoint (Claude Code, Claude) now gets the apps the
  person connected in Settings, as `my_<id>__<tool>`, called as that person
  with the same grants, allow-lists, approval rules and access log as chat.
  After connecting an app, reconnect the assistant to load its tools (in
  Claude Code: `/mcp`, then Reconnect) (#144).
- `hubzoid doctor` checks `agents.mode` (how each sub-agent runs, and why its
  `model:` or `tools:` is ignored) and `connectors.files` (connector files that
  didn't load).
- Evals fail a case that names a tool the agent doesn't have.
- `hubzoid channels list` shows running 1.x channels.

- **Usage shows where usage comes from, what it costs and how it runs.** One
  period (24 hours, 7 days, 30 days) and an agent filter drive every section:
  six totals with the change against the previous period, tokens and cost over
  time (input, input read from cache, output), by channel, by what started the
  calls (chat, schedules, by hand, events, MCP, evals), a sortable, searchable
  table of agents with their monthly limits, response times (first words in web
  chat, p50 and p95), by model and by person (admins only, searched and paged).
  Settings › Agents gains pages and an errors column. New read-only endpoints
  `GET /portal/api/usage` and `/portal/api/usage/people`. Usage rows now record
  what started each call and, where the provider reports them, cache and
  reasoning tokens (one additive migration, `op_0083`). Rows written before it
  count in every total and show as "Earlier, not tracked".
- **ClickUp channel** ([docs](docs/channels/clickup.md), #145). Move a task to a
  status you choose, or add a tag, and the work happens on that task: questions
  and results come back as comments, a reply from the person who asked answers
  the question the work waits on, and the task's status can follow the work.
  `hubzoid channels clickup setup` and `teardown` make and delete its webhooks,
  and `members` lists the workspace's people to link with `hubzoid channels link`.
- **Failed commit statuses as failed checks.** A GitHub connection's new
  `rules.status_failures` lists status contexts and the one login allowed to
  post each, for example Engineering Desk's `engineering-desk/review` gate. A
  failed status from that login, on the one open pull request whose head is
  that commit, reaches the workflow as a `ci_failure` with
  `failure_kind: status`. `getCiFailureContext` returns those statuses as
  jobs, with the linked comment when it is on the same pull request by the
  same login. Off by default. New GitHub Apps ask for Commit statuses: read and
  the Status event; an existing App needs both added (see
  docs/channels/github.md). Doctor warns when a rule is set without them, and
  every other read keeps working.

### Changed
- **A Claude id under `bedrock/` runs on the Claude runtime**, not LiteLLM.
  Write `bedrock/converse/<id>` to keep a Claude model on LiteLLM. No sample,
  test or known hub used `bedrock/` before.
- **claude-agent-sdk 0.2.162 or later** (Claude Code 2.1.285), for the Bedrock
  settings. It moves every Claude hub to the newer CLI.
- `hub.call_llm(model="opus")` and an eval judge model of `opus` on a
  `claude-local` hub now run on the subscription, as a scheduled task's
  `model: opus` already did. They used to go to LiteLLM.
- Settings diagnostics and the Get started card read the hub's model as the
  runtime does (`.env`, then `AGENTS.md`), not `MODEL` from the environment only.

### Fixed
- **`request.created` webhooks are delivered.** They were accepted in a
  target's events but never sent. They now come from the persisted request
  events (so a restart loses none), go to the people who may act, and carry the
  request id, kind and Inbox link, never its content.
- **Webhook retries no longer stall.** The deliverer stopped after three idle
  passes, so a retry waited for the next chat reply. It now sleeps until the
  next due delivery and starts at boot when there is work.
- `connect_account` over MCP no longer tells the person a connected app can be
  used now while their assistant cannot see its tools: it says to reconnect.
- `hubzoid channels doctor` no longer fails Slack Socket Mode, or GitHub without
  a webhook secret, for a missing public URL.
- Claude sub-agents answer within the turn; the prompt names Claude's call.
- No misleading "tools whitelist ignored" warning over MCP.
- Docs: the two ways to connect Slack and WhatsApp, and stale `--slack` steps.
- Usage: the per-agent rows now follow the period (24 hours, 7 days, 30 days)
  like the totals above them. They used to show this month whatever the
  period. Monthly limit bars still count the calendar month and say so.
  Settings › Agents always shows 30 days, as its columns say, even when the
  address carries another period.
- The usage cost of a resumed Claude chat counted the session's earlier turns
  again on every turn, so costs read several times too high. Each turn now
  records its own cost (migration op_0082).
- **Traces keep reaching Langfuse v4.** Langfuse Cloud asks OTLP senders for
  `x-langfuse-ingestion-version: 4` and may delay or stop uploads without it.
  Hubzoid now adds it by itself when `HUBZOID_OTEL_ENDPOINT` is Langfuse (path
  ends in `/api/public/otel`): on the claude-local subprocess, the
  `HUBZOID_OTEL_NORMALIZE` relay and the LiteLLM path. No `.env` change is
  needed. A value set in `OTEL_EXPORTER_OTLP_HEADERS` wins and is not
  duplicated. Other OTLP endpoints are untouched. The reference collector
  config sets the header on its Langfuse exporter.

### Docs
- [CI for a hub](docs/ci.md) with a ready GitHub Actions file
  (`examples/ci/hubzoid-checks.yml`: the hub's tests, then the required evals),
  and [Rolling back](docs/rollback.md): a change, the hub's files, or the
  Hubzoid version, and how to rehearse it.
- [Guardrails](docs/guardrails.md): the frontmatter, what each mode does, and
  three starter safety cases to require with `required_tags: [safety]`.
- `docs/api.md` rewritten around the published reference: credentials and key
  operations, machine callers, conversations and events, approvals, workflows,
  hub changes, webhooks with signature checking, and the stability rule.
  `docs/mcp-server.md` describes the JWT access tokens, signing keys and what
  is still untested on AWS AgentCore.

## [2.0.8]

Doctor and login detection are more accurate, `ANTHROPIC_API_KEY` no longer
overrides a subscription login by accident, evals can stand in for GitHub tools
an agent has not connected yet, and connecting GitHub keeps the agent's
workflow, rules and routes. Work started from a chat reports back in that
chat, and a new chat shows an agent's managers its Get started cards.
Two-step sign-in is optional by default, a brand's name replaces Hubzoid where
people see it, and the WhatsApp listener answers only its own number.

### Added
- **Smarter login detection.** Hubzoid asks each CLI for its login status and
  plan (Claude Code and Codex), names the plan, and picks the better login when
  there is more than one. For Codex it reads `auth.json` and the plan claim in
  its login token; the token is never shown, logged or stored. A Codex login
  stored in the keychain is named, with the fix, by Diagnostics, doctor and
  `hubzoid init`, instead of being reported as missing.
- **One check call after init picks a sign-in.** When init sets up an agent on
  a Claude Code or Codex sign-in, it makes one real model call, so a bad login
  shows up then, not on the first chat. A pasted API key is not checked this
  way. If a key-only Claude Code setup fails the call, init says to check the
  key. The same call is an active diagnostic, `model.reply`.
- **A Claude subscription login wins over an inherited API key.** If you have
  both a Claude subscription login (or `CLAUDE_CODE_OAUTH_TOKEN`) and
  `ANTHROPIC_API_KEY` in your shell, the key is ignored, so a stray key does not
  bill the API. The login check asks Claude Code with the API-key variables
  removed, so it sees the plan login even when a key is set, and doctor says the
  key is ignored. To use an API key on purpose, set `MODEL=anthropic/<model>`.
  With only an API key, a key-only setup still counts as signed in and keeps its
  key. With `ANTHROPIC_BASE_URL` set for a gateway, nothing changes. If the
  login cannot be read while a key is set, a warning says the key will be used.
- **Eval fakes cover GitHub tools the agent has not connected.** A case can
  fake a GitHub tool even when GitHub is not connected, so the check runs on a
  fresh copy. The stand-in exists only inside the eval case, for the agent (not
  for isolated agents). A call no fake matches is blocked, never sent to GitHub.
- **Connect GitHub with a token, then confirm.** `hubzoid channels github
  connect ... --mode pat` turns intake on with `--yes`, or a yes at the prompt.
  Without one, a new connection starts paused, and connect prints the
  `hubzoid channels resume` command that turns it on.
- **Channel files can name their own secrets** as `secret:channel/<channel>/<name>`,
  without the agent's folder name, and every reference Hubzoid writes uses that
  form. Existing four-part refs and channel files work unchanged.
- **Manual GitHub intake can pick a route:** `hubzoid channels github intake
  --route NAME`, any route the connection's workflow declares.
- **Work items started from a web chat report back in that chat.** A workflow
  run started from a chat already did. A work item (how the Software Factory
  takes chat requests) showed its questions and approvals only under Inbox,
  and its result never came back. Now both show up where you asked. The chat
  comes from the server session only, and a chat named by the caller is
  dropped. A result that arrives after the chat stopped waiting shows the
  workflow's `reply`, `refused` or `answer` text, not every key, cut at the
  same lengths as a quick result, and the agent reads it as data. A paused work
  item posts no result; a stopped one says why, in a fixed sentence.
- **Get started cards in the chat.** An agent's `get-started.yaml` names up to
  six setup cards: its model sign-in, any of its doctor checks, or a fixed
  line. A manager sees them on the chat's empty screen, with each check's
  status, a short line and the fix. A check can return a `card` with its own
  line and detail. Doctor reports an invalid file. See
  [Hub settings and checks](docs/hub-settings.md#get-started-cards-get-startedyaml).
- **The brand's name everywhere people see it.** With a brand, the browser
  tab before the app loads, the pages for connecting an assistant over MCP,
  workflow alert emails and Slack messages, the email draft check and the app
  name a provider shows for a connector use `identity.name`. Messages in chat
  channels and web app errors no longer name Hubzoid. A brand can hide the
  small hubzoid mark on the sign-in page with `hidden_features: [hubzoid_mark]`.
  The version line and GitHub star in Settings stay.

### Changed
- **Two-step sign-in is optional by default.** A new deployment no longer asks
  administrators to set up an authenticator at their first sign-in. Anyone can
  still turn it on under Settings → Security, and anyone who has it keeps being
  asked for a code. To require it, choose who under Settings → Organization →
  Sign-in, or set `HUBZOID_MFA_REQUIRED=admins` (or `all`). A deployment that
  already chose a rule keeps it.

### Fixed
- **A fresh install imports GitHub support again.** hishel 2.0.0, released on
  5 November, removed the `CachePolicy` that githubkit 0.16 imports, and
  githubkit allowed it. Hubzoid now requires `hishel>=1.3.0,<2`.
- **WhatsApp answers only its own number.** One WhatsApp Business Account can
  hold several numbers, and Meta sends every number's messages to every app
  subscribed to it. The env-based WhatsApp listener (`WHATSAPP_*` in the hub
  `.env`) now skips any message not sent to its `WHATSAPP_PHONE_NUMBER_ID`,
  before dedup, the sender lookup, read receipts or a reply. Before, a hub on a
  shared account answered messages sent to other teams' numbers, and told
  their senders they were not registered. The channel-file path already did
  this. No new setting.
- **The follow link opens the work item.** `/settings#/me/work/<agent>/<item>`
  opened the Profile page when Settings was loaded fresh. It now opens the work
  item, on wide and narrow screens.
- **Evals on a never-started agent run as its owner when sign-in is off.** A
  case run as the local owner on a fresh copy used to be refused the agent's
  tools. With sign-in on, nothing changes.
- **The eval judge sees only the tools the agent was offered.** A tool hidden
  from the agent, such as `propose_hub_change` while in-app editing is off, was
  still in the judge's list, so the judge marked answers down for not calling
  it.
- **Dollar limits skip `codex-local` when another limit bounds the call.** A
  Codex login has no per-call charge, so a dollar limit cannot count it. If a
  turn or token limit still bounds the call, it runs under that limit, and
  `hubzoid budgets show` says so. With dollar limits only, its calls are still
  refused, and `budgets show` says what to add. Any other model with no price
  is refused under a dollar limit, as before.
- **The secret-ref error suggests the right form.** A reference to another
  agent's or another channel's secret now points to `secret:channel/<id>/<name>`
  for this agent's own slot.
- **A refused GitHub connect leaves no token behind.** If the connection is
  refused, a new token is removed, and a reconnect keeps the old one.
- **Backup Claude tokens work with an inherited API key.** With
  `CLAUDE_CODE_OAUTH_TOKEN_SECONDARY` or `_TERTIARY` set, a stray
  `ANTHROPIC_API_KEY` or `ANTHROPIC_AUTH_TOKEN` stopped every turn. The key is
  now ignored, as with one token. With `ANTHROPIC_BASE_URL`, Bedrock, Vertex or
  Foundry, failover is still refused.
- **`hubzoid stations doctor` asks Claude Code about its login only when a
  station uses it.**
- **The sandbox image has a `python` command.** It is rebuilt on the next
  `hubzoid sandbox profiles prepare`.
- **Doctor accepts the bridge key `hubzoid run` makes.** It used to reject the
  key in `state/bridge.key`. `BRIDGE_API_KEYS=dev` still fails, and a
  `hubzoid.yaml` deployment keeps its key in the deployment's state folder.
- **Doctor no longer warns "Nobody may use" before the first run in local
  mode.** It now says you are the owner.
- **The Claude sign-in checks ask `claude auth status`.** Diagnostics,
  `hubzoid doctor` and `hubzoid stations doctor` used to take a `~/.claude`
  folder, a `~/.claude.json` file or an installed `claude` as a login, which a
  logged-out machine can still have. The environment tokens each accepted
  before still count.
- **Connecting GitHub keeps the agent's `channels/github.yaml`.** A token
  connection used to overwrite it. The workflow, routes and rules are now kept.
- **Pause, resume, connect and configure keep your edits to a channel file.**
  They change only their own settings in the file as it is now. If the file is
  not valid, they stop and name it, except a pause, which still works and
  replaces the file so intake stops.

### Checked
- The real check call passed on a Claude login.
- The Software Factory's `safety/read-only-question` eval passed (judge 9/10) on
  an unconnected copy of the agent, using the new stand-ins.
- The real check with a fake inherited API key, in a clean environment, reports
  the plan login (`subscription team True`).
- The follow link `/settings#/me/work/<agent>/<item>` was checked in a browser.
- The sandbox base image was built from the new Dockerfile (Docker 29.8.2), and
  `python --version` reported Python 3.11.2.
- Work started from a chat showed its plan approval card in that chat. It was
  approved there, and the result came back to the same chat (Software Factory,
  local repository mode, Claude login).
- Not checked: Codex login detection against a real Codex login on a paid plan
  other than Plus.

### Known limits
- Connecting GitHub rewrites `channels/github.yaml` without its comments.

## [2.0.7]

Attachments have one path, every tool's schema is right on every runtime,
agents read and make Excel, PDF and Word files (#136), and Settings is reviewed
with shorter text that says "agent" (#138).

### Added
- **Agents read Excel and Word attachments.** `read_upload` returns each sheet's
  first 50 rows as comma-separated values (cell values, never formulas) and a
  Word document's text, headings and tables; `read_upload_full` returns all of
  it, and a PDF's text instead of its raw bytes. Office files that expand past
  100 MiB are refused. Uses the openpyxl and python-docx added by #136. Before,
  the agent got a binary preview and could not read them.
- **Agents make Excel, PDF and Word files** (#136): `make_excel` (typed sheets,
  text stays text), `make_pdf` and `make_word` (a Markdown subset, never reading
  disk or network). Files land in the chat's artifacts folder and download from
  the chat. Not offered over MCP. Adds openpyxl, reportlab and python-docx.
- **Codex install for the `hubzoid` plugin.** `codex plugin marketplace add
  hubzoid/hubzoid`, then `codex plugin add hubzoid@hubzoid`. The plugin gains a
  root `plugin.json` in the Agent Plugins format with the listing fields
  OpenAI's plugin directory reads. Claude Code still reads
  `.claude-plugin/plugin.json`.

### Fixed
- **Tools mark only real required arguments as required.** Built-in tools used
  a strict schema that listed optional arguments as required, so Claude, Codex
  and MCP clients refused a call that left them out. The first `read_upload` of
  a CSV failed this way. Every built-in tool is now made with `hubzoid.tool`
  (non-strict). Hub authors use `from hubzoid import tool` too. A hub tool made
  with `agents.function_tool` still loads, and `hubzoid doctor` names it.
- **Agents list on laptop screens.** Below a 1600px-wide window, the list ran
  off the right edge and Settings scrolled sideways, hiding Status and Chat.
  Its columns now follow the list's own width: all of them from about 1360px,
  without Spend and Last used below that, and one card per agent on a phone.
- **An agent's header on a phone.** The name and description were squeezed to
  one word a line beside View activity and Open chat; the buttons now wrap below.

### Changed
- **Attachments have one path** (`proposals/2026-11-02-attachments-one-path.md`).
  Every surface uploads a file once to `POST /api/chat/files` (channels: the
  bridge's internal `POST /v1/files` with the bridge key), or calls
  `hubzoid.attachments.save` in process, then names the file id in the message.
  The file is stored once and appears in the chat's folder as a hard link. The
  web app, the API, embedded chat, Slack, Telegram, WhatsApp and `hubzoid test -f`
  all work this way. Embedded chat accepts files (AG-UI `binary` parts with the
  file id). Every prompt is built from the stored message parts, and images go
  to the runtime as a list: nothing is read back out of the prompt text.
  `HUBZOID_VISION` still turns image sending off. Backups archive a chat's
  linked attachment as a plain file, and a forked chat keeps its attachments.
- **Connectors are added from the browser by default.** An agent's
  Connectors tab shows Add connector, Edit, Stop offering and Delete to
  organization administrators with in-app editing off. Before, they appeared
  only with `in_app_editing: true`, so one deployment had the button and
  another did not. A connector's On switch also works there now; it answered
  that in-app editing was off. Files that come from an image are still never
  written.
- **Settings: an agent's Access rows.** A person's name, and anywhere on the
  row, opens their access to this agent; the separate Edit access button is
  gone. The name used to open their page in People, which a laptop (sign-in
  off) does not have. In the access drawer the person's name and View profile
  open their profile: their page in People for organization administrators
  with sign-in on, or your own Account when it is you (on a laptop, the local
  owner).
- **Settings: less space before the content.** Under an agent's tabs the line
  that describes the tab sits beside its buttons and the list starts right
  below it. The Connectors tab no longer repeats its own name as a heading.
- **Settings: the audit log reads as sentences.** Health checks and support
  bundles ("admin ran health checks for Starter Hub", "Health checks … finished"),
  card settings and the parity ledger have their own sentences. An event without
  one shows its name in words, never a report id or its JSON summary; those stay
  in the event's details.
- **Settings: company sign-in not installed.** The Sign-in tab says so in a
  sentence with a link to the setup steps, instead of a `pip install` command.
- **Settings: Organization.** Its four tabs keep one width. Chat defaults says
  "Set in `hubzoid.yaml`" with the how-to behind the ?, like Brand and
  Advanced; Brand says "Default brand" when none is set; Health drops its
  description line.
- **Settings: an agent's Setup shows labels, not keys.** "Mode" and "Company"
  instead of `DESK_MODE` and `DESK_COMPANY`, choices such as "Sample" in
  capitals, and check results as OK, Warning or Failed. Hover a label for the
  setting's name. A setting's source shows only when the server's environment
  sets it. `settings.yaml` takes an optional `label` (2.0.7 and later); without
  one the name reads as words, without the first word most of the agent's
  settings share.
- **Settings: an agent with no evals.** The Evals tab says so in one sentence
  with a link, instead of a sample case file and command-line steps.
- **Settings: Health.** Reports show the agent's name instead of its folder,
  "Finished" instead of `completed`, and times like "5 days ago" with the full
  time on hover. A report is titled by what it checked instead of its id, and
  check results read OK, Warning or Failed.
- **Settings: shorter text, no file names or commands on the page.** Ledes,
  empty states and notices say what something is in a few words. File names
  and `hubzoid` commands moved behind each page's ?, or into a hover on the
  line they explain (a workflow's "Off.", "Paused."). Advanced drops its
  "See it with" column. Instructions and channel files still show their paths.
- **Settings: the Agents list.** Under each name is the agent's description
  instead of its folder name (still searchable, and on hover). "In its folder"
  is now "Built with", and knowledge counts read as documents.
- **"Agent" instead of "hub" in Settings and chat.** "Across 4 agents", "Using
  this agent" in the access drawer, "Actions in other systems", "Changes to
  review", a card's "Review" and "Open in Settings" links, secrets "Set in the
  agent's .env", and a turned-off capability reads "Turned off for this agent".
  The MCP sign-in page says "Access needed". The CLI, docs, files and URLs keep
  "hub".
- **Shorter read-only notice.** "You can't change this agent's files here."
  plus where to change them, instead of two longer sentences.

### Removed
- Base64 data URLs in `/v1/chat/completions` messages (refused with how to
  upload), chunked resumable uploads (`/api/chat/files/uploads`, now 410),
  `POST /api/conversations/{id}/files` (410), the bridge's `/uploads/{chat}/{name}`
  route (410) and the S3 storage adapter. Files an older release stored in S3
  answer 503 one by one and `hubzoid doctor` lists them; the hub keeps running.
  Existing file ids, references and chat folders are unchanged.

## [2.0.6]

2.0.5 was tagged but never published: its release checks found the restart
race fixed here. 2.0.6 is 2.0.5 plus this fix and the Claude Code plugin
changes below.

### Fixed
- A stop or restart waits for a reply that is finished and still saving its
  end. A reply caught at that moment was recorded as interrupted after the
  restart: its queued follow-ups were held back, and a channel thread got an
  error instead of the answer. `hubzoid restart` now also counts such a reply
  as busy before it stops the process.

### Changed
- **Claude Code plugin `hubzoid`.** The plugin lives in its own folder,
  `plugins/hubzoid`, with a manifest, README, license and a copy of the builder
  skill, so installing it copies a few files instead of the whole repository.
  Install it with `/plugin install hubzoid --marketplace hubzoid/hubzoid`. The
  builder skill inside is `build-hub` (`/hubzoid:build-hub`). It was briefly
  named `hubzoid-builder`, and the marketplace maps that name to `hubzoid`, so
  existing installs move over. The README lists what is sent to the model, what
  is stored locally and what reaches a connector or observability endpoint only
  when you set one up. The manifest sets the icon, documentation and support
  links for Anthropic's directory. The quickstart and `skills/README.md`
  mention it.
- **Builder skill.** New connections start read-only, with writes behind an
  approval or saved as drafts until the person says otherwise. Knowledge files
  name who owns each source and when it goes stale. Evals also cover a request
  the agent should refuse and one its material cannot answer.
  It handles an existing hub without starting over, keeps the business rules a
  document states while ignoring text addressed to the assistant, installs the
  latest release unless a version is named, and uses token and turn limits with
  a Codex sign-in, which a dollar limit refuses.

### Removed
- **`plugins/claude/hubzoid`.** The local template that only held an MCP
  connection. Connect an assistant with `claude mcp add`, as in
  `docs/mcp-oauth-claude.md`.

## [2.0.5]

Package metadata and docs for agents and directories. No runtime changes.

### Changed
- **Package metadata.** The PyPI summary now matches the description on
  GitHub and hubzoid.com. The license is declared as the SPDX expression
  `Apache-2.0`, so PyPI shows the license name instead of the full license
  text. The project homepage is hubzoid.com, with a Documentation link to
  hubzoid.com/docs. `LICENSING.md` records that releases up to 0.9.x were MIT.
- **Docs for coding agents.** `llms.txt` indexes the published docs, `context7.json`
  tells Context7 what to index, and `.devin/wiki.json` outlines DeepWiki's pages.
- **Claude Code plugin marketplace.** The repository offers one plugin,
  `hubzoid-builder`, which loads the builder skill:
  `/plugin install hubzoid-builder --marketplace hubzoid/hubzoid`.

## [2.0.4]

### Changed
- **GitZoid is now the Engineering Desk.** `hubzoid init` lists it under its
  new name and prints `git clone https://github.com/hubzoid/engineering-desk-hub
  engineering-desk`. `hubzoid init --template gitzoid` names the new repo. The
  old `gitzoid-hub` address still redirects.
- **Settings: one table style.** In every table and row list, a row that
  opens something is the whole click target and its name turns orange on
  hover, as on Agents and People.
- **People.** A Role column (Administrator or User), and a person's details
  in three sections: Account, Sign-in (buttons only; Reset two-step sign-in
  shows only when it is on) and Access by agent.
- **Add user from an agent's Access tab** uses one field: type an email (a new
  one creates the account) or search by name. A new account gets a one-time
  sign-in link, as from People; the manager no longer sets its password.
  Capabilities not set up in the agent sit behind one line, chat features have
  their own heading, and the review is shorter.
- **Account → What you can use** lists your agents, each opening a chat, and
  the chat features on for you, in one line.
- **Agents** open on Access. Instructions moved under Configuration and shows
  only while in-app editing is on.
- **Workflow permissions** is a table, one row per workflow. Workflow names
  keep their usual spelling ("PR sweep", "GitHub events").
- **My schedules → Reports you can run** is a table; Run in chat opens the
  agent with the request typed in.

### Fixed
- In a deployment of several agents, an agent's Instructions showed the
  first agent's files, so an edit there could change the wrong agent.
- What you can use showed another agent's capabilities as raw ids
  (`desk_bindings`): labels came from the first agent's catalog.
- A deadline or Stop that fell while a model call's budget hold was being
  written left the hold open, counting against the limit until it expired.
  The hold is now settled whichever side finishes last.

## [2.0.3]

2.0.2 was tagged but never published: its release checks found the races
fixed here. 2.0.3 is 2.0.2 plus these changes.

### Changed
- **Hub templates moved out of the package.** `hubzoid init` writes a small
  starter (every folder Hubzoid reads, three house rules and one check).
  Complete agents are hubs in their own repos: Software Factory, Order &
  Invoice Desk, Customer Desk and GitZoid. `hubzoid init --template <name>`
  stops with exit code 2, says where that template went, and creates nothing.
  Hubs already made from a template keep working. `demo-hub/` is gone and
  `docker/docker-compose.yml` needs `HUB_PATH`. See
  [templates moved out of the package](docs/UPGRADING.md#templates-moved-out-of-the-package).

### Fixed
- A turn cut off by a workflow deadline or Stop settles its budget hold. The
  hold stayed open, counting against the limit, until it expired.
- A fast reply always ends with its `finish` event. A client that joined while
  the reply's end was being saved got the end of the stream without it.
- A reply whose writer lost its branch lease ends as interrupted, with its
  queue parked, instead of as stopped by a person.
- `hubzoid eval run` works on Windows. Saving results no longer stops with
  `PermissionError: [Errno 13]` on `.hubzoid\evals`, and results with text
  outside the Windows code page (Tamil, Hindi, emoji) are written and read
  as UTF-8.
- Stopping or restarting a hub under `hubzoid run` on Windows ends its process
  tree instead of failing on a POSIX-only signal.
- A hub made with `hubzoid init` on Windows starts. Its `.env` was written in
  the Windows code page and could not be read back as UTF-8.
- Release checks: tests that waited out timeouts or skipped fast tests on pull
  requests, and CLI output that differed between CI and a laptop.
- Windows CI also installs the built wheel into a fresh environment on Python
  3.11 and 3.12, runs `hubzoid init` and `hubzoid eval run` without UTF-8 mode,
  and runs the eval tests. Releases wait for it.

## [2.0.2]

Stability and the fixes found testing 2.0.1 end to end with three teams' hubs.
See [upgrading to 2.0.2](docs/UPGRADING.md#upgrading-to-202).

### Changed
- **Changing agent files from the browser is Beta and off by default.**
  Proposing and approving hub changes, the agent's `remember` and
  `propose_hub_change` tools, and saving connectors, channels, settings,
  approval rules and budgets in Settings answer that it is off; people still
  read everything there. `in_app_editing: true` in `hubzoid.yaml` turns it on,
  marked Beta. Files that come from an image are never written.
- **Settings in two groups.** Personal: Account, Connected accounts, Sources,
  Memory, My schedules (repeating requests, then reports). Manage: Agents,
  Activity (runs and the audit log), Team schedules, People, Usage and
  Organization (chat defaults, brand, sign-in, health, advanced). An agent has
  Instructions, Access, Connectors, Workflows, Work (only when it has work
  items, incoming messages or sandboxes), Evals, Feedback and Configuration.
  My work moved to the Inbox. Old addresses open the new place. On a laptop
  (sign-in off) there are no People or Sign-in pages.
- The Workflows tab reads in plain words: the workflow's name and purpose, one
  status line ("Off. Turn it on with `enabled: true` in
  `schedule/monday-reorder.md`"), "Runs as you (the local owner)", and the run
  command in a menu.
- No warning colour on empty pages or explanations, no internal product names
  (Console, Open WebUI, LibreChat), and a page under a tab no longer repeats
  its own title.
- `codex-local` works with Codex CLI 0.163.0 as well as 0.147.0, after an
  isolation review that turns 0.163's new features off on every request.
  `HUBZOID_CODEX_BIN` names another binary.
- The API reference (`/docs`, `/openapi.json`) is **Hubzoid API** with the real
  version and lists only the public API, with personal-key sign-in. New guide:
  [docs/api.md](docs/api.md).
- Schedules made in chat use the person's time zone setting, then the
  deployment's, then the zone their browser sends, then UTC (not UTC straight
  away). A repeated request's answer chat is titled with the schedule's name
  and the time in its zone.
- The chat's model picker shows only the agent's own model unless the
  deployment lists models under `chat.models.catalog`. Claude agents offered
  Sonnet, Opus and Haiku to everyone without being asked.
- `typer` from 0.26.8, so docling (2.60 and later) installs alongside.
- Top help says "One brain for your internal agents." and leaves out the
  maintainers' `parity` command.

### Added
- `hubzoid audit --json` ([#58](https://github.com/hubzoid/hubzoid/issues/58)).
- Chat inside your own app ([docs/embedding.md](docs/embedding.md)). Register an
  app under `apps:` in `hubzoid.yaml` (client id and secret, limited to a set of
  agents and tools). Your server gives the signed-in person a short pass (a JWT
  signed with the client secret), or Hubzoid checks your app's own JWTs. The chat
  talks AG-UI at `/api/agui`, so assistant-ui and CopilotKit work with their own
  packages; approvals are AG-UI interrupts, and each person can list, reopen and
  rejoin their chats. No Hubzoid account is created for them. Tools named in
  `token_to` receive the person's own app token: a hub tool through
  `hubzoid.embed.app_token()`, or the app's MCP server added as a connector.
  `hubzoid embed secret` prints the `hubzoid.yaml` entry and the app server's
  settings; `hubzoid embed list|pass` check and try it. A working example with
  its own orders API and MCP server is in `examples/embed-agui`, and the
  `hubzoid-embed` skill (`skills/embed/`) walks Claude Code or Codex through it.

### Fixed
- Commands run in a deployment folder (`hubzoid admin list`, `backup`, `audit`,
  `embed`, …) no longer crash: one hub means that hub, otherwise they ask which.
  They also use the deployment's `public_url` and sign-in settings.
- `hubzoid run` no longer stops when port 8000 is taken: bridge ports skip busy
  ones. The ready line says whether sign-in is on, the inbound server says its
  port, and retired-setting warnings show once per hub.
- Work items on a hub whose folder name has capitals run (they were queued
  where no worker listened, including ones already waiting).
- Scheduled workflows on a machine where schedules are off: the start warns,
  catch-up no longer runs missed jobs, and Settings says schedules are off
  instead of a next run. "Next next week" and raw cron (`0 7 1 * *`) read as
  words.
- `hubzoid test --json` prints only JSON ([#58](https://github.com/hubzoid/hubzoid/issues/58)).
- API keys get the answer text only (no tool activity or thinking), and every
  chunk of a streamed answer carries the same id and time.
- A long duplicate upload name fits the 120-character limit
  ([#6](https://github.com/hubzoid/hubzoid/issues/6)).
- A channel whose id has a hyphen (`slack-main`) can be granted in Settings.
- A blocked person is told their account is blocked when sign-in opens.
- Sign-in links printed by the CLI use the deployment's address and port.
- The approval decision shows on its card, not also as a chat bubble; one
  progress indicator while a tool runs; suggestion chips wrap and hand the
  cursor to the message box.
- Person drawer labels, wide tables and the People list on a phone fit; the
  Inbox says which agent it could not check; an empty key name says "Give the
  key a name."; Health counts read as words.
- `hubzoid secrets set --ref secret:channel/<hub>/<channel>/<name>` fills a
  channel's secret (there was no working way), and channel errors name the
  real command.
- A person without a channel's grant is told an administrator gives them
  "Start work from" that channel in Settings. `hubzoid channels doctor` reads
  the hub's and deployment's settings instead of the shell's, and warns when
  nobody holds the channel's grant.
- After GitHub's App setup the browser returns to the agent's channel in
  Settings (it answered Not Found); the setup pages look like Hubzoid and the
  link lasts an hour.
- Markdown artifacts, such as a plan to approve, read as documents; the plan
  approval card has a View plan button.
- With browser editing off, Settings shows settings, connectors, channels and
  budgets read-only with where to change them, instead of forms that refuse on
  save. The Secrets tab no longer offers to store keys that belong in `.env`.
- Workflow permissions for an agent its administrator doesn't chat with show
  that agent's policy, and review links open the agent's Changes tab.
- A sandbox profile may set `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`,
  `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` (they were refused as
  credentials), so a coding agent can commit.
- The message box is empty after sending a first message with an attachment;
  it used to keep the text, ready to send twice ([#120](https://github.com/hubzoid/hubzoid/issues/120)).
- Account shows no password form to someone who signs in with Google or a
  company sign-in.
- Docs: MCP does not offer `remember` ([#56](https://github.com/hubzoid/hubzoid/issues/56)); five settings no doc
  named are documented ([#45](https://github.com/hubzoid/hubzoid/issues/45)); Inbox and Settings replace "Waiting for
  you" and "the Console".

## [2.0.1]

The first published 2.0 release: 2.0.0 was tagged, but its release checks
failed, so it was never published to PyPI or as an image. Everything in 2.0.0
below is in 2.0.1.

### Fixed
- Two scheduled runs starting together on a new local hub no longer refuse
  each other: setting up the local owner's access happens one run at a time.

### Changed
- Release checks run the live gateway and concurrent-workflow tests on their
  own, outside the parallel shards, and once more if one fails.

## [2.0.0]

One chat interface, the Hubzoid web app, with Settings in the same app. See
[the 2.0 release notes](docs/release-notes/2.0.md) and
[Upgrading to 2.0](docs/UPGRADING.md#upgrading-to-20-open-webui-removed).

### Removed (Hubzoid 2.0)
- Open WebUI. There is no `hubzoid[openwebui]` extra, `HUBZOID_UI` switch,
  Open WebUI image build, account sync or model-visibility mirror. Deployments
  that still need Open WebUI stay on 1.x (`pip install "hubzoid<2"`).
- The standalone Admin Console shell. Its screens are sections of the web
  app's Settings; `/portal/` sends old links and bookmarks to the same section.
- `hubzoid access sync`, the Console's `/sync` and `/chat-access` routes, and
  Open WebUI API keys on the management API.

### Changed
- Settings → Agents: an agent opens on Access (its Overview tab is gone; old
  `/overview` links land on Access). The Settings nav uses one type size, the
  accent orange marks the current item, tab and filters, and informational
  messages and tags use the accent instead of blue in the built-in palettes.
- Connectors can be added, edited, tested, switched, offered and removed in
  Settings → Agents → Connectors again. Settings writes the same
  `connectors/<id>.yaml` files operators edit by hand (locked, atomic, refusing
  stale or concurrent edits) and keeps secrets entered there in the deployment
  `.env` as `env:` references. A stored client secret or key is never sent to a
  changed server. See [docs/mcp.md](docs/mcp.md#settings-and-files-use-the-same-definitions).
- Open WebUI settings are named, never ignored. `WEBUI_AUTH`, `WEBUI_URL`,
  `WEBUI_ADMIN_EMAIL`/`_PASSWORD`, `HUBZOID_GATEWAY_ADMIN_EMAIL`/`_PASSWORD`,
  `HUBZOID_UI` other than `hubzoid` and a deployment recorded in Open WebUI
  mode stop `hubzoid run`, `hubzoid gateway`, a separately started bridge and
  `hubzoid admin`, with the rename to make. Other Open WebUI settings are
  warnings at start and in `hubzoid doctor`. See docs/UPGRADING.md.
- Settings gains **Advanced** and **Compatibility** tabs under Workspace
  settings (the Console's admin settings and parity ledger, which had no link).
- Links that agents and notices send (access confirmations, workflow alerts,
  schedules, connections) point at Settings directly.
- The Open WebUI database reader moved to `hubzoid/migration/openwebui/`
  (read-only, for `hubzoid migrate openwebui` and `hubzoid migrate readiness`).
  `hubzoid/owui_mcp.py` is now `hubzoid/personal_mcp.py`.
- Failure alerts are off by default. With no destination configured (no
  `alerts:`, `alert_to`, `on_failure` or `HUBZOID_ALERT_URL`), nothing is
  recorded or sent. Before, each alert was recorded as undeliverable and
  retried five times with warnings. Failed runs still show in the Console.
- GitZoid emails use GitZoid's own layout again (chip, title matching the
  subject, stats bar, summary box, grouped security cards, one link to the page).
  The security watch skips lockfiles in test, sample, fixture and example
  folders; the deep audit skips large minified and generated files. Both take
  `exclude_paths` globs.
- GitZoid's pull request comments keep the verdict and merge-risk header and
  use GitZoid's own layout below it (summary, `_high_` finding rows, collapsed
  suggestions, resolved findings and run details). A confirmed finding can carry a one-line
  committable suggestion; a package's advisories are one finding with the
  upgrade as the suggestion. Analyzer notes no longer mark a review as partial.
- GitZoid reads up to 200,000 characters of a pull request's diff (was 60,000),
  code first, then other files, tests, docs and lockfiles. Large build output
  and minified or generated files are skipped (secret checks still read
  them) and listed under run details.

### Fixed
- `hubzoid doctor` no longer creates the operational database (building the
  feedback tool read the chat defaults through a service that opened it).
- Stopping `hubzoid gateway` while its bridges start stops them too; before,
  bridges launched during the start were left running.
- In local mode, every hub sharing one operational store gives the local owner
  access, so a second hub's scheduled runs are no longer refused.
- The Usage meters no longer restyle the chat's message action bar (they shared
  a class name).
- A message sent from the new-chat page no longer comes back as the draft of
  the next new chat in that tab.
- `hubzoid run` with several hubs from `hubzoid init` starts: a hub that sets
  no `BRIDGE_PORT` gets the next free port instead of every hub claiming 8000.
- An unknown or not-permitted Settings address opened an empty pane; it now
  opens the first section (a person's own Schedules for the team's schedules).
- Shared snapshots and their copies no longer carry signed download links; the
  old create-link route is removed; a deleted or blocked person's links stop.
- `hubzoid migrate openwebui --rehearse` copies a whole gateway. `--apply`
  creates the configured owner when needed, imports the sign-in-off account
  blocked, and the dry run counts people who would have no agent access.
- Tool overflow files stay internal instead of opening as documents.
- Agent instructions shows flat `skills/<name>.md` skills; publishing commits
  under the hub write lock.
- `hubzoid --version` prints the installed version.
- GitZoid's deep audit no longer re-alerts a finding the model words
  differently. An open finding of the same kind in the same function (or
  within 20 lines outside one) is the same finding, and the audit is shown
  the open findings to repeat. Audit progress kept across commits now re-reads
  any window whose content changed. A second pass (`audit.verify`, on by default) tries to refute each
  finding before anyone is alerted. The audit instructions name what is not
  a finding on its own (public docs and health routes, public frontend keys,
  test and sample code).
- Hubzoid declares its `Markdown` dependency. 1.3.2 imported it for formatted
  email without declaring it, so Markdown emails failed with
  `No module named 'markdown'` unless the Open WebUI extra was installed.
- GitZoid's deep audit no longer starts over whenever the default branch moves,
  so it finishes on busy repositories, and an audit still in progress is no
  longer emailed as a check that could not run.

### Added
- `display_name:` in `AGENTS.md` sets the agent's name as people see it.
- Workflow email can send its own layout with `body_format="html"`. Hubzoid keeps
  only email-safe tags, inline styles and HTTP(S) or mailto links, removes
  scripts, styles, forms and images, derives the plain-text part, and adds report
  links and the list footer after the layout. A list email shows at most 5,000
  characters of text. See [Artifacts and email](docs/reports-and-email.md#email).
- `alerts: {to: []}` (or `alert_to=[]`) turns failure alerts off: nothing is
  recorded or sent, and `HUBZOID_ALERT_URL` is not used for that hub.

## [1.3.2]

### Added
- Optional secondary and tertiary Claude OAuth credentials for `claude-local`.
  Confirmed usage limits or authentication rejection select the next credential
  without changing the model or Hub permissions. Shared cooldowns prevent every
  bridge from retrying an exhausted credential; one request probes it after reset.
  Turns that have started producing content or invoking tools are never replayed.
  See [configuration and limits](docs/DEPLOYING.md#claude-credential-failover).

### Changed
- GitZoid restores grouped PR findings, collapsed resolved items, green-and-ink
  reports with highlights and actions first, and formatted email summaries.
  Reviewed-commit details, coverage warnings and evidence remain visible.
  Workflows can opt into safe Markdown email with `body_format="markdown"`;
  plain-text fallback, recipient checks and delivery limits remain in place.
- Native chat and Open WebUI are permanently supported with equal release-testing
  requirements. Native remains the default; Open WebUI remains an optional install.

### Fixed
- Native Windows SQLite startup no longer imports the unavailable `fcntl`
  module. Migration, workflow-owner, schedule, eval, inbound and checkout locks
  use the same portable file-lock helper; PostgreSQL advisory locks are unchanged.
- Windows child-process cleanup no longer assumes `SIGKILL` or `killpg` exists.
  Hub, gateway, Codex and timed-out scheduled commands use Windows tree cleanup.

## [1.3.1]

1.3.0 will not be released; 1.3.1 is the first release of this functionality.

Reports people run and schedule from chat, with live links. Existing Hub folders
need no new required fields; read [Upgrading to 1.3](docs/UPGRADING.md#upgrading-to-13-workflows-from-chat)
for backup and restart instructions.

### Added
- **GitZoid sample.** `hubzoid init my-gitzoid --template gitzoid` starts with
  fictional pull requests in preview mode. Connect selected repositories for
  PR reviews, saved rules, security checks and engineering reports. Setup checks
  explain access, queued PRs and limits; GitHub publishing is an explicit choice.
  See the [GitZoid guide](hubzoid/templates/gitzoid/README.md) for prerequisites,
  account permissions, costs and upgrading an existing Hub.
- **Inputs.** `@workflow(inputs=Model)` takes typed inputs, read as
  `hub.input`. The Console's Run now shows a form for them, and
  `hubzoid schedule run <hub> <name> --input key=value` takes them.
- **Run for me.** `as_tool=True` offers a workflow as a chat and MCP tool that
  runs as the person asking, with their access. Each one is a capability in
  the Console (**Run <report>**). A run that returns `{"answer": "..."}` shows
  it in chat. `max_input_kb` takes larger inputs, such as a diff.
- **Personal schedules.** `schedulable=True` lets people with **Schedule
  reports for themselves** save their own schedule from chat, after a yes. It
  runs as them and pauses with a reason after repeated failures or when access
  or inputs change. Email about it is off unless `notify_by_email: true`. They list,
  pause, resume, run, change and stop it in chat or on the Console's
  **Schedules & reports** page, with each schedule's latest runs. Admins also
  see everyone's, with the 30-day model cost, and can pause or stop them.
- **My workspace, one portal for everyone.** `/portal/` is the same Console
  for every signed-in person, showing what their access allows: someone who
  isn't an admin gets **My workspace** with their Schedules & reports,
  Connections and Agents. Admins find their own Schedules and Connections under
  **You** in the Console. Open WebUI's sidebar gets one Hubzoid link for each
  person ("Admin Console" or "My workspace"); the web app's account menu has
  "My workspace". In Open WebUI
  mode, `/portal/connections` opens the portal's Connections tab instead of a
  page of its own.
- **Live reports.** `publish_artifact(key=...)` keeps one link per report that
  always shows the newest copy: the agent's for team runs, each person's own
  for theirs. Unchanged content and sharing (same file or `digest=`) store nothing. The
  page shows when it updates next, offers the newer copy, and has **Update
  now** for people who can run it. A page a scheduled run stops publishing
  says "No longer updating". `series_keep` in `workflows/settings.yaml` limits
  copies.
- **Company links.** `audience="domain"` and the viewer's **Share** give a
  report a link anyone at `HUBZOID_SHARE_DOMAINS` can open after company
  sign-in, as a reader-only account with no agent access. Needs **Share
  reports with the company domain**. The Console lists live reports and copies,
  replaces or turns off their company links.
- **Email lists.** `hub.send_email(..., email_list="leads")` emails each
  address of a list declared in `workflows/settings.yaml`, from team runs.
- **Runs show how they started:** trigger, who started them and their inputs.
- `verify: github` for named webhooks checks GitHub's `X-Hub-Signature-256`.
- `hubzoid.workflows.testing.run_local` runs a workflow once without the
  engine, capturing what it would publish and email.
- `catch_up=True` runs a declared schedule once after downtime.

### Changed
- `/portal/latest/<agent>/<key>` serves the page itself (it redirected to a
  fixed copy) and shows only the agent's own copies, never a person's.
- The `run_workflow` chat tool takes inputs.

### Fixed
- GitZoid's default analyzers ignore PR-controlled scanner configuration,
  fingerprint ignores and inline suppression markers while still scanning dotfiles.
  Custom analyzer commands require explicit operator opt-in and remain unsandboxed.
- Oversized audit lines no longer block later files; skipped content remains
  visibly unaudited across repeated runs.
- A person's recent report requests stay visible on busy hubs: history is
  filtered by account before the 50-run limit, then merged across workflows.
- First-run reports can be opened by the local quickstart owner before an
  account row exists; enabling sign-in or blocking that owner revokes the exception.
- Unchanged live-report polling returns an empty HTTP 304 response, avoiding
  repeated server errors from a JSON body.
- Unchanged reports get a new copy when their audience or named readers change;
  the latest link follows the new policy. Historical copies retain their access.
- Confirm-only calls work with required workflow inputs and use the saved inputs.
  Confirmations are bound to the original account, chat and workflow. Chat tools
  can recover pending codes from earlier turns, so a clear yes does not cause
  another confirmation request when tool outputs are absent from chat history.
- Run for me returns ordinary artifact links as well as keyed report links.
- Run history checks the recorded account ID, so a replacement account with the
  same email cannot read the earlier account's results.
- Failed schedule dispatch counts toward automatic pausing. A persisted handoff
  retries the same run ID after a restart. Finishing an in-flight run cannot
  reactivate the report of a stopped schedule or lift an administrator's pause.
- Concurrent publishers cannot assign one report key to different workflows.
- The personal workspace refreshes visible work, supports keyboard and phone
  controls, lists permitted reports and recent personal results, and lets owners
  edit saved inputs and timing. Failed work offers a run reference and recovery.
- Watchtower includes a model-free Service snapshot report with an explicit
  saved-rule correction and personal scheduling walkthrough.
- Invalid non-finite MCP timeout settings fall back to the default.
- Test timeouts remain failures; they are no longer rewritten as skips.
- MCP tool calls timed out after 5 seconds on the OpenAI Agents SDK and Codex
  runtimes (the SDK's default), for stdio servers and Console connectors
  always. They now get 30 seconds, `HUBZOID_MCP_TIMEOUT` changes it, and a
  server's own `client_session_timeout_seconds` still wins. On Claude an
  explicit `HUBZOID_MCP_TIMEOUT` becomes the CLI's `MCP_TOOL_TIMEOUT`.
- Schedules with a fixed time ran an hour off on the day daylight saving time
  changed in the workflow's time zone.
- In the engine, `hub.call_llm` raised DBOS's retries error instead of
  `ModelOutputError`, and a run that failed with `ModelOutputError`,
  `ArtifactError` or `EmailError` reported a `TypeError`.

## [1.2.3]

The agent cards in the Console open the agent with one click. Nothing to change
when upgrading.

### Console
- An agent's card is one link: click anywhere on it to open the agent at
  Access. Its buttons (Manage access, Runs & schedules, Activity) are gone.
- Hovering a card lightens its border, adds a soft shadow and turns the name
  and › orange; keyboard focus rings the card. Middle-click and "open in new
  tab" work, as for any link.
- The workflow tag opens Runs & schedules and the eval tag opens Evals, each
  with a ›. The eval tag still appears only for an agent with evals.
- A search with no match offers Clear search.

## [1.2.2]

Google Workspace joins the connector list, the connector screens are clearer,
and a gateway reached at more than one address accepts each of them for
connector sign-in. Upgrading: read
[Upgrading to 1.2.2](docs/UPGRADING.md#upgrading-to-122-a-gateway-at-more-than-one-address)
if people reach your gateway at more than one address.

### Connectors
- Gmail, Google Calendar, Drive, Docs and Sheets in **Add connector**, with
  read-only scopes and the servers' read-only tools filled in. Google's servers
  are a Developer Preview and need an OAuth client.
- Google is asked for offline access, so a Google connection renews itself
  instead of ending after an hour.
- Known servers show their logo in Add connector and in the list.
- The connector form is grouped into Server, Sign-in and Tools.
- **Test passed** / **Test failed**, and the tools note is a quiet line.
- **Delete connector** replaces "Remove from every agent".
- A refused registration names the redirect URI, so it can be allowed at the
  provider.
- Open WebUI's External Tool Servers section is hidden when Open WebUI is in
  English; saving there was already refused in any language.

### Fixed
- Behind a gateway reached at more than one address, every agent accepts each
  address the deployment names, including another hub's `HUBZOID_PUBLIC_URL`.
  A connector sign-in started on another address came back to the first
  hub's address instead, and a provider that knew only the address people use
  refused it. The gateway recorded its addresses, but agents started
  separately (`--no-bridges`) never read them.
- The units `hubzoid inbound systemd` and `hubzoid slack systemd` print also
  allow a shared database named only in the hub's `.env`, or by a relative or
  driver-qualified SQLite address. A deployment record they can't read stops
  the command with the reason.
- The WhatsApp service's check at start covers the database file and its
  migration lock, not only their folder.

## [1.2.1]

Connection links in WhatsApp work behind a gateway. Upgrading: read
[Upgrading to 1.2.1](docs/UPGRADING.md#upgrading-to-121-whatsapp-and-slack-services-in-a-gateway)
if a WhatsApp, Telegram or Slack service runs from a unit Hubzoid printed.

### Fixed
- The units `hubzoid inbound systemd` and `hubzoid slack systemd` print may
  write the gateway's data folder as well as the hub folder. They could write
  only the hub folder, so behind a gateway the WhatsApp service could not use
  the shared database: since 1.2 turned connection links on, it failed every
  few seconds and sent no connection confirmation or YES continuation, and
  phone numbers recorded in the Console never identified a WhatsApp sender
  (only the hub's own roster did). The Slack unit had the same limit.
- A WhatsApp service that still can't write there logs one error at start,
  naming the fix, and runs without connection confirmations.
- A database already at the latest schema is used without taking the
  migration lock, so a process that may only read it can still use it.
- With nothing to send or clear, the WhatsApp outbox and an ordinary message
  only read the database; they wrote on every pass and every message.
- The WhatsApp guide said connection links are off by default. They have been
  on since 1.2.

## [1.2.0]

Every MCP connector is managed in the Console, in both UI modes, and the pages
people connect from are redesigned. Upgrading: read
[Upgrading to 1.2](docs/UPGRADING.md#upgrading-to-12-mcp-connectors-in-the-console)
first. Open WebUI's own MCP servers are no longer read, and connector tool
names change on OpenAI Agents and Codex.

### Connectors
- Organization administrators add, test and offer connectors in
  **Console → Agents → the agent → Connectors** in Open WebUI mode too.
  Hubzoid holds each person's connection and refreshes it.
- A new sign-in kind, **Shared key**: one company key, sent as a header, stored
  encrypted and never shown again. Nobody connects; the agents that offer it
  use it for the people granted **Use …**.
- **Add connector** opens on a searchable list of 16 popular remote MCP
  servers, each labelled by how people sign in (Each person signs in, Needs an
  OAuth app, No sign-in), or a custom server.
- **Test** lists the server's tools and marks which reach agents. Allowed tools
  are picked from that list (**Load from server**).
- The hub folder's `connectors/.mcp.json` is listed read-only under the
  connectors: names and missing settings, never values.
- Connector tools are named `mcp__my_<id>__<tool>` on every runtime, as Claude
  already named them. A name with characters OpenAI refuses ends in a short
  hash, so two tools never share a name.
- `connect_account` is on by default. Called with no app, it lists what the
  person can connect.

### Connection pages
- The link, done and Your connections pages use Hubzoid's design, in light and
  dark and on phones.
- The link page shows the account and the server before anything happens, with
  the details behind a **?**. The done, failed, cancelled and expired pages lead
  **Back to chat**, to the conversation the link came from.
- **Your connections** (`/portal/connections` in Open WebUI mode) lists each app
  with its status, the agents that use it and since when. Disconnect asks first,
  and the note after a connect or disconnect comes from the person's records,
  never from the address alone. In the web app, Settings → Connections names the
  agents too, and an app someone lost access to can still be disconnected.
- In Open WebUI mode a connection belongs to the verified Open WebUI account, not
  only to the email, and each chat turn carries that account.

### Open WebUI mode
- `OWUI_NATIVE_MCP` is ignored and logged once at start. The edge refuses Open
  WebUI tool-server changes and config imports that carry tool servers, and
  points to the Console.

### Console and chat
- Add user with an email that already exists is no longer a dead end, with a
  next step that fits the viewer's role.
- A person opens from an agent's Access tab; the Access drawer's results lead
  back to the person; a blocked person is reactivated from their details.
- When signed out, one **Sign in** button that returns to the page.
- Agent administrators see **Admin Console** in the chat. The "No agents yet"
  state is shorter and offers **Try again**.
- The Console keeps its navigation visible while the content scrolls, and its
  light-theme alerts use the Studio status colours.

### Fixed
- A Shared key connector moved to a new URL needs its key again: the stored key
  is never sent to a new address.
- The people connect API refuses Shared key connectors (nothing to connect).
- Listing a server's tools never reads an unbounded reply and always closes the
  MCP session.
- Every successful sign-up counts against the per-address limit (they were
  refunded, so one address could create accounts without bound).
- Workflow alerts on SQLite recognize scheduled runs and deliver their alerts.

## [1.1.1]

The first published Hubzoid 1.1 release. 1.1.0 was tagged but never published:
its release checks stopped when a test shut down the CI machine. 1.1.1 has
everything listed under 1.1.0 below; read that section and
[docs/release-notes/1.1.0.md](docs/release-notes/1.1.0.md) before upgrading.

### Fixed
- Stopping child services only ever signals a real child's own process group.
  A child without a real process id could make `os.killpg(1)` signal every
  process of the user (`kill(-1)`). Running Hubzoid was not affected, only
  tests with stand-in processes.
- The test suite refuses `os.kill(-1)` and `os.killpg(0 or 1)` with a clear
  failure, and the gateway lifecycle test follows the current gateway.

### CI
- Pull requests and pushes to `main` run the fast tests on two machines in a
  few minutes. A release runs its tests on two machines, the Console journeys,
  packaging and both images side by side, and publishes when all pass.
- Tests that took 5 s or more (`.test_durations`) are marked `heavy` and left
  out of CI; run them with `pytest -m heavy`.
- A test still running after two minutes is reported as skipped instead of
  holding up the run; a failing assertion still fails.
- Workflow tests waiting for a run to finish also stop on `CANCELLED`, which
  saves a minute.

## [1.1.0]

Hubzoid 1.1 adds the Hubzoid web app as the default chat UI. Open WebUI stays a
supported chat UI (Open WebUI mode), and every agent's access is managed in the
Console in both. Upgrading from 1.0.x: read [docs/UPGRADING.md](docs/UPGRADING.md) first. The
[release notes](docs/release-notes/1.1.0.md) summarize the release, its
upgrade requirements and its known limits.

### Web app
- `hubzoid run` and `hubzoid gateway` serve the Hubzoid web app on the public
  port: chat at `/`, the Admin Console at `/portal/`, sign-in at `/auth`, one
  bundle and one sign-in for both. No Open WebUI process runs.
- Conversations with history, search, rename, archive and delete. Replies
  stream with their tool steps (running, done, failed, stopped) and
  reasoning, can be stopped, edited and resent, regenerated with branches and
  copied. Attachments by picker, drag and drop or paste, images previewed.
  Markdown with tables and highlighted code, and download chips for files the
  agent makes. Read-only share links for signed-in people of the deployment.
- An agent switcher in the chat header (the agent's name opens a searchable
  menu, recently used agents first) with suggestions from `AGENTS.md`, an account page (name,
  password, theme), a connections page, light and dark themes, a phone layout,
  keyboard access and screen reader announcements. Administrators reach the
  Console from the account menu.
- Branding from the hub's `branding/` folder: name, logo, favicon and an
  optional `custom.css`. The Hubzoid marks `hubzoid init` copies there count
  as no logo, so the app draws its own wordmark, readable in dark mode. A gateway uses its own branding and `--name`.

### Sign-in and accounts
- Hubzoid owns accounts in its operational store. Sign-in is off by default
  (local mode: the local owner `admin@localhost`, on loopback only).
  `HUBZOID_AUTH=true` turns it on. The 1.0 names `WEBUI_AUTH`, `WEBUI_URL`,
  `WEBUI_ADMIN_EMAIL` and `WEBUI_ADMIN_PASSWORD` still work.
- Passwords (Argon2id, 8 to 1024 characters), Google, Microsoft (Entra ID) and
  one standard OpenID Connect provider, with Open WebUI's variable names and
  callback paths. Authorization code flow with PKCE, state and nonce, and ID
  tokens checked against the provider's keys. Links to an existing account by
  email only for a verified email with `OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true`.
  `OAUTH_ALLOWED_DOMAINS` applies to every provider.
- Self sign-up (`ENABLE_SIGNUP`, `ENABLE_OAUTH_SIGNUP`) is off by default and
  waits for an administrator's approval.
- One-time sign-in links (72 hours, `HUBZOID_LINK_HOURS`, single use) for new
  accounts and password resets, from the Console's People screen and from
  `hubzoid admin`. Nothing is emailed.
- Sessions: an opaque cookie (`hz_session`) stored as a digest, 30 days at
  most (`HUBZOID_SESSION_DAYS`) and 7 idle days (`HUBZOID_SESSION_IDLE_DAYS`).
  Password, role and status changes, blocks and deletion end sessions.
- Rate limits per client address and per email: 10 failures in 15 minutes
  (`HUBZOID_AUTH_MAX_FAILURES`) lock for 15 minutes, shared by every bridge.
- `HUBZOID_PUBLIC_URL` and `HUBZOID_ALLOWED_ORIGINS` name the addresses people
  use. Changes from a browser must come from one of them.
- New `hubzoid admin create | reset-password | list | set-role` for the
  server's operator. `--owner` gives the owner's access on every hub.
- The first administrator can come from `HUBZOID_ADMIN_EMAIL` and
  `HUBZOID_ADMIN_PASSWORD` on a deployment with no accounts.
- Sign-in events appear in the Console's Activity.
- An agent's **Add user** starts with one search: pick someone who already has
  an account to give or edit their access in that agent (their current access
  is filled in), or enter a new email to create an account. An email that
  already has an account is caught as you type, with a link to their access.

### Chat backend
- Runtimes emit typed run events (text, tool calls and results, reasoning,
  notices). The OpenAI-compatible `/v1` output is byte for byte the 1.0.x
  text, checked against recorded output of every runtime.
- Replies run in a server task that outlives the page: closing the browser
  does not stop a reply, Stop does. A reloaded page follows a running reply.
  One reply per conversation at a time.
- Titles from one model call (the hub's model, or `HUBZOID_TITLE_MODEL`),
  recorded as background usage.
- Limits: `HUBZOID_MAX_UPLOAD_BYTES` (25 MiB per file) and
  `HUBZOID_MAX_FILES_PER_MESSAGE` (10).
- Download links in the web app expire after 7 days by default
  (`HUBZOID_ARTIFACT_LINK_TTL`, `0` for never), and the signed-in owner of a
  conversation can always download its files. Open WebUI mode is unchanged.
- Workflows: `hub.call_agent` returns only the agent's answer. Tool lines,
  reasoning, download footers and error markers no longer appear in workflow
  data or reports.
- `MODEL=hubzoid-test/<script>` with `HUBZOID_TEST_RUNTIME=1` runs a scripted,
  model-free runtime for tests.

### Personal MCP connections
- Organization administrators add remote MCP servers in each agent's
  **Connectors** tab in the Console. A connector is registered once for the
  deployment and offered in the agents that list it; its `connector_<id>`
  capability exists only there. Each person connects their own account on
  **Account → Connections** through Hubzoid's OAuth flow (discovery, dynamic
  client registration or a client registered in advance, PKCE, resource
  indicators). Tokens are encrypted with the deployment key and refreshed
  before they expire, one refresh at a time across the deployment.
- Every chat turn and workflow run on every runtime reaches the person's
  servers with their token, in agents that offer the connector and where the
  person holds `connector_<id>`. The connection journey
  (`HUBZOID_CONNECT_JOURNEY`) works with these connectors.
- In Open WebUI mode the agent's Connectors tab lists the servers registered in
  Open WebUI, read-only.

### One access model
- Every agent's access is managed in the Console, in both chat UIs and however
  the hub was created or deployed. A person needs a grant; nothing else grants
  access. A hub deployed from git without `.hubzoid/` denies everyone until
  someone is granted access.
- The configured owner gets the owner's grants on their first verified sign-in
  as an administrator, including their first chat in Open WebUI. With sign-in
  off the local owner owns every hub from the first start. An API key never
  provisions anyone.
- A bridge call without a verified person is refused. Open WebUI groups and
  roster groups grant nothing, and `MCP_ACCESS_GROUP` is no longer read.
- Open WebUI's whole Users section (the user list and Groups) opens Settings
  when `HUBZOID_HIDE_OWUI_USERS` is on, and browser edits to an agent model's
  access list are refused.
- `hubzoid doctor` warns about an agent nobody may use (`access.who`) and about
  a leftover `MCP_ACCESS_GROUP`.
- Phone numbers in the Console: an organization administrator records the
  number a person's WhatsApp and Telegram messages come from (**People → the
  person → Phone**, or **Add user**). A sender with that number is that
  person; no `identity/access.csv` is needed. A hub's own roster still works
  for numbers the Console does not know.
- Removed: the 1.0 cutover commands `hubzoid access migrate`, `access rollback`
  and `access diff`, `access bootstrap --authoritative`, the
  `.hubzoid/fresh-install` marker, Hubzoid groups (an earlier 1.1 build's
  Groups screen, group grants and artifact shares with a group; a migration
  gives each member the grants and shares their groups held), and
  `docs/legacy-access.md`.

### Gateway
- `hubzoid gateway` runs one bridge per hub and one edge, with no Open WebUI.
  Bridges share the operational store, so one sign-in covers every agent a
  person may use. Hub-scoped calls go to `/b/<slug>/api`.
- Sign-in is set once in the gateway's environment. A hub `.env` that sets a
  different `HUBZOID_UI`, `HUBZOID_AUTH` or `HUBZOID_SECRET_KEY` stops the
  gateway.
- The deployment key (`secret.key` next to the manifest, or
  `HUBZOID_SECRET_KEY`) is created before the bridges start and its
  fingerprint printed.
- The bridge trusts identity headers in the default mode only with a signed
  assertion from another Hubzoid process (the Slack adapter, the inbound
  process). The edge answers 404 for the bridge's `/v1`, `/uploads` and
  `/otel`.

### Hosted MCP
- OAuth only. Clients connect with Hubzoid-issued OAuth credentials after
  sign-in and consent (`hub:access` scope, access tokens up to 10 minutes,
  refresh tokens and grants up to 30 days, revocable at
  `/mcp/oauth/connections`). Open WebUI API keys no longer authenticate
  `/mcp`. `MCP_PUBLIC_URL` is required with `MCP_SERVER=true`.
- On by default for a local `hubzoid run` and for an https
  `HUBZOID_PUBLIC_URL`. `hubzoid run` prints the `claude mcp add` line.
  `MCP_SERVER` and `MCP_PUBLIC_URL` set in the hub's `.env` still win.

### Moving from Open WebUI
- New `hubzoid migrate openwebui [PATH]` moves people (passwords included),
  external sign-in links, conversations with branches and attachments, and
  share links. Access is already in the Console and stays as it is. Open WebUI
  is only read. The default is a dry run. `--apply` writes in one transaction.
  Re-runs are safe. Options: `--owui-db`, `--json`, `--verbose`, `--rehearse`,
  `--model-alias OLD=AGENT`.
- With sign-in on, a hub or gateway with Open WebUI accounts and no Hubzoid
  accounts does not start until it is moved or set to Open WebUI mode.

### Install and run
- `pip install hubzoid` no longer installs Open WebUI or PyTorch. Measured on
  macOS arm64 with Python 3.12.6 and fresh caches, on a machine shared with
  other work (load average 14 to 21 on 8 cores): a cold `uv` install took
  53 s for 136 packages and a 511 MB environment, a cold `pip` install 202 s
  for 137 packages and 646 MB. The `hubzoid[openwebui]` extra took 355 s for
  285 packages and 2.1 GB with `uv`.
- Open WebUI remains a supported chat app (Open WebUI mode):
  `pip install "hubzoid[openwebui]"` and `HUBZOID_UI=openwebui`. Access is
  managed in the Console in both modes.
- New required dependencies: pwdlib (argon2 and bcrypt), Authlib,
  itsdangerous and python-multipart. The shared packages Open WebUI used to
  pin exactly (openai, mcp, FastAPI, pydantic and others) keep those release
  lines in the core install for this release. aiohttp is left to LiteLLM, so
  Mac installs get wheels.
- `hubzoid run` serves the web app, file downloads and MCP on one port, prints
  one ready line with the URL and opens it in a browser from a terminal
  (`--no-open` to skip). With sign-in off a network `--host` is refused unless
  `HUBZOID_ALLOW_UNAUTHENTICATED_NETWORK=true`. Measured from the installed
  wheel at load average 12 to 19, the page answered 20 s after a first start
  and 10.5 to 11.2 s after later starts.
- `hubzoid init` scaffolds an operations assistant for a fictional shop by
  default (`--template minimal` keeps the 1.0 starter), and in a terminal
  without a signed-in Claude Code or Codex CLI it offers to save an
  OpenRouter, Anthropic or OpenAI key.
- `hubzoid doctor` reports the web app mode (`ui.mode`), sign-in
  (`auth.chat_signin`), the deployment key by fingerprint (`deployment.key`),
  the `openwebui` extra in Open WebUI mode (`ui.openwebui_extra`), an Open WebUI
  install not yet moved (`ui.openwebui_data`) and the local-mode loopback
  guard (`exposure.local_mode`).
- The Docker image no longer carries ffmpeg, PyAV build tools or PyTorch.
  `--build-arg WITH_OPENWEBUI=true` builds the Open WebUI image. The compose file
  turns sign-in on, since its port is reachable from other machines.
- `import hubzoid` no longer loads the agent SDKs, so the CLI and the edge
  start faster.
- Every package under `hubzoid/` ships: packages are discovered instead of
  listed by hand, and a test fails when a directory of Python modules would not
  ship.

### Development
- Pull requests and pushes to `main` run fast checks again
  (`.github/workflows/tests.yml`): unit tests on SQLite without Open WebUI,
  browsers, live models or Docker, and the web app lint. Publishing a release
  still runs the full validation, now with the `openwebui` extra installed.
- A hygiene test keeps key files, local paths and unapproved customer names
  out of the tracked tree.
- Secret scanning: gitleaks (`.github/workflows/secrets.yml`, rules in
  `.gitleaks.toml`) checks every push and pull request, the whole history and
  the current files. Key files such as `.webui_secret_key` and `secret.key`
  fail it whatever their contents, and so does any `.env` file other than
  `.env.example`.

### Fixes
- Open WebUI starts inside its data folder. Without `WEBUI_SECRET_KEY` it
  writes a generated key to `.webui_secret_key` in its working directory, which
  was wherever `hubzoid run` started, such as a git checkout. One such key was
  committed at the repository root; it is removed, was never used by a known
  deployment, and is retired.
- The Console names agents as the chat app does (`hubzoid-guide` shows as
  Hubzoid Guide).
- Hubs sharing one PostgreSQL workflow database no longer collide on markdown
  schedule tasks and scheduled evals. Run ids now name the hub
  (`md:<task>:<slot>@<hub>`), so two hubs with the same task and slot both run.
  Runs queued under the earlier ids are still listed, re-queued and cancelled.
- Backups leave the deployment key (`secret.key`) out unless secrets are
  requested, and restoring in place keeps the current key and link secret.
- `.webui_secret_key` is no longer tracked in the repository.

### Reports
- `hub.publish_artifact(..., key="board")` tags a publish, and
  `/portal/latest/<agent>/<key>` opens the newest artifact with that key for a
  viewer who may open it (never an older copy). A board republished on a
  schedule keeps one bookmark. Every publish is still a new, permanent page.

### Webhook workflows
- `@workflow(on_webhook="name")` starts a code workflow from a named webhook
  declared in `workflows/settings.yaml`, served by the hub's own bridge at
  `/webhooks/<hub>/<name>`, in single-hub and gateway modes. Several webhooks per
  hub, each with its own `WEBHOOK_SECRET_<NAME>`, and a shared-secret header or a
  timestamped HMAC (five-minute window). Bodies are limited to 256 KiB.
- A 200 means the event is stored. Each event is one durable record keyed by
  hub, webhook and sender event key (`event_key`, then delivery-id headers,
  then the body hash). Repeats attach to it, and different content under the
  same key answers 409 and raises an alert.
- Hubzoid retries a failed event itself (`webhook_retry_delays`, default 60 and
  300 seconds, three attempts) and then marks it failed with an alert.
  `hubzoid schedule redrive <event-id>` retries it explicitly and
  `hubzoid schedule deliveries` lists events and alert deliveries. Cancelling a
  webhook run fails its event for an explicit redrive.
- After a code change, events that never started run on the current code,
  matched by webhook name. Events whose attempt began under the old code are
  failed visibly, never replayed on changed code.
- `concurrency=N` and `concurrency_key="field.path"` limit runs per workflow and
  per key (one ticket at a time). `max_executor_threads` (default 32) bounds the
  hub's worker threads. A backlog on one webhook workflow does not delay others.
- The run reads its event as `hub.event` (`id`, `key`, `body`, safe headers,
  `webhook`, `received_at`, `attempt`).
- The Console's Runs & schedules lists each webhook with its URL, the workflows
  it starts, the last 24 hours of events by state and the latest failures with
  their redrive command. Payloads, headers and digests are never shown.

### Workflow engine
- One engine owner per hub: a file lock on SQLite and an advisory lock on
  PostgreSQL, with a fenced lease and readiness that webhook admission checks.
  `hubzoid schedule run` hands its run to the live owner, or owns the hub for
  that one run and serves only that workflow's queue.
- A bridge that finds another owner keeps chat running and takes over when the
  owner releases the hub, retrying every 15 seconds.
- A PostgreSQL owner that loses its database session stops claiming work at
  once and keeps chat running. Runs it had claimed stay recoverable instead of
  failing, and the bridge regains ownership by itself.
- Deadlines: `@workflow(timeout=...)` and `workflow_timeout`, 15 minutes by
  default for webhook runs. `hub.call_llm`, `hub.call_agent` and `hub.call_jev`
  take a `timeout` (defaults 120 s, 10 min and 90 s) on every runtime. A run that
  returns just after its deadline keeps its result and raises a timeout alert.
- The workflow engine pins DBOS 3.1.0.

### Alerts and health
- Durable, retried alerts (up to five attempts, `Idempotency-Key`, optional
  `X-Hubzoid-Signature` with `HUBZOID_ALERT_SECRET`) to a webhook, Slack or
  email, per hub (`alerts.to`), per workflow (`alert_to=`) or per markdown task
  (`alert_to:`), with `HUBZOID_ALERT_URL` as the deployment fallback.
- Alerts for failed runs, failed scheduled eval suites, overdue runs, failures
  in a row (`failures_in_a_row`, default 3), a schedule that stopped firing,
  event content mismatches and stale engines, with a one-hour cooldown.
- A schedule that fails 20 scheduled runs in a row pauses itself
  (`pause_after_failures`, `0` turns it off). Manual and webhook runs do not
  count. Webhook workflows are never paused.
- Alert messages carry only the hub, kind, workflow, run id, a count and a
  Console link. Outputs and exception text stay on the server.
- The engine reads only runs finished since its last check, by completion time,
  so monitoring cost does not grow with history.
- The edge watches every hub's engine, alerts when one goes stale and when it
  recovers, and serves `GET /healthz/workflows` (503 while any hub is unhealthy)
  for an external uptime monitor.

### Evals
- Multi-turn cases (`## Turn 1`, `## Turn 2`) in one chat, with one deadline
  for the whole case.
- Tool calls are recorded with arguments, outcome, duration and a 500-character
  preview on every runtime. `expect_tool_args` checks arguments and
  `hubzoid eval run --details` prints the calls.
- `run_as:` in a case, or `--run-as`, runs it as an account. It grants nothing.
- Results are private, atomically written schema 2 files with a locked index
  and retention (`HUBZOID_EVAL_KEEP_RUNS`, default 200). Schema 1 files still
  read.
- A read-only Evals tab on each agent's page, opening with the score (latest
  passed of total, the last 10 runs, cases failing now and never run) and each
  case's last 10 results. Agent cards show **Evals 8/10** or **Evals not run**.
  Details of a `run_as` run are visible only to that account. Scheduled suites with failing cases now end as
  failed runs, so they raise alerts.

### Agent tools for workflows and access
#### Added
- Workflow tools for agents: `list_workflows`, `workflow_runs`,
  `run_workflow`, `pause_workflow`, `resume_workflow` and
  `cancel_workflow_run`. Two capabilities control them: See workflows and runs
  (`workflows_view`) and Run and control workflows (`workflows_manage`,
  sensitive). They act only on the agent they run in. A run started from chat
  acts as the workflow's own account and is audited as `run_start` with the
  person and surface. Off for everyone until granted.
- Access tools `who_has_access` and `explain_access`, next to the existing
  proposal tools.
- Console: **Hubzoid tools** shows sections, **Workflows** and **Access
  control**, in the access and new-account drawers. Activity shows runs started
  from chat.
- Capabilities can declare a `section`, a `probe` that says why they can't run
  in a hub (for example "No workflows in this agent"), and several switches.
- `hubzoid/workflows/control.py`: run, pause, resume and cancel in one service
  used by the CLI and the tools.

#### Changed
- The access tools need the Manage access from chat capability (`access_tools`,
  granted by organization administrators) instead of `HUBZOID_MANAGEMENT_TOOLS`.
  `HUBZOID_ACCESS_TOOLS=false` and `HUBZOID_WORKFLOW_TOOLS=false` remove a family
  from an agent.
- MCP `tools/list` hides gated built-in tools from callers who may not use them
  (calls were already refused).
- Pause, resume and cancel audit rows record the surface.

#### Deprecated
- `HUBZOID_MANAGEMENT_TOOLS=true` keeps its 1.0.x meaning (every manager gets
  the access tools without a grant) for this release only. `hubzoid doctor`
  warns. Grant `access_tools` instead.

### Compatibility
- `on_failure` now goes through the alert outbox: its POST body is the alert
  payload, with no `error` field, the one-hour cooldown applies, and a value
  that is not an `http(s)://` URL is read as an environment variable name
  holding the URL (1.0.x only logged it).
- `workflows/settings.yaml` is validated when the bridge starts. An invalid file
  turns workflows off for that hub with the error in workflow health. Chat and
  other hubs keep running.
- Webhook names `whatsapp`, `telegram` and the hub's `WEBHOOK_INBOUND_NAME`
  (default `webhook`) are refused, since the inbound server already serves them.
- On PostgreSQL, a new engine owner waits for the previous owner's lease to
  lapse, so after a crash workflows resume up to 90 seconds later. A clean stop
  releases it at once.
- Alerts start from the upgrade: the first start looks back 24 hours, and
  older failures are not alerted. After that, downtime of any length is caught
  up.

### Known limits
- Per-address sign-in limits depend on `X-Forwarded-For` from a TLS proxy.
  Without one, a client can send its own. Per-email limits always apply.
- A reloaded page follows a running reply by polling. There is no stream
  resume.
- Personal connections need a provider with dynamic client registration or a
  client registered in advance. `private_key_jwt` and provider-specific
  authorization parameters are not supported.
- Microsoft emails count as verified only with the `xms_edov` claim. GitHub,
  LDAP and trusted proxy headers are Open WebUI mode only.
- Arbitrary synchronous workflow code cannot be stopped at its deadline. It
  keeps its thread and ticket partition until it returns.
- Event and alert records have no automatic retention yet.
- Two processes serving one PostgreSQL hub: if the old owner is paused beyond
  its lease while its session ends, runs it claims on resuming stay pending
  until the owning bridge restarts.
- The release notes list the remaining limits.

## [1.0.3]

- Fix README images and documentation links on PyPI with absolute URLs.
  Brand images use a fixed source revision so published descriptions retain
  the reviewed artwork.

## [1.0.2]

- CI runs only when a GitHub release is published; pushes and pull requests
  no longer start automated checks. Full validation still runs for releases.
- Docker builds and startup checks run concurrently on native Intel and ARM
  runners, with architecture-specific caches and reuse of published image cache.
- Image, PyPI, and GitHub attachment publishing are separate jobs so failed
  publishing can be retried without repeating successful jobs.
- Existing GitHub releases receive the validated package files automatically;
  publishing retries tolerate packages that are already on PyPI.

## [1.0.1]

Upgrading from 0.9.x: read [docs/UPGRADING.md](docs/UPGRADING.md) first. The
[release notes](docs/release-notes/1.0.1.md) summarize this release, its
upgrade requirements and its known limits.

### Workflows
- New code workflows: Python functions with `@workflow` and `@step` in
  `workflows/<name>/*.py`, run on a schedule or by hand on the hub's DBOS
  engine. A finished step is saved and is not run again when a run resumes. A
  step that was running when the process stopped runs again, so steps that
  change outside systems must be safe to repeat. `hubzoid new workflow`
  scaffolds a manual example that needs no model or external service.
- Markdown schedule tasks (`schedule/*.md`) run on the same engine, with the
  same files, timing and catch-up rules. Each run is split into work, commit,
  push and finish steps. A push is retried. Agent work interrupted by a
  restart is reported as interrupted and not re-run, and the next slot runs the
  task again. DBOS replaces the per-hub run lock and in-process execution,
  running one markdown task at a time per hub across processes. The 30-second
  tick only decides what is due and queues each slot once, as run
  `md:<task>:<slot>`. The round harness is unchanged and runs inside the work
  step.
- On Python 3.12 the workflow engine needs SQLite 3.42 or newer (DBOS uses
  `unixepoch('subsec')`), or PostgreSQL. Otherwise it refuses to start with a
  clear message, and `hubzoid doctor` reports it as `deps.sqlite`. Python 3.11
  is not affected. Check with
  `python -c "import sqlite3; print(sqlite3.sqlite_version)"`.
- `hub.call_llm` is one model call with no tools: text, JSON, or a validated
  Pydantic object (`response_model`), on LiteLLM models, `claude-local` and
  `codex-local`. `hub.call_agent` runs the full agent. It is not retried unless
  `agent_max_attempts` is set, and a failed agent run fails the workflow run.
- `hub.call_jev` (experimental) asks TypeSafe's Jev through OpenRouter for
  typed `noul`, `choice` and `score` decisions, one type or mixed in one
  request. It uses a dedicated `JEV_OPENROUTER_API_KEY` with no fallback to
  `OPENROUTER_API_KEY`, checks every answer against its question, and fails the
  step on an empty or malformed reply. Rate limits, server errors and timeouts
  are retried once. A call still in flight when the process stopped is made
  again on resume (at least once, not exactly once). The same adapter is a
  `call_jev` chat tool behind the **Call Jev** (`jev`) capability, granted to
  nobody by default.
- Code workflows run one at a time per workflow, side by side across
  workflows. Optional hub-wide cap: `max_concurrent_workflows`.
- DBOS 3.1. Runs are tied to the workflow code version. Runs from other code
  are cancelled at start instead of blocking the queue. A markdown run that had
  not started yet is queued again under the new code first.
- `hubzoid schedule pause | resume | cancel`, recorded in the access log. The
  Console shows runs and paused work but has no run buttons.
- Webhooks: GitHub's `X-Hub-Signature-256` signatures are accepted, and
  repeated deliveries (by delivery id, or an identical body shortly after) are
  dropped. A delivery counts as seen only once it is stored, so a crash does
  not swallow the provider's retry. A webhook task is told the event files it
  owns (a line in its prompt, or `HUBZOID_WEBHOOK_EVENTS` for `run:` scripts),
  and a run that did not finish is retried once it has ended.
- A scheduled task whose run changed nothing no longer pushes.
- New sample: `hubzoid init <name> --template watchtower`.

### Who a workflow runs as
- Scheduled workflows and markdown tasks run as an ordinary account: `run_as`
  (decorator or frontmatter), else `HUBZOID_WORKFLOW_USER` (hub, then
  deployment), else, on a Console-managed hub, the owner recorded at setup
  (locally `admin@localhost`). The account is captured once per run, rechecked
  before every protected call, and never swapped for another.
  `hubzoid schedule list` and the Console's **Runs as** column show it.
- `hub.state` is per account (plus `hub.shared_state`) and `hub.run_dir` is a
  private per-run folder. `hub.call_agent` acts as the run's account, so it uses
  that person's Open WebUI connections, never another's.
- A hub secret's `HUBZOID_WORKFLOW_USER` wins over the hub `.env`. Runs,
  `schedule list` and **Runs as** share one resolution.
- A hub's managers see each run's workflow, status, timing and a failure
  summary. The result and step outputs are shown only to the account the run
  acted as.
- A legacy hub (access still in the chat app) with no account configured keeps
  the service identity `workflow:md:<task>`, grantable like a person. New
  `workflow:*` service identities cannot be added in the Console. Existing ones
  stay, labelled "Legacy service identity", and runs that act as an account do
  not use their grants.

### Artifacts and email
- `hub.publish_artifact(...)` publishes a generated file (HTML, PDF, CSV,
  images and other formats) as a private artifact with a viewer at
  `/portal/artifacts/<id>`. Share it with people, groups or the hub, or by an
  expiring public link. HTML artifacts run sandboxed with no network access.
- **Share artifacts publicly** (`share_public_links`) lets its holder create
  links that anyone can open without signing in. Publishing never grants it.
  Removing it (or blocking the owner) ends that owner's public links for good,
  and granting it again does not revive them (`op_0007`). "Anyone with the
  link" and link creation are one step. A dead link shows a clear page. PDFs
  keep their file name.
- `hub.send_email(...)` emails the run's own account over SMTP
  (`HUBZOID_SMTP_*`) or writes it to a preview outbox. `accepted` means the
  SMTP server accepted the message, not that it reached an inbox. A resumed
  run does not send an accepted message again, and an ambiguous send is
  reported and never resent automatically. Markdown tasks opt in with
  `publish_artifacts: true` / `send_email: true`.
- Email preview files are created 0600 in 0700 folders.
- Download links for files an agent makes in chat are signed with a per-hub
  secret. Links issued by earlier versions stop working. The public default
  bridge key `dev` is refused on `/artifacts`. Optional expiry:
  `HUBZOID_ARTIFACT_LINK_TTL`.

### Admin Console and delegation
- The Admin Console at `/portal/` manages people, agent access and capabilities,
  and shows usage and runs. Authorized administrators see an **Admin Console**
  entry above their profile in the chat sidebar, with a shield-and-cog icon
  that keeps its name when the sidebar is collapsed.
- **Add user**, on an agent's Access page and on People, creates a new user
  (name, email and a typed or generated password to share manually) with their
  first access in one flow. The password is shown once and is never stored or
  logged. "Google sign-in only" sits beside the password; when Google sign-in
  and `OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true` are configured it creates the
  account with no password to share, otherwise it is disabled with a hint. A
  duplicate email changes nothing and links to that user, whose access is
  edited instead. A partial result keeps the account and offers "Try again"
  without creating a second one. On People, initial access uses the same
  grouped, collapsible capability sections as Edit access, one per agent.
  Public sign-up stays closed.
- A user's details under People show their name, email, status, role and
  access by agent, with **Edit access** per agent and **Add an agent** for an
  agent they can't use yet. Organization administrators approve pending
  sign-ups, reset passwords (a Google-only user's password is managed through
  Google) and delete users from there.
- One **Administrator** role: making someone an Administrator sets Hubzoid
  organization administration and the chat app's admin role together, and
  **User** clears both. A change that sets only one side is reported with
  **Try again** (`502 role_partial` from the API), a user who is an
  administrator on only one side shows **Needs attention** and is never
  promoted implicitly, and the last administrator can't be demoted or deleted
  on either side.
- **Delete user** (in the user's **…** menu, with the email typed to confirm)
  removes every grant, then the chat account and its chats. Activity history,
  usage records and published artifacts are kept. The Console no longer offers
  Block or Reactivate; a user blocked earlier stays blocked and can be unblocked
  through the management API.
- Public email and SSO sign-up default to off (`ENABLE_SIGNUP`,
  `ENABLE_OAUTH_SIGNUP`). Explicit operator overrides remain.
- One authorization service decides every Console and API change. A delegate
  (Manage access on specific agents) grants or removes only what they hold in
  that agent, never Manage access itself. They cannot change their own access
  or an org admin's, and cannot approve, reset, change roles or delete
  accounts. They can create a normal account with access in the agents they
  manage.
  `/portal/api` also accepts an Open WebUI API key (`Bearer sk-...`). Refusals
  carry a `code`.
- A per-agent **Manage access** grant also lets that person open and chat with
  that agent, because every direct agent capability includes **Use this
  agent**. Restricted tools still need their own grant. Organization-wide
  administrator rights alone do not grant chat.
- Access goes to named people. Nobody can create new "Everyone signed in"
  access: the Console, the API, agent-proposed changes, `hubzoid grant '*'`
  and the grant store refuse it. Migrating a legacy hub that was open to all
  signed-in users carries that over as an "Everyone signed in" row, which keeps
  working until an org admin removes it.
- Edit access groups capabilities as Hub access, Hubzoid tools, Custom
  restricted tools, Workflows and Administration, in collapsible sections
  ("Restricted tools · 2 selected") with keyboard, touch and screen-reader
  controls. Empty groups are hidden. The review lists who, the agent, and what
  is added and removed. Success reads "Access updated".
- Built-in capabilities register their label, group, surfaces and required
  settings (`hubzoid/capabilities.py`), so a new one appears without its own
  screen. Configuration is shown apart from permission: a missing setting
  shows a short status such as "Jev key missing" and never grants or blocks
  anything by itself. Grants for capabilities that no longer exist stay visible
  and removable. `identity/permissions.yaml` can relabel custom restricted
  tools only, not built-ins. The built-in `curator` capability reads **Save
  shared knowledge**.
- Tool refusals, the management tools and the connection journey name
  capabilities by their Console label, with the id where a tool needs it.
  Management tools are hidden from people who manage nothing on every runtime.
  A held but non-delegable capability reads "Admins only".
- Optional management tools (`HUBZOID_MANAGEMENT_TOOLS`) let an agent propose
  people and access changes. The change applies only after the same manager
  confirms the exact plan in the Console. Proposals are single use, expire
  (`HUBZOID_CHANGE_REQUEST_TTL`) and are audited with their surface.
- The verified configured owner receives Console and hub entry access once.
  Fresh hubs start with managed access. Existing hubs keep their access mode
  until migrated. Later sign-ins do not restore revoked grants.
- Chat's agent picker respects Hubzoid entry permissions, including for chat
  administrators. A new account's agents are mirrored to the chat app at once,
  so the first sign-in shows them without a reload. A blocked person, or one
  with no agent yet, gets a notice in the chat instead of an empty picker.
- Tool decisions are stored in the database (`hz_access_decisions`) instead of
  monthly JSONL files, which are imported once. A restricted call whose
  decision cannot be recorded is refused.
- A gateway set up fresh with Console accounts hides Open WebUI's user list
  and refuses its account-admin writes (recorded in `deployment.json`,
  `HUBZOID_HIDE_OWUI_USERS` overrides, existing deployments unchanged). Open
  WebUI's Admin Panel entry then opens Settings > Integrations over Groups, and
  its Users tab opens Groups. When every agent is managed in the Console, the
  whole Users section, Groups included, is hidden and opens Settings >
  Integrations. Only Open WebUI administrators see the Admin Panel.
- The Console works at phone and tablet widths: pages don't scroll sideways,
  tables scroll within their frame, drawers take the full width on phones with
  their buttons in reach, and links, small buttons and icons have larger touch
  targets. Agent cards keep their metrics and buttons aligned when a name or
  badge wraps.
- The Console's service account reuses its Open WebUI token instead of signing
  in for every sync and account action, which could exhaust Open WebUI's
  sign-in limit for the owner's email.

### Personal MCP connections
- Each person's own Open WebUI native MCP connections work on all three
  runtimes. On Console-managed hubs each app needs its `connector_<app>`
  capability. `connector_` is a reserved capability prefix.
- Connection journeys (`HUBZOID_CONNECT_JOURNEY`, off by default): "connect my
  Gmail" from chat or WhatsApp sends a personal link bound to that person. The
  result is checked with the provider, confirmed on a browser page and back in
  WhatsApp, with an optional one-time continuation of the waiting request.
  Built on Open WebUI native MCP only. The optional Composio integration is
  unchanged and not part of it.
- Connection links work in real browsers (the page no longer strips its own
  origin), and a signed-out person comes back to the link after signing in.

### Runtimes
- Three runtimes: the OpenAI Agents SDK (LiteLLM models), the Claude Agent SDK
  (`claude-local`) and local Codex (`codex-local`). Codex runs through the
  pinned 0.147.0 app-server protocol, using the shared guarded tools and
  isolated per-request threads. Fresh interactive setup selects an
  authenticated local CLI, asking once when both are usable.
- On `claude-local` and `codex-local`, the agent is no longer shown controlled
  tools (`restricted/` modules, `remember`, `call_jev`) that the person may not
  use, as was already the case on LiteLLM models. Calls were already refused.
- `claude-local` no longer shows chat users the connectors of the Claude
  account the box is signed in to (claude.ai Gmail, Drive, Slack, ...) or MCP
  servers from that account's settings. Every Claude run (chat, `call_llm`, the
  eval judge) uses only the servers Hubzoid passes. The eval judge also no
  longer gets Claude Code's built-in tools.
- OpenAI Agents SDK trace export is off unless `HUBZOID_OPENAI_TRACING=true`.
- Usage rows name the model that answered, not the Claude CLI's background
  Haiku call.
- The bundled demo hub describes the three runtimes and current positioning.

### Console and chat
- The Console opens on **Agents**, with five summary cards (messages and
  conversations, users, tokens, workflow runs and approximate cost) above the
  agent cards. Agent cards show tokens and approximate cost for the selected
  period. Runs and schedules live in each agent. Existing direct links to the
  old global Runs page still work.
- The **Users** card counts the sign-in accounts in the viewer's scope (the
  deployment for an organization admin, accounts with access to their agents
  for a delegate), across however many hubs, whatever the period. Blocked
  accounts count. Service identities and email-only grants do not. An
  unreadable account directory shows as unavailable, never 0.
  `/portal/api/summary` adds `user_accounts`. `totals.active_users` is
  unchanged.
- Every chat turn and workflow model call writes a usage row (`hz_usage`):
  time, hub, surface, user, chat, model, tokens, estimated cost, status and
  duration. No message content.
- Chat conversation and message counts exclude background title and suggestion
  calls. Their tokens and estimated cost are still included. Tool-start
  markers no longer imply success before a result arrives.
- Chat shows a "Working on it…" status from send until the first words, on
  every runtime. A turn stopped before the first word, or cut off because the
  hub's bridge stopped, no longer keeps that line, also after a reload.
- The Console follows the Studio theme with local fonts, compact alerts,
  accessible headings and controls, readable schedules and inspectable results.
  Dark theme uses Studio charcoal, clear orange actions and readable tag
  colours. Authentication, permission and service failures offer distinct next
  steps.
- Agents show a spark icon, and role badges are muted and readable in both
  themes. Capability explanations move into accessible help, and compact
  restriction labels stay visible.
- Open WebUI branding is kept unless the hub has files in `branding/`. The
  upstream first-run changelog is hidden. Startup refreshes owned bridge
  connections without clearing unrelated saved configuration.
- Admins can no longer open or export other users' chats
  (`ENABLE_ADMIN_CHAT_ACCESS`, `ENABLE_ADMIN_EXPORT` to allow).

### Operations
- `hubzoid backup` and `hubzoid restore`: one archive of a deployment's
  databases, chat data and hub state, taken while chat keeps working. New
  scheduled runs are held and running ones finish first. Restore can move a
  deployment to new paths. PostgreSQL goes through `pg_dump`. Backups leave
  database passwords out of the saved deployment manifest unless
  `--include-secrets`, and restore checks every target path in an archive
  before it touches anything.
- `hubzoid doctor --json`: checks with stable ids (`auth.bridge_keys`,
  `db.operational`, `backup.age`, `scheduler.health`, `deps.sqlite`, ...) for
  scripts and monitoring. Doctor reads only.
- Hubzoid's own tables are versioned with Alembic and upgraded at start, with a
  lock for bridges starting together. Migrations are forward only. A database
  from a newer release is refused.
- Gateway: any bridge can serve the Console and the agent picker's access
  check. When a bridge refuses connections, the edge tries the next one, so
  restarting one hub no longer empties the picker. This covers the Console and
  the picker check only. It is not high availability for the gateway or the
  chat app.
- Gateway: a hub's `.env` stays with that hub. Sign-in and chat-app settings
  (`WEBUI_*`, `DEFAULT_USER_ROLE`, `ENABLE_SIGNUP`, OAuth, `HUBZOID_PUBLIC_URL`)
  are still taken from hub `.env` files when the gateway's own environment lacks
  them, and listed at start. `WEBUI_NAME` in a hub `.env` no longer overrides
  `--name`.
- SQLite databases wait up to 30 seconds for another writer's lock, since a
  gateway's bridges share one file.
- Standalone and gateway supervisors wait for child services to shut down before
  exiting. This lets SQLite close cleanly during container stop and avoids
  interrupting database cleanup before a rollback.
- Optional AWS Secrets Manager secrets per layer (`AWS_SECRET_NAME` with
  `AWS_REGION` for the deployment, `HUBZOID_HUB_SECRET_NAME`,
  `HUBZOID_RESTRICTED_SECRET_NAME`), read at start with boto3's normal
  credential chain. Within a layer the secret wins over the file. Rotation
  takes effect on restart. `hubzoid doctor` reports each key's layer (names
  only) and whether each secret is reachable (`--skip-secret-fetch`).
- Docker: the image is built from the root `Dockerfile` on Debian 13 (SQLite
  3.46), with CPU-only PyTorch, as an unprivileged user, publishing only port
  3080. Each release is also published to GHCR for amd64 and arm64. Compose
  files for SQLite and PostgreSQL are in `docker/`.
- Dependencies are bounded and locked (`requirements.lock`).
- Pull requests run a light check (tests, Console lint and build). A release is
  built and tested from its tag before PyPI, the GitHub release and the
  container image are published.
- `hubzoid.__version__` comes from the package metadata.
- New docs: [workflows](docs/workflows.md), [backup](docs/BACKUP.md),
  [upgrading](docs/UPGRADING.md), SQLite or PostgreSQL and supported
  topologies in [deploying](docs/DEPLOYING.md), and [SECURITY.md](SECURITY.md).

### Security
- The edge no longer keeps cookies across visitors. Its shared upstream client
  stored Open WebUI's sign-in cookie and sent it with later requests that had no
  cookie of their own, so an anonymous visitor could receive the last signed-in
  user's session. Earlier releases with the edge are affected. After upgrading,
  rotate `WEBUI_SECRET_KEY` to end any session that may have leaked.
- A user's personal Open WebUI MCP connection is used only on surfaces allowed
  to reach restricted tools (`HUBZOID_RESTRICTED_SURFACES`). A shared Slack
  channel mention no longer carries the mentioner's token.
- MCP credentials (each person's connector token, a hub server's headers and
  `env`) no longer appear in the `claude` process's command line, where other
  accounts on the machine could read them. They go in a per-turn file readable
  only by Hubzoid's account, removed when the turn ends. See docs/mcp.md for
  what this does not cover.
- Agent child processes (the `claude` CLI and its MCP servers) no longer
  inherit restricted-tool values, Hubzoid service secrets, SMTP credentials or
  AWS credentials. Open WebUI no longer receives `HUBZOID_*` settings.
- The public port refuses `.` and `..` path segments (they could reach bridge
  paths outside the forwarded routes) and drops client-sent `X-Hubzoid-*` and
  `X-OpenWebUI-*` headers.
- Open WebUI API-key, group and connected MCP OAuth lookups honor PostgreSQL
  `DATABASE_URL` and `DATABASE_SCHEMA`, including shared gateways. Database
  failures deny access without falling back to stale SQLite credentials.
- Chat and MCP file tools refuse dotenv files, databases and sidecars, private
  runtime state and symlinks into those locations. Both search backends check
  every file before reading. SQLite signatures catch renamed database files.
- Knowledge, skill and agent loaders cannot publish protected files through
  aliases. Current-chat uploads and artifacts remain scoped and subject to
  secret-file checks.
- The Jinja renderer now uses the advertised sandbox, blocking Python object
  traversal that could bypass file-tool restrictions.

### Licence
- Hubzoid-owned code is licensed under Apache-2.0 (0.9.x was MIT).
  Distributions include LICENSE and NOTICE. Dependency and bundled font
  licences remain intact.
