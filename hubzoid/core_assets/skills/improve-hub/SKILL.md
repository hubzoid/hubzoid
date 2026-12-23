---
name: improve-hub
description: Find out how this agent could get better from how it was really used (corrections, thumbs down, recent chats) and propose the changes as learnings for a person to approve. Use when someone asks to improve the agent, review its mistakes, or "suggest improvements now".
---

# Improve this agent from how it was used

Only someone who reviews learnings or manages this agent can do this. Nothing
you do here changes the agent by itself: every change is a suggested learning
that a person approves.

1. Call `run_dreaming` with `dry_run: true` first. Tell the person what it
   would read (how many chats and signals) and how many model calls a real run
   makes. Show the progress lines, such as "prices: strength 62, needs 70".
2. If they want to go ahead, call `run_dreaming` with `dry_run: false`. Add
   `focus` when they named a topic.
3. Report what came back in plain words:
   - each proposed learning with its number and title, and that it waits for
     review in Settings, Learnings;
   - each question for a reviewer, which they can answer in one line;
   - "not enough evidence" with the progress lines, when nothing qualified.
4. When they ask why something was not proposed, call `explain_dreaming` with
   the topic and say what it needs: more incidents, more people, a team
   member's own words with the right fact, or new evidence after a rejection.

Never quote a person's words from the chats and never name who said what.
