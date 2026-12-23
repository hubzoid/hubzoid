# Dreaming judges evidence instead of counting it

Status: final plan, after Codex's review of plan v1 (see "After the plan
review" at the end). Builds on Hubzoid 2.2.7 (PR 226).

## Problem

Dreaming suggests a learning only when one topic reaches **3 incidents from 2
people in 30 days** (`min_incidents`, `min_people`, `readiness()` in
`hubzoid/dreaming/service.py`). Running the real `incidents()` and `gate()` on
worked cases:

| Case | Today |
|---|---|
| 5 people, each corrects it once in their own chat | suggests |
| 5 people correct the same answer in one shared chat | waits (one answer is one incident) |
| 5 people, 5 chats, the model labels the topic 5 ways | waits (5 topics, each seen once) |
| 1 person corrects it 10 times on a team hub | waits forever |
| The agent is plainly wrong in 6 chats, nobody pushes back | nothing recorded |

Causes:

1. Topics match on the first four words of a free label (`_topic()`). The
   review labels each batch of 10 chats separately, so one problem gets many
   names. A real run showed 17 topics, each "corrected once, by one person".
2. Only 4 of 8 finding kinds count, and only when the cited lines include a
   team member's own words. The review prompt says "only report what a person
   said or did shows", so implied frustration and plain errors are dropped.
3. A team member who says "no, it's 5,000" in the chat (without the correction
   tool) is a finding, but `plan()` treats findings only as hints, so the
   result is a question even though the fact is in their words.
4. Long chats are cut at about 6,000 characters from the start, which drops
   the end, where people give up.
