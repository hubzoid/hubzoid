"""Tables for Memory, Learnings, signals, Dreaming and conversation review.

All of them live in the operational store (``db.operational_engine``), next to
``hz_hub_changes``, so every bridge of a deployment agrees on them. The schema is
migrations ``op_0100``, ``op_0101`` and ``op_0103``. Each row carries ``hub_id`` so agents sharing one database
stay apart.

Times are Unix seconds (float), as in the rest of the operational store.
"""
from __future__ import annotations

import time
from pathlib import Path

import sqlalchemy as sa

metadata = sa.MetaData()


def _id():
    return sa.Column("id", sa.Integer, primary_key=True, autoincrement=True)


# -- learnings -----------------------------------------------------------------------------
learnings = sa.Table(
    "hz_learnings", metadata,
    _id(),
    sa.Column("hub_id", sa.String(255), nullable=False, index=True),
    sa.Column("path", sa.String(500), nullable=False),          # hub-relative file the learning is about
    sa.Column("kind", sa.String(16), nullable=False),           # add | correct | remove
    sa.Column("title", sa.String(300), nullable=False),
    sa.Column("find_text", sa.Text),                            # correct / remove: the exact passage
    sa.Column("new_text", sa.Text),                             # add / correct: the text to put there
    sa.Column("why", sa.Text),
    sa.Column("level", sa.String(16), nullable=False),          # knowledge | manager
    sa.Column("status", sa.String(16), nullable=False),         # pending | approved | rejected | retired | expired | withdrawn
    sa.Column("revision", sa.Integer, nullable=False),
    sa.Column("digest", sa.String(80), nullable=False),
    sa.Column("proposed_by", sa.String(320), nullable=False),
    sa.Column("proposed_via", sa.String(24), nullable=False),   # chat | slack | mcp | api | cli | dreaming | offer
    sa.Column("source", sa.String(16), nullable=False),         # person | offer | dreaming
    sa.Column("origin", sa.String(16), nullable=False),         # own_words | context | outside | unknown
    sa.Column("conversation_id", sa.String(64)),
    sa.Column("message_id", sa.String(64)),
    sa.Column("decided_by", sa.String(320)),
    sa.Column("decided_at", sa.Float),
    sa.Column("note", sa.Text),
    sa.Column("end_date", sa.Float),
    sa.Column("flags_json", sa.Text),
    sa.Column("undoes", sa.Integer),                            # reverse / retire of another learning
    sa.Column("joined_into", sa.Integer),
    sa.Column("dream_run", sa.Integer),
    sa.Column("created_at", sa.Float, nullable=False),
    sa.Column("updated_at", sa.Float, nullable=False),
)

learning_revisions = sa.Table(
    "hz_learning_revisions", metadata,
    _id(),
    sa.Column("learning_id", sa.Integer, nullable=False, index=True),
    sa.Column("revision", sa.Integer, nullable=False),
    sa.Column("find_text", sa.Text),
    sa.Column("new_text", sa.Text),
    sa.Column("why", sa.Text),
    sa.Column("by", sa.String(320), nullable=False),
    sa.Column("at", sa.Float, nullable=False),
)

settings = sa.Table(
    "hz_learning_settings", metadata,
    sa.Column("hub_id", sa.String(255), primary_key=True),
    sa.Column("key", sa.String(64), primary_key=True),
    sa.Column("value", sa.Text, nullable=False),
    sa.Column("updated_by", sa.String(320)),
    sa.Column("updated_at", sa.Float),
)

