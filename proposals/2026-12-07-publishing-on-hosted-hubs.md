# Keep what a hub changes, on a hosted deployment

Founder-approved 6 Dec 2026, after the first move of a 13-hub deployment from
one server to containers. Every item below was seen there, or found by the
review of this plan against the 2.2.0 code. This file is the scope and the
test plan. It ships in 2.2.0.

## Problem

A hub built into an image has no Git checkout and the image has no `git`.
Three kinds of change a hub makes to its own files are lost or fail there.

1. **Approved learnings and hub changes never reach the repository.** The
   2.2.0 publisher runs `git clone`, `commit` and `push`. With no `git` every
   attempt fails. With a protected `main` it pushes a branch and waits for a
   person to open a pull request.
2. **A scheduled task with `commit:` fails.** A weekly knowledge refresh
   stops with "not inside a git repository". What it wrote stays on the
   volume and the next image puts the old files back.
3. **The publisher is not safe in a repository that holds several hubs.**
   Every hub uses the same publish branch. Each attempt writes `main` plus
   that one hub's changes, so another hub's waiting changes drop off the
   branch. Separately, every start treats a publish that is still running in
   another copy as crashed, and runs it again.

The same move showed three smaller bugs.

4. WhatsApp, Telegram, the inbound webhook and the 1.x Slack app read their
   keys only from the hub's `.env` file. With the keys in a secret store the
   edge had no webhook route (404) until the keys were copied into a file.
5. The edge's workflow monitor tries to read every hub's secret. It is
   refused, logs an error every few minutes, and the "workflows stopped"
   alert never goes out.
6. The edge puts `[name]` in front of every child log line, which breaks
   JSON log tools.

And one gap in the docs.

7. `docs/DEPLOYING.md` says a brief overlap of two copies is safe "for
   workflows and chat replies". It says nothing about scheduled jobs, Slack,
   webhooks, publishing or Dreaming. Operators stop the old copy first and
   take a few minutes of downtime on every deploy.

## Why now

2.2.0 makes the publisher the one way a hub's own changes reach its files.
The first container deployment is live, and its weekly refresh fails at the
next run. Fixing this after 2.2.0 would mean a release whose main new
feature does not publish on the deployment it was built for.

## What should happen

### Publishing

- The image has `git`. Without `git` an attempt is **Blocked** with a plain
  reason, not Failed.
- One setting in `hubzoid.yaml`, `learning.publish`:
  - `auto` (default): push to the branch. If the repository refuses the push
    (a protected branch), publish through a pull request instead.
  - `push`: always push to the branch. A refusal is Blocked, as today.
  - `pull_request`: always publish through a pull request.
  Turning publishing off stays the existing "Save to files" switch.
  `learning.publish_branch` still names the branch, and setting it alone
  still means "publish to that branch", as today.
- **Publishing through a pull request** means: push the publish branch, then
  open the pull request if there is none (GitHub, with
  `HUBZOID_LEARNINGS_TOKEN`). The pull request is labelled `hubzoid`. The
  attempt records its link. On another Git host the branch is pushed and the
  attempt says a person opens the pull request.
- **One publish carries a learning and a hub change on the same file.** The
  approved learnings are written on top of the change's text, so a file
  needs one pull request, not two.
- **In the web app, publishing is described in plain words.** It never says
  "pull request", "branch" or "repository" and shows no link. Those are
  for whoever runs the hub, in the CLI.
- Merging is the repository's job. The docs carry a small example GitHub
  Action that merges a `hubzoid` pull request after the checks pass.
- **Each hub gets its own publish branch** in a repository that holds
  several: `<publish_branch>/<the hub's folder in the repository>`, by
  default `hubzoid/publish/<folder>`. One hub can no longer drop another's
  waiting changes.
- On a hub built into an image the folder stays an explicit setting
  (`HUBZOID_LEARNINGS_SUBDIR`). Hubzoid does not guess it. It checks that the
  folder in the repository is this hub (it has an `AGENTS.md`) and is Blocked
  with the reason when it is not.
- A restart only takes over a publish attempt nobody is running: one that
  has shown no progress for 15 minutes.

### Scheduled tasks

- A task with `commit:` on a hub with no Git checkout, where publishing
  points at a repository, hands its changed files to the publisher. The
  files are used on the hub at once. They reach the repository in the same
  commit, branch and pull request as everything else.
- For each file Hubzoid records what the file was before the run. The
  publisher writes the file only if the repository still has that earlier
  text. If someone changed it meanwhile, the file is left out and reported
  as needing review. Nothing is overwritten blindly.
- Limits: text files only, 100 files and 1 MB a file per run, never access,
  approval or run settings, never a file that looks like it holds a key.
- A hub in a Git checkout commits and pushes exactly as today.

### Custom tools

- `hubzoid.learnings.read_text(hub_dir, path)` returns a hub file with the
  approved learnings applied: what the agent itself reads. A custom tool
  that reads a knowledge file straight from disk uses it to see newly
  approved rules.

### Bugs

- Channel keys are read the way every other setting is (environment and the
  secret store, then `.env`). The edge forwards `/webhooks/<hub>/...` without
  needing the keys and never reads a hub's secret.
- The edge's monitor uses only the edge's own alert settings. With none it
  says so once and carries on.
- A child log line that is a JSON object passes through as valid JSON.

### Two copies of one hub

- Restart recovery for reply sending and the start of a Dreaming run take a
  claim in the database, so a second copy cannot disturb or repeat them.
- `docs/DEPLOYING.md` lists each piece and says what happens when two
  copies of one hub overlap, and gives the deploy order that uses it.

## Scope and non-goals

- Hubzoid does not merge pull requests and does not deploy.
- No promise of zero downtime. The edge stays one copy. MCP sessions
  reconnect. A release with a contracting migration is not overlapped.
- Opening a pull request is GitHub only for now.
- The `HUBZOID_LEARNINGS_*` names stay. No rename.
- A task that skips review and writes straight into the files is not part
  of this. Learnings stay reviewed.
- Hubs in a Git checkout keep today's schedule commit and push.

## Open questions

- **Between the merge and the next deploy.** A hub restarted on the old
  image gets the old files back. A scheduled run that starts from them is
  then left out as "changed since". The docs say to deploy after a publish
  merges. Whether Hubzoid should put waiting files back at start is not
  decided.
- **The label name** `hubzoid` is fixed for now. A setting can follow if a
  repository needs another.

## Definition of done

Observable on a test hub with no Git checkout, pointed at a real repository
that holds two hubs:

1. An approved learning lands on that hub's own publish branch, and a pull
   request is opened for it (GitHub API calls checked against a stub).
2. A second hub publishing to the same repository leaves the first hub's
   branch untouched.
3. A scheduled task with `commit:` finishes Done and its file reaches the
   publish branch. A file changed in the repository meanwhile is left out
   and reported.
4. A second start while a publish runs does not repeat it.
5. With channel keys only in the secret store the webhook route answers
   from the hub, and the edge never asks for a hub's secret.
6. Two copies of one hub: one runs the scheduled job, both answer chat.
7. The focused tests pass, and the 2.2.0 checks stay green.
