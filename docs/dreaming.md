# Dreaming

Dreaming is a weekly run where the agent reads how it was really used and
suggests how to get better. It suggests [learnings](learnings.md). It never
applies anything. A person approves or rejects each one.

Dreaming spends model calls, so it is **off** until the owner turns it on.

## Quick start

1. Use the agent as usual. Corrections and ratings become
   [signals](signals.md).
2. Once there are enough signals (10 by default), the owner sees one line
   in **Settings → Learnings**, for example "10 corrections from 2 people
   this month."
3. Tap **Turn on Dreaming**. Or:

   ```bash
   hubzoid learning set ./my-hub dreaming on
   ```

4. Tap **Preview** first, in the **Dreaming** tab. It says how many model
   calls a run would use, and makes none. The **Run weekly** switch on the
   same card turns the weekly run on or off (administrators).
5. **Run now**, or wait for the weekly run. Its suggestions wait in
   **To review**, with their evidence. On **Learnings**, the **From Dreaming**
   filter shows only these.
6. **Open** a past run to see what it read, what it found and what it did,
   with each topic's corrections and people against the bar, and a link to
   the chat. **Suggest** on a topic starts a learning about it yourself.
   Once its learning is approved, a topic is done: it leaves the topics being
   watched, and comes back only after a new correction.

## What one run does

1. **Counts what is new** since the last run. Nothing new means no model
   call.
2. **Collects signals**: corrections, thumbs down, regenerates, undos and
   rejected actions.
3. **Reads the week's chats**, at most 100, chats with signals first. Each
   batch gets one model call with no tools. It returns findings, like "wrong
   answer" or "asked twice", each pointing at the messages it rests on.
   Hubzoid checks those messages exist and counts people itself.
4. **Groups by topic** and applies an evidence gate. By default a topic needs
   3 incidents from 2 different people in 30 days (2 from the owner on a
   one-person hub).
5. **Plans one edit per topic** with one more tool-free call. Only a team
   member's own words may supply a fact.
6. **Suggests it** as a learning, runs the hub's evals on it, and writes a
   report. One topic has at most one waiting suggestion.

When people had trouble but nobody said what is right, for example three
thumbs down on returns with no comment, Dreaming doesn't guess. It asks a
question: "People had trouble with returns (3 times) but nobody said what is
right. What should knowledge/returns.md say?" Your answer becomes a learning
to review.

## What Dreaming never reads

- anyone's personal [Memory](memory.md),
- temporary or deleted chats,
- people who opted out, even what they recorded before opting out,
- channels the hub excluded,
- tool arguments, tool results and attachments.

Secrets are masked before anything reaches the model.

## Who can do what

| Action | Who |
|---|---|
| Turn it on or off | An organization administrator |
| Run now, Preview, Stop, answer questions | Reviewers and managers |
| Approve what it suggests | The same reviewers as any learning |

## Why wasn't something suggested?

```bash
hubzoid dreaming explain ./my-hub delivery
```

It shows the signals and findings for that topic, how close they came to the
gate, and what was missing.

## Settings

In the `learning.dreaming` block of `hubzoid.yaml`:

| Key | Default | Meaning |
|---|---|---|
| `schedule` | `weekly` | `weekly`, `daily` or a cron line. It runs only while the hub is idle |
| `suggest_after` | 10 | Signals before the owner sees the nudge |
| `review_chats` | true | Read chats, not only signals |
| `max_chats` | 100 | Chats read per run |
| `max_pending` | 20 | Waiting suggestions before it stops adding more |
| `evidence_days` | 30 | How far back the gate looks |
| `min_incidents` | 3 | Incidents a topic needs |
| `min_people` | 2 | Different people a topic needs |
| `max_model_calls` | 40 | Model calls per run, including the eval check |
| `model` | the agent's model | A different model for Dreaming |

After a rate limit, Dreaming pauses and tries again later.

## API

| Method and path | What it does |
|---|---|
| `GET /api/dreaming` | On or off, schedule, last and next run, the nudge |
| `POST /api/dreaming/run` | `{"dry_run": true}`, or `{"since_days": 90, "focus": "delivery"}` |
| `GET /api/dreaming/runs`, `/runs/{id}` | Runs and their reports |
| `POST /api/dreaming/runs/{id}/cancel` | Stop a run |
| `GET /api/dreaming/explain?topic=delivery` | Why something was or wasn't suggested |
| `POST /api/dreaming/questions/{topic}` | Answer a question: `{"text": "..."}` |
| `POST /api/dreaming/review-chat` | Review one of your own chats now: `{"conversation_id": "..."}` |

## CLI

```bash
hubzoid dreaming status ./my-hub
hubzoid dreaming run ./my-hub --dry-run
hubzoid dreaming run ./my-hub --since 90d --focus delivery
hubzoid dreaming explain ./my-hub delivery
```

## Agent tools

`dreaming_status`, `run_dreaming` and `explain_dreaming`, for reviewers and
managers.
