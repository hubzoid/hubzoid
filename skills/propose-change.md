---
name: propose-change
description: Write the short proposal for a bigger or design-level Hubzoid change, then open the PR: a draft PR with the proposal on top of the code when there is code, or a proposals/ file alone when the person wants agreement before any code. Use when someone wants a bigger change and there is no proposal yet, or hands you a draft to file.
---

# propose-change

Write a short proposal for a change and open the PR. Keep it light.

## 0. Pick the lane

See the three lanes in [`CONTRIBUTING.md`](../CONTRIBUTING.md):

- **Small fix or clear feature** (typo, doc, a scoped bug with a test, a feature
  that follows an existing pattern). No proposal. Make the change and open a PR
  with `git commit -s`. This skill stops here.
- **Bigger or design-level change, and there is code**, even rough or half done.
  The proposal goes at the top of the description of one **draft** PR, with the
  code below it. Do the interview, then open the draft PR in step 4.
- **The person wants agreement before anyone writes code.** The proposal is a
  `proposals/` file and the PR holds only that file.

If the person has working code, never hold it back to send a proposal alone.

## 1. Interview — one question at a time

Never batch, never present a form. Walk the template sections in the person's own
words:

- **Problem** — what goes wrong today? The last time it happened.
- **Why now** — why this, now?
- **What should happen** — the behaviour they want, plainly.
- **Scope and non-goals** — what is deliberately out.
- **Definition of done** — how we'd know it's right, something observable.

**Never invent detail.** If they can't answer something, write it down as an open
question. A thin idea with honest gaps is a useful proposal. An inflated one is
not.

## 2. Write it

For a draft PR, write the proposal as the top of the PR description, under a
`## Proposal` heading (the PR template has one): a few lines each for the
problem, what should happen, scope and non-goals, and open questions. Add it as
a `proposals/` file in the same PR too only if the reasoning is worth keeping
after the PR merges.

For a proposal alone, copy `proposals/TEMPLATE.md` to
`proposals/YYYY-MM-DD-<slug>.md` (today's date; slug from the title, lowercased
and hyphenated). Show them the full path before writing.

Either way, write their meaning, not an embellished version.

Keep the house style: short sentences, concrete nouns, lead with the answer, no
marketing tone.

## 3. Read it back

Judge whether it's genuinely clear: is the problem concrete, does "what should
happen" describe behaviour rather than restate the problem, is the definition of
done observable, where could two readers diverge? Ask the person about any real
gap, fold in the answer. Stop when it's either complete or honestly incomplete
with the gaps named.

## 4. Open the PR — ask first

Opening a PR is outward-facing. Ask, then open the one that fits the lane.

A draft PR with the code (the proposal is the top of the body):

```
git checkout -b <area>/<slug>
git add <the work>
git commit -s -m "<area>: <what it does>"
git push -u origin <area>/<slug>
gh pr create --draft --title "<area>: <what it does>" --body-file <pr-body.md>
```

Tell them to mark it ready for review once the design is agreed and the code and
tests are finished.

A proposal alone:

```
git checkout -b proposal/<slug>
git add proposals/<file>
git commit -s -m "proposal: <title>"
git push -u origin proposal/<slug>
gh pr create --title "proposal: <title>" --body-file proposals/<file>
```

Only the one file. The document is the PR body.

## Must refuse to

- Write a proposal for someone who hasn't been interviewed.
- Fill a section from your own knowledge instead of asking.
- Open a PR without asking.
- Turn a small fix or a clear feature into a proposal — just send the change.
- Send a proposal alone when the person already has code. It goes in a draft PR
  with the code.

## After it's agreed

For a draft PR, the code is already there: finish it on the same branch and mark
the PR ready for review. For a proposal alone, nothing watches `main` once it
merges. A person runs `implement-proposal` against the merged document when they
want it built. Tell them that's the next step.