# The activity log: small rows, insert only. The text stays on the item.
events = sa.Table(
    "hz_learning_events", metadata,
    _id(),
    sa.Column("hub_id", sa.String(255), nullable=False, index=True),
    sa.Column("at", sa.Float, nullable=False),
    sa.Column("actor", sa.String(320)),
    sa.Column("via", sa.String(24)),
    sa.Column("credential", sa.String(120)),                    # the credential's kind and reference, never the secret
    sa.Column("action", sa.String(48), nullable=False),
    sa.Column("kind", sa.String(24)),                           # learning | hub_change | setting | memory | signal | dreaming | review | erase | publish
    sa.Column("target", sa.String(120)),
    sa.Column("refused", sa.Integer, nullable=False, server_default="0"),
    sa.Column("detail_json", sa.Text),
)

publishes = sa.Table(
    "hz_learning_publish", metadata,
    _id(),
    sa.Column("hub_id", sa.String(255), nullable=False, index=True),
    sa.Column("state", sa.String(16), nullable=False),          # queued | running | pushed | committed | blocked | failed | nothing
    sa.Column("target", sa.String(500)),                        # where it went (remote name or "local"), no secrets
    sa.Column("branch", sa.String(255)),
    sa.Column("commit_sha", sa.String(64)),
    sa.Column("items_json", sa.Text),                           # [{kind, id, revision, digest, path}]
    sa.Column("problem", sa.Text),
    sa.Column("requested_by", sa.String(320)),
    sa.Column("started_at", sa.Float),
    sa.Column("finished_at", sa.Float),
    sa.Column("created_at", sa.Float, nullable=False),
)

# Where a chat message came from. Old messages have no row: unknown.
message_origin = sa.Table(
    "hz_message_origin", metadata,
    sa.Column("message_id", sa.String(64), primary_key=True),
    sa.Column("hub_id", sa.String(255), nullable=False),
    sa.Column("conversation_id", sa.String(64), index=True),
    sa.Column("author", sa.String(320)),
    sa.Column("via", sa.String(24)),                            # web | slack | whatsapp | mcp | api | workflow
    sa.Column("own_words", sa.Integer, nullable=False),         # 1 when the text is what the person typed
    sa.Column("outside", sa.Integer, nullable=False),           # 1 when outside content (a tool result, a file, a web page) had entered the chat
    sa.Column("shared", sa.Integer, nullable=False, server_default="0"),  # 1 in a shared channel: no Memory, no personal search
    sa.Column("at", sa.Float, nullable=False),
)

# -- memory (build 2) ---------------------------------------------------------------------
memories = sa.Table(
    "hz_memories", metadata,
    _id(),
    sa.Column("hub_id", sa.String(255), nullable=False),
    sa.Column("account_id", sa.String(255), nullable=False),
    sa.Column("email", sa.String(320), nullable=False),
    sa.Column("text", sa.Text, nullable=False),
    sa.Column("origin", sa.String(24), nullable=False),         # chat | app | api | mcp | slack | imported
    sa.Column("conversation_id", sa.String(64)),
    sa.Column("message_id", sa.String(64)),
    sa.Column("status", sa.String(16), nullable=False),         # active | replaced | deleted
    sa.Column("replaced_by", sa.Integer),
    sa.Column("revision", sa.Integer, nullable=False),
    sa.Column("created_at", sa.Float, nullable=False),
    sa.Column("updated_at", sa.Float, nullable=False),
    sa.Index("hz_memories_person", "hub_id", "account_id", "status"),
)

# -- signals (build 3) --------------------------------------------------------------------
signals = sa.Table(
    "hz_signals", metadata,
    _id(),
    sa.Column("hub_id", sa.String(255), nullable=False, index=True),
    sa.Column("kind", sa.String(24), nullable=False),           # correction | rating_down | rating_up | regenerate | undo | rejected
    sa.Column("account_id", sa.String(255)),
    sa.Column("email", sa.String(320)),
    sa.Column("conversation_id", sa.String(64)),
    sa.Column("message_id", sa.String(64)),
    sa.Column("run_id", sa.String(64)),
    sa.Column("surface", sa.String(24)),
    sa.Column("note", sa.Text),                                 # cleaned
    sa.Column("targets_json", sa.Text),                         # files and learnings the run read
    sa.Column("topic", sa.String(200)),
    sa.Column("status", sa.String(16), nullable=False),         # active | removed | purged
    sa.Column("created_at", sa.Float, nullable=False),
)

