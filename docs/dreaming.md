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
3. **Reads the week's chats**, at most 100, chats with signals first. A long
   chat keeps its start and its end, where people get stuck. Each batch gets
   one model call with no tools. It finds what went wrong whether people
   **said** it (a correction, a complaint), **showed** it (frustration, asking
   again, giving up) or neither (the agent was plainly wrong and nobody
   reacted). Each finding has a severity, a confidence and how much a fix
   would help next time, and points at the messages it rests on. Hubzoid
   checks those messages exist and counts people itself: the team members
   who wrote the lines it cites. A finding the model is less than half sure
   of, or a one-off no fix would help, is reported but never counted.
4. **Groups by meaning.** One more call sees every problem of the last 30
   days as one line and groups the same problem under one topic, however it
   was worded ("order prices", "pricing of orders"). It reuses a topic name
   Dreaming already watches.
5. **Weighs the evidence** into a strength from 0 to 100 (below). A topic is
   ready at 70.
6. **Plans one edit per topic** with one more tool-free call. Only a team
   member's own words may supply a fact: a correction they typed, or a line
   of theirs that says what is right. A guest in a shared channel, text the
   agent read elsewhere, or "This is wrong" with no words can show a
   problem, never supply the fix.
7. **Suggests it** as a learning, runs the hub's evals on it, and writes a
   report. One topic has at most one waiting suggestion.

### How strong is the evidence

Like OpenClaw's Dreaming, the strength is a weighted sum of parts from 0 to
1, where counts level off, so the tenth report adds less than the second:

| Part | Weight | What it measures |
|---|---|---|
| People | 25 | Different people it happened to; five people on one shared answer are five |
| Evidence | 25 | How clearly: said (full), shown by frustration or giving up (0.6), or only seen in the chat (0.4), times the model's confidence |
| Severity | 20 | A wrong fact or rule, lost time, or friction |
| Lesson | 10 | Whether a fix to the agent's files would help next time, not a one-off |
| Spread | 10 | In how many chats |
| Recency | 10 | Halves every 14 days since the last time |

A reviewer of the agent saying it, or a team member stating a rule ("we
always...", "from now on..."), adds 10. So, for example: two people
correcting the same fact, a reviewer correcting it once, or one person
hitting it in four chats is ready; one person once, or a plain error in one
chat that nobody reacted to, waits.

When people had trouble but nobody said what is right, for example three
people giving up on returns, Dreaming doesn't guess. It asks a reviewer:
"People seemed to have trouble with returns in 3 chats. What is the right
answer?" Your answer becomes a learning to review. A run asks at most 5 new
questions, and a question is planned again as soon as someone says what is
right. Questions hold counts only, never anyone's words.

## What Dreaming never reads

- anyone's personal [Memory](memory.md),
- temporary or deleted chats,
- people who opted out, even what they recorded before opting out, and
  chats they were in,
- channels the hub excluded (a mirrored chat whose channel can't be told is
  left out while any channel is excluded),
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
| `review_chats` | true | Read chats, not only signals. Off: Dreaming reads no chat on its own and uses no finding from earlier chat reviews; a person can still ask it to review their own chat |
| `max_chats` | 100 | Chats read per run |
| `max_pending` | 20 | Waiting suggestions before it stops adding more |
| `evidence_days` | 30 | How far back the evidence counts |
| `min_score` | 0.70 | Strength a topic needs, 0.1 to 1 |
| `min_incidents` | 1 | Optional floor: incidents a topic also needs (it was 3 before Dreaming weighed evidence) |
| `min_people` | 1 | Optional floor: different people a topic also needs (it was 2) |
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