5. The bar is a fixed count. It has no notion of who said it (a reviewer's
   correction counts the same as anyone's), how serious it is, or how clear.

## What peers do (read from source)

| | Starts | Judged by | Bar |
|---|---|---|---|
| Agno learned knowledge (`agno/learn/stores/learned_knowledge.py`) | each reply, or agent's choice | the model: non-obvious, reusable, actionable, durable; "when in doubt, don't save"; dedupe by search first | one conversation; a stated org rule on first mention |
| Mastra observational memory | every 30,000 tokens | observer model writes priority-tagged notes; reflector consolidates | none (summarises everything), per person |
| OpenClaw Dreaming (`memory-core`) | nightly | weighted score of normalised parts: relevance .30, frequency .24, query diversity .15, recency .15 (half-life 14 days), consolidation .10, concept richness .06; `log1p` saturation | score >= 0.75 and 3 recalls from 3 queries |
| Hermes background review | every 10 tool steps | the model; frustration ("stop doing X", "too verbose") is a first-class signal; any one signal warrants action | one signal; edits skills directly |

Take from them: Hermes's implied-signal reading, Agno's "is this a reusable
lesson" judgment and dedupe against what is known, Mastra's observer then
reflector split, OpenClaw's transparent weighted score with saturation and
recency decay. Keep what is Hubzoid's own: one agent serves a team, so a
person approves every change and only a team member's words supply a fact.

## Design

### 1. Read (changed)

`chats_to_review()` keeps the head and the tail of a long chat (first 2,000
and last 4,000 characters of scrubbed text, with a "[... n lines left out
...]" marker) instead of the first 6,000. Signals first, newest next, as
today, up to `max_chats`.

### 2. Review each batch (changed prompt and schema)

One tool-free call per 10 chats, as today. The prompt asks the model to find
problems whether people **said** them, **showed** them, or neither:

* `evidence`: `stated` (a person corrected or complained), `implied`
  (frustration, rephrasing the same ask, "never mind", giving up, abandoning
  mid-task), or `observed` (the agent was plainly wrong, contradicted itself
  or failed, with no reaction).
* `severity` 1 to 3: 3 a wrong fact, rule or number, or an action that could
  do harm; 2 the person was blocked or lost time; 1 style or friction.
* `confidence` 0 to 1.
* `lesson` 0 to 1: would fixing the agent's files help next time
  (reusable, actionable), or was it a one-off (Agno's test).
* kinds widen to add `frustration` and `wrong_style`.

Hubzoid still checks every cited message is in the batch and in one chat,
stores no names and no quotes, and drops anything else. A finding is an
incident when the model is at least 0.5 sure, its lesson is at least 0.3,
and it rests on a person (`stated` or `implied` with a team member's line) or
is `observed` with severity 3. Migration `op_0102` adds nullable `evidence`,
`severity`, `confidence`, `lesson`, `rule`, `fact_ids_json`, `people_json`,
`reviewer` and `occurred_at` columns to `hz_dream_findings` (expand only).

### 3. Group by meaning (new, the reflector)

One tool-free call per run (chunks of 150 items) sees every item in the
window as one line: new and stored findings (`f<id>`: kind, label, summary)
and signals with a topic (`s<id>`: kind and label, never the person's note),
plus the open topic names in `hz_dream_topics` and the hub's unlocked
`knowledge/**/*.md` notes. It returns issues:
`{topic, item_ids, file, lesson}`. The topic reuses an open name when it is
the same problem. Hubzoid validates ids, keeps unassigned items under their
own label, normalises topics with `_topic()` (Unicode letters kept), feeds
each chunk's new names into the next chunk, leaves an item that two groups
claim under its own label, persists the canonical topic on stored findings
so later runs stay consistent, and treats `file` as a hint only when it is
one of the listed notes. A dry run makes no call and groups by label as today.

### 4. Score (replaces the fixed count)

Per issue, over `evidence_days` (30), with `sat(x, k) = log1p(x) / log1p(k)`
capped at 1:

| Part | Weight | Value |
|---|---|---|
| people | .25 | `sat(distinct people affected, 5)`; each person on a shared answer counts |
| evidence | .25 | `sat(sum of evidence weight x confidence, 6)`; stated 1.0, implied .6, observed .4, bare thumbs down or regenerate .6 |
| severity | .20 | highest severity / 3 (signals without a finding: 2) |
| lesson | .10 | the grouping call's lesson value, else the average of the findings' values (1 for signals alone) |
| spread | .10 | `sat(distinct chats, 5)` |
| recency | .10 | `0.5 ** (days since latest / 14)` |
| authority | bonus .10 | a reviewer of the agent corrected it, or a team member stated a rule ("we always", "our policy") |

Ready when `score >= min_score` (default **0.70**, a setting). Old
`min_incidents` and `min_people` stay as optional floors (default 1); a hub
that set them keeps its stricter bar. One-person hubs need no special rule
(people saturates lower but authority applies to the owner).

Worked (recent, lesson 1, confidence 1 unless said):

| Case | Score | Result |
|---|---|---|
| 5 people once each, wrong fact | 0.98 | suggest |
| 5 people correct one answer in a shared chat, wrong fact | 0.92 | suggest |
| 2 people, wrong fact | 0.76 | suggest |
| a reviewer once, wrong fact | 0.72 | suggest |
| 1 person in 4 chats, blocked | 0.73 | suggest |
| 3 thumbs down from 3 people, no comment | 0.74 | question |
| 3 thumbs down from 2 people, no comment | 0.696 | waits (compared before rounding) |
| 3 people visibly frustrated (implied, 0.8), no fact | 0.72 | question |
| plain error in 6 chats, nobody reacted (observed, 0.8) | 0.89 | question |
| 2 people, blocked | 0.69 | waits |
| 1 person once, wrong fact | 0.62 | waits |
| plain error in 1 chat, nobody reacted | 0.57 | waits |
| 1 person once, style, lesson 0.5 | 0.44 | waits |

`readiness()` returns `score`, `need_score`, `parts` and `reasons` (short
words, e.g. "3 people", "a reviewer said it", "a wrong fact") next to the
existing `seen` and `people`, and sets `need_seen`/`need_people` to the
floors. `gate()` says it in words: "pricing: strength 76, needs 70 (2 people, a
wrong fact)".

### 5. Suggest or ask (changed)

For a ready issue, as today one waiting suggestion per topic, and
`max_pending` still pauses:

* Facts come from correction notes **and** the team lines a `stated` finding
  names in `fact_ids` (read live at plan time, only while the chat passes the
  same eligibility check as a review, and only lines that are still a team
  member's own words). Model summaries stay hints. A note Hubzoid generated
  ("Reported X as wrong") is no one's words.
* Target file: the files the answers read first; the grouping call's note
  only after them.
* No fact: a question for a reviewer built from counts and kinds only ("People
  seemed to have trouble with refunds in 4 chats. What is the right
  answer?"), never the model's wording. At most 5 new questions a run. An
  open question is planned again once someone states the answer.
* The `why` line uses the reasons, not "Seen 3 times by 2 people".

### 6. Page

The topics table shows a Strength bar on a fixed 0 to 100 scale with a mark
at the bar, the reasons under it, and "Seen n · m people". "Close to the
bar" means within 10 points and at most one short of any floor. The bar hint becomes "Dreaming
suggests a learning when the evidence is strong enough: who raised it, how
clearly, how serious and how often." A run summary from 2.2.7 still renders.

## Unchanged safeguards

Every suggestion waits for a person. Facts only from team members' own
words; `unknown` or outside text can show a problem, never a fact. Never
read: Memory, temporary or deleted chats, people who opted out, excluded
channels, tool arguments, results, attachments. No names or quotes stored.
`max_model_calls` (40) and `max_pending` (20). Cost: one more call per run.

## Tests

Extend `tests/test_dreaming.py`: the five cases above; grouping merges labels
and persists them; a stated finding's team line becomes a fact; implied-only
evidence becomes a question; a hub with `min_people: 2` set keeps that floor;
dry run makes no call; scores and reasons on `readiness()`; tail of a long
chat is read.

## Risks

* Grouping can merge two different problems. Mitigation: item ids are
  checked, the plan step sees the evidence, and a person reviews.
* More findings means more questions. Mitigation: the threshold, `lesson`,
  and `max_pending`.
* Weights are a guess. They are constants in one place, documented, and the
  run report shows the parts, so they can be tuned from real runs.

## After the plan review

Codex reviewed plan v1 (summary in `dreaming-logic/codex-plan-review.md`). It
agreed with the direction and found 7 serious gaps. What changed:

| Point | Change |
|---|---|
| Facts could come from any cited line | Facts only from `fact_ids` on a `stated` finding, checked to be cited team lines, read live |
| Slack guests counted as team | A line is `team` only when the author is a hub account and the words are their own; guests can show a problem, never a fact |
| Privacy checks differed by path | One `eligible_chats()` check for review, stored findings, fact lines and answers: live, nobody in it opted out, channel not excluded (mapped through the channel's threads); chat review off means stored findings and chat lines are not used |
| Model wording in questions | Questions built from counts and kinds only |
| A finding the model doubted still counted | `confidence < 0.5` or `lesson < 0.3` is reported, never counted |
| Unstable grouping | Unicode topics, names carried across chunks, double-claimed items keep their label |
| File hint outranked evidence | Evidence paths first; hint only for an unlocked note |
| Shared chat credited to the owner | People are the authors of the cited team lines |
| Window used review time | `occurred_at` from the cited messages; the same finding is not stored twice |
| Incident key ignored topic | Key is topic and message; two problems in one answer stay two |
| Answer and explain ignored findings | Both include stored findings; an open question is re-planned when a fact arrives |
| Legacy rows read as `stated` | Read as `implied`, confidence 0.8, no facts |
| Cost | Grouping calls counted per 150 lines in a dry run; at most 5 questions a run; fact lines fetched by id |
| Branches and long messages | The branch the person last saw; a long message keeps its start and end |
| Rounding | Full precision decides; the page floors for display |

Deferred, and why:

* **Stable issue ids** across runs. Open topic names are fed back into the
  grouping, which covers the common case; a real id needs its own table.
* **Deletion linkage** from a question or learning back to the chats behind
  it. Questions now hold no chat wording, and learnings are approved text.
* **Persisted signal assignments.** Signals are regrouped each run.

## After the code review

Codex reviewed the build (commit 0c65d77). It found the score arithmetic and
the migration upgrade correct, and 6 High, 11 Medium and 4 Low points. Fixed:

| Point | Change |
|---|---|
| A removed collaborator who opted out still read | Eligibility also checks everyone who ever wrote or edited a line in the chat |
| Slack history entering through a correction note | `note_correction` keeps the note only when the person typed the turn and nothing came in from outside; otherwise the correction counts without words |
| Excluded channels failed open | A mirrored chat whose connection can't be found is left out while any channel is excluded |
| Secret cut by clipping | The whole message is masked before it is clipped |
| Model wording in topics | The review asks for topics with no names, numbers or private details, and the topic goes through the same text check as a summary (see the limit below) |
| Two problems on one answer stored once; a later correction lost | A stored finding is the same only with the same kind and the same messages |
| Branch | The branch the owner last looked at (`hz_chat_views`), else the newest |
| An editor got the author's authority | The editor is who wrote the words |
| A reviewer asking got the bonus | Only someone whose line states the answer gives authority |
| A rating with no subject stayed apart | It joins a finding on the same answer |
| Old evidence supplied facts | Only incidents inside `evidence_days` are planned from |
| The question cap blocked edits | The cap holds back only topics with no fact |
| Preview undercounted grouping | The preview counts stored findings too |
| `min_score: .nan` weakened the bar | A non-finite value keeps the default |
| Page | An `unknown` topic is never "close"; a missing floor is named |
| Fact lines | Fetched by id |
| Downgrade dropped columns | Forward-only, like `op_0100` and `op_0101` |
| Display | The score shown rounds down and the bar shown rounds up, so a shown pass is a pass |

Kept as is, and why:

* **Asking Dreaming to review your own chat while `review_chats` is off.**
  This is 2.2.7 behaviour: a person asks for it on their own chat. Turning
  chat review off stops Dreaming reading chats on its own and stops it using
  earlier chat findings. A one-line change makes the switch absolute if
  wanted.
* **Topics can still carry words from a chat.** The text check removes secrets,
  not names. Topics already show on the Dreaming page as they did in 2.2.7.
  A stronger fix is a fixed list of subjects, which is a product change.
* **Answer and explain don't see this run's grouping** (file hint, lesson).
  They see stored findings under their grouped topic. Keeping the grouping
  needs the stable issue ids deferred above.
* **The planner sees model summaries next to facts.** The prompt says they are
  never a source of facts, and a person approves every suggestion.