offers = sa.Table(
    "hz_offers", metadata,
    _id(),
    sa.Column("hub_id", sa.String(255), nullable=False, index=True),
    sa.Column("account_id", sa.String(255)),
    sa.Column("email", sa.String(320)),
    sa.Column("conversation_id", sa.String(64)),
    sa.Column("message_id", sa.String(64)),
    sa.Column("moment", sa.String(24), nullable=False),         # correction | preference | new_fact | repeated | gap
    sa.Column("path", sa.String(500)),
    sa.Column("kind", sa.String(16)),
    sa.Column("find_text", sa.Text),
    sa.Column("new_text", sa.Text),
    sa.Column("why", sa.Text),
    sa.Column("origin", sa.String(16)),                          # own_words | context: what the chat held when offered
    sa.Column("digest", sa.String(80), nullable=False),
    sa.Column("status", sa.String(16), nullable=False),         # offered | accepted | declined | expired | purged
    sa.Column("learning_id", sa.Integer),
    sa.Column("created_at", sa.Float, nullable=False),
    sa.Column("decided_at", sa.Float),
)

run_reads = sa.Table(
    "hz_run_reads", metadata,
    _id(),
    sa.Column("hub_id", sa.String(255), nullable=False),
    sa.Column("conversation_id", sa.String(64), index=True),
    sa.Column("message_id", sa.String(64), index=True),
    sa.Column("account_id", sa.String(255)),
    sa.Column("path", sa.String(500), nullable=False),
    sa.Column("sha", sa.String(64)),
    sa.Column("learnings_json", sa.Text),
    sa.Column("at", sa.Float, nullable=False),
)

optouts = sa.Table(
    "hz_signal_optouts", metadata,
    sa.Column("hub_id", sa.String(255), primary_key=True),
    sa.Column("account_id", sa.String(255), primary_key=True),
    sa.Column("signals", sa.Integer, nullable=False, server_default="0"),   # 1: no signals, no chat review
    sa.Column("offers", sa.Integer, nullable=False, server_default="0"),    # 1: muted
    sa.Column("updated_at", sa.Float, nullable=False),
)

# -- dreaming (build 4) -------------------------------------------------------------------
dream_runs = sa.Table(
    "hz_dream_runs", metadata,
    _id(),
    sa.Column("hub_id", sa.String(255), nullable=False, index=True),
    sa.Column("state", sa.String(16), nullable=False),          # queued | running | done | failed | cancelled
    sa.Column("dry_run", sa.Integer, nullable=False, server_default="0"),
    sa.Column("scope", sa.String(16), nullable=False),          # team | own_chat | since
    sa.Column("conversation_id", sa.String(64)),
    sa.Column("focus", sa.Text),
    sa.Column("requested_by", sa.String(320)),
    sa.Column("since", sa.Float),
    sa.Column("chats_read", sa.Integer, nullable=False, server_default="0"),
    sa.Column("model_calls", sa.Integer, nullable=False, server_default="0"),
    sa.Column("cost_usd", sa.Float, nullable=False, server_default="0"),
    sa.Column("summary_json", sa.Text),
    sa.Column("problem", sa.Text),
    sa.Column("started_at", sa.Float),
    sa.Column("finished_at", sa.Float),
    sa.Column("created_at", sa.Float, nullable=False),
)

