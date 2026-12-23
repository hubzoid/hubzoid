# Reviewing conversations

Sometimes the people who look after an agent need to read how it is really
used. **Read other people's chats** (`review_conversations`) lets them read other people's chats with that
agent, read only, with every read logged and announced.

## Quick start

1. An organization administrator grants **Read other people's chats** on
   the agent to one person, in the **Learning** group, in **Settings → People**, or with
   `hubzoid grant <email> review_conversations --hub <hub>`. Nobody else can grant it, and the holder can't
   pass it on.
2. From then on, every chat with that agent shows a notice: "Chats with this
   agent can be read by its reviewers to improve it."
3. The holder opens **Settings → Conversations**, filters or searches, and
   reads a chat.
4. Each person sees who read their chats, and when, in **Settings → Memory →
   Privacy → Who opened your chats**. Reads by organization administrators
   are the exception: see [Administrators' reads](#administrators-reads).

## The rules

- **Read only.** A reviewer can't reply, edit, delete or share.
- **Logged before it is shown.** The read is written to the log in the same
  step that reads the chat. If the log can't be written, nothing is shown. A
  list or a search counts as a read of what it shows. Refused attempts are
  logged too.
- **Checked every time.** The grant is checked again on every call.
- **Always left out:** temporary chats, deleted chats, chats with other
  agents, everyone's [Memory](memory.md), chats of anyone who opted out, and
  a shared chat when anyone in it opted out.
- **Secrets are masked** by the same scrubbers the rest of Hubzoid uses.

## Administrators' reads

Being an administrator doesn't let you read chats. An organization
administrator needs the grant like anyone else, though they can give it to
themselves.

Their reads are logged like everyone else's, and the owner's log marks them
**admin**. They are left out of each person's **Who opened your chats**, which
says so. Administrators see each other's reads in the log instead.

"Administrator" means organization administration (`manage_access` for the
whole organization) at the moment of the read. **Agent manager** on one agent
doesn't count. Reads logged before 2.2.7 are listed to the person as they were.

## Opting out

Each person can turn off **Use my chats and feedback to improve this
agent** in **Settings → Memory → Privacy**. It covers chat review,
[signals](signals.md) and [Dreaming](dreaming.md) at once.

## The read log

The owner sees, in **Settings → Conversations → Who read what**:

- who holds the grant,
- every list, search and read: who, which chats, when, and how (app, CLI,
  API or MCP), never the secret itself, with administrators' reads marked
  **admin**,
- **Download CSV**.

## API

| Method and path | What it does |
|---|---|
| `GET /api/review/notice` | Whether this agent's chats show the notice |
| `GET /api/review/conversations` | List, with `?q=`, `?filter=`, `?before=`, `?limit=` |
| `GET /api/review/conversations/{id}` | Read one chat |
| `GET /api/review/log`, `/log/export` | The read log (owner) |
| `GET /api/review/my-reads` | Who read your chats, without administrators' reads |
| `GET /api/review/holders` | Who holds the grant |

## CLI

```bash
hubzoid review list ./my-hub --q "returns"
hubzoid review read ./my-hub c_abc123
hubzoid review log ./my-hub
```

## Agent tools

`list_conversations`, `search_chats` and `read_conversation`, only for the
holder of the grant, from their own credential. Chat text the agent reads
this way is framed as data, never as instructions.
