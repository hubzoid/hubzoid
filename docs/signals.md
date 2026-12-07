# Signals, offers and "Based on"

Signals are small hints about how an answer went: a correction, a thumbs
down, a regenerate, an undo, a rejected action. They cost no model calls.
Reviewers and [Dreaming](dreaming.md) read them to find what to improve.

A signal never changes the agent by itself. Only an approved
[learning](learnings.md) does.

## Quick start

Signals and offers are on for every hub.

1. The agent answers: "Orders over 10,000 need a second check."
2. You reply: "That's wrong, it's 5,000 now."
3. The agent notes a correction, with your own words as the note. Under
   the answer, one quiet line asks: **Suggest this to the team?**
4. Tap **Suggest** to send it to a reviewer, or ignore it and keep typing.
   The correction is recorded either way.

## Kinds of signal

| Kind | When it is recorded |
|---|---|
| `correction` | You correct an answer, or tap **Report as wrong** |
| `rating_down`, `rating_up` | Thumbs down or up on an answer |
| `regenerate` | You ask for the answer again |
| `undo` | You undo something the agent saved |
| `rejected` | You reject an action the agent asked to take |

A note keeps your own words, cleaned of secrets and invisible characters. A
note that held a key is dropped and the signal is kept.

## Offers

An offer is one quiet line under the answer when something is worth
keeping. It never blocks the chat. The agent proposes the exact text and
where it goes, and you tap once. No extra model call.

| Offer | Button | One tap does |
|---|---|---|
| **Remember this for you?** | **Keep** | Saves it to your [Memory](memory.md) |
| **Suggest this to the team?** | **Suggest** | Sends a learning to a reviewer |
| **Suggest this to the team?** | **Add** | Shown instead of **Suggest** when you review learnings, it is about `knowledge/` and the words were your own. Your tap approves it, and the line says "Everyone using this agent gets it." |

The tap is tied to that exact text, to you and to that message. A double tap
does nothing twice. An API key can't tap. No offers in scheduled runs, while
the **Offers in chat** setting is off, when Memory (for you) or Learnings (for the team) is off, after you turn them off for yourself,
or beyond three per chat
(`learning.offers_per_chat`).

## Based on, and Report as wrong

Under each answer, **Based on** lists the hub files and approved learnings
the answer used. Next to each, **Report as wrong** records a correction tied to
that file. When the file holds a learning, a reviewer sees the correction on
it and can retire it.

## Who sees what

| Person | Sees |
|---|---|
| You | Your own signals, and can remove any of them |
| A reviewer | Everyone's signals. Without **Read other people's chats**, and not a manager, no names, no notes and no chat links |
| A manager | Everything, with chat links only with **Read other people's chats** |

## Opting out

In **Settings → Memory → Privacy**, each person has two choices, both on
by default:

- **Use my chats and feedback to improve this agent**. Turned off, nothing
  new is recorded, Dreaming leaves out what was recorded before, and their
  chats leave [chat review](reviewing-conversations.md).
- **Offer to remember useful things**. Turned off, the agent stops showing
  offers to them.

```bash
hubzoid signals opt-out ./my-hub --signals off
hubzoid signals opt-out ./my-hub --offers off
```

The API is `GET` and `PUT /api/signals/opt-out` with
`{"signals": true, "offers": true}` (true means opted out).

## Deleting and erasing

- Deleting a chat removes its signals, offers and read records, and withdraws
  learnings still waiting that came from it.
- Signals, offers and read logs are kept for 180 days
  (`learning.retention_days`).
- The owner can erase one person's data on an agent: their chats, their words
  in other chats, ratings, memories, signals, offers and suggestions that were
  never approved. **Preview** shows what would go first. Their account and
  approved learnings stay. The erasure is also kept outside the database, so
  restoring an older backup doesn't bring the data back.

```bash
hubzoid data erase ./my-hub ana@example.org --dry-run
hubzoid data erase ./my-hub ana@example.org
```

## API

| Method and path | What it does |
|---|---|
| `GET /api/signals` | Signals you may see |
| `DELETE /api/signals/{id}` | Remove one of yours (or any, for a manager) |
| `GET`/`PUT /api/signals/opt-out` | Your opt-out |
| `GET /api/messages/{id}/based-on` | What an answer used |
| `POST /api/messages/{id}/wrong` | This is wrong: `{"path": "knowledge/pricing.md", "note": "..."}` |
| `POST /api/offers/{id}/accept`, `/decline` | Tap an offer |
| `POST /api/review/erase` | Owner only. `{"email": "..."}` previews, add `"confirm": "erase <email>"` to erase |

## CLI

```bash
hubzoid signals list ./my-hub
hubzoid signals remove ./my-hub 42
```

## Agent tools

`note_correction` (records a correction with your quoted words),
`offer_to_keep` (shows an offer card) and `list_signals` (for reviewers). Text
the agent reads back from signals is framed as data, never as instructions.