dream_findings = sa.Table(
    "hz_dream_findings", metadata,
    _id(),
    sa.Column("hub_id", sa.String(255), nullable=False, index=True),
    sa.Column("run_id", sa.Integer, nullable=False),
    sa.Column("kind", sa.String(24), nullable=False),           # wrong_fact | missed_rule | failed_tool | gap | repeated_question | unclear
    sa.Column("topic", sa.String(200), nullable=False),
    sa.Column("summary", sa.Text, nullable=False),              # no names, no quotes
    sa.Column("conversation_id", sa.String(64)),
    sa.Column("message_ids_json", sa.Text, nullable=False),
    sa.Column("account_hash", sa.String(64)),                   # who, as a one-way hash, to count distinct people
    sa.Column("incident", sa.Integer, nullable=False, server_default="0"),  # 1 when it rests on a person's own words
    sa.Column("status", sa.String(16), nullable=False),         # open | used | purged
    sa.Column("created_at", sa.Float, nullable=False),
    sa.Column("evidence", sa.String(12)),                       # stated | implied | observed (op_0103)
    sa.Column("severity", sa.Integer),                          # 1 friction, 2 blocked, 3 wrong fact or harm
    sa.Column("confidence", sa.Float),                          # 0 to 1, the model's
    sa.Column("lesson", sa.Float),                              # 0 to 1: reusable, not a one-off
    sa.Column("rule", sa.Integer),                              # 1 when a team member stated a rule
    sa.Column("fact_ids_json", sa.Text),                        # their own lines that state the right answer
    sa.Column("people_json", sa.Text),                          # cited team authors, one-way hashes
    sa.Column("reviewer", sa.Integer),                          # 1 when a reviewer of the agent stated it
    sa.Column("occurred_at", sa.Float),                         # when the cited messages were written
)

dream_topics = sa.Table(
    "hz_dream_topics", metadata,
    sa.Column("hub_id", sa.String(255), primary_key=True),
    sa.Column("topic", sa.String(200), primary_key=True),
    sa.Column("state", sa.String(16), nullable=False),          # gathering | proposed | rejected | approved | question
    sa.Column("learning_id", sa.Integer),
    sa.Column("question", sa.Text),
    sa.Column("updated_at", sa.Float, nullable=False),
)

# -- conversation review (build 5) --------------------------------------------------------
review_log = sa.Table(
    "hz_review_log", metadata,
    _id(),
    sa.Column("hub_id", sa.String(255), nullable=False, index=True),
    sa.Column("at", sa.Float, nullable=False),
    sa.Column("reviewer", sa.String(320), nullable=False),
    sa.Column("via", sa.String(24), nullable=False),
    sa.Column("credential", sa.String(120)),
    sa.Column("action", sa.String(16), nullable=False),         # list | search | read | refused
    sa.Column("query", sa.Text),
    sa.Column("conversation_ids_json", sa.Text),
    sa.Column("owner_ids_json", sa.Text),                       # whose chats were shown, so each person sees their own reads
    sa.Column("message_count", sa.Integer, nullable=False, server_default="0"),
    # 1: the reader was an organization administrator then. Kept in the owner's log, left out of
    # "Who opened your chats" (op_0101; rows written before it read 0, so they stay listed).
    sa.Column("reviewer_admin", sa.Integer, nullable=False, server_default="0"),
)


def engine(hub_dir: Path):
    from .. import db

    return db.operational_engine(Path(hub_dir))


def exists(hub_dir: Path) -> bool:
    """Whether the hub's operational database exists yet. Reading learnings
    never creates it: a hub nobody has used has none."""
    from .. import db

    try:
        url = db.operational_url(Path(hub_dir))
    except Exception:  # noqa: BLE001
        return False
    if not url.startswith("sqlite"):
        return True
    path = url.split("///", 1)[-1].split("?", 1)[0]
    return path in ("", ":memory:") or Path(path).exists()


def ensure(hub_dir: Path):
    """The operational engine with the schema brought up to date."""
    from .. import migrations

    eng = engine(hub_dir)
    migrations.upgrade(eng, "operational")
    return eng


def hub_id(hub_dir: Path) -> str:
    return Path(hub_dir).name.lower()


def now() -> float:
    return time.time()
