"""Memory, Learnings, signals, Dreaming and conversation review.

Revision op_0100. New tables only, so an older Hubzoid keeps working during a
deploy (``hubzoid.learnings.store`` describes each one):

* ``hz_dream_findings``
* ``hz_dream_runs``
* ``hz_dream_topics``
* ``hz_learning_events``
* ``hz_learning_publish``
* ``hz_learning_revisions``
* ``hz_learning_settings``
* ``hz_learnings``
* ``hz_memories``
* ``hz_message_origin``
* ``hz_offers``
* ``hz_review_log``
* ``hz_run_reads``
* ``hz_signal_optouts``
* ``hz_signals``

Revision ID: op_0100
Revises: op_0092
"""
import sqlalchemy as sa
from alembic import op

revision = "op_0100"
down_revision = "op_0092"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'hz_dream_findings',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('hub_id', sa.String(255), nullable=False, index=True),
        sa.Column('run_id', sa.Integer, nullable=False),
        sa.Column('kind', sa.String(24), nullable=False),
        sa.Column('topic', sa.String(200), nullable=False),
        sa.Column('summary', sa.Text, nullable=False),
        sa.Column('conversation_id', sa.String(64)),
        sa.Column('message_ids_json', sa.Text, nullable=False),
        sa.Column('account_hash', sa.String(64)),
        sa.Column('incident', sa.Integer, nullable=False, server_default='0'),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('created_at', sa.Float, nullable=False),
    )
    op.create_table(
        'hz_dream_runs',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('hub_id', sa.String(255), nullable=False, index=True),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('dry_run', sa.Integer, nullable=False, server_default='0'),
        sa.Column('scope', sa.String(16), nullable=False),
        sa.Column('conversation_id', sa.String(64)),
        sa.Column('focus', sa.Text),
        sa.Column('requested_by', sa.String(320)),
        sa.Column('since', sa.Float),
        sa.Column('chats_read', sa.Integer, nullable=False, server_default='0'),
        sa.Column('model_calls', sa.Integer, nullable=False, server_default='0'),
        sa.Column('cost_usd', sa.Float, nullable=False, server_default='0'),
        sa.Column('summary_json', sa.Text),
        sa.Column('problem', sa.Text),
        sa.Column('started_at', sa.Float),
        sa.Column('finished_at', sa.Float),
        sa.Column('created_at', sa.Float, nullable=False),
    )
    op.create_table(
        'hz_dream_topics',
        sa.Column('hub_id', sa.String(255), primary_key=True),
        sa.Column('topic', sa.String(200), primary_key=True),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('learning_id', sa.Integer),
        sa.Column('question', sa.Text),
        sa.Column('updated_at', sa.Float, nullable=False),
    )
    op.create_table(
        'hz_learning_events',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('hub_id', sa.String(255), nullable=False, index=True),
        sa.Column('at', sa.Float, nullable=False),
        sa.Column('actor', sa.String(320)),
        sa.Column('via', sa.String(24)),
        sa.Column('credential', sa.String(120)),
        sa.Column('action', sa.String(48), nullable=False),
        sa.Column('kind', sa.String(24)),
        sa.Column('target', sa.String(120)),
        sa.Column('refused', sa.Integer, nullable=False, server_default='0'),
        sa.Column('detail_json', sa.Text),
    )
    op.create_table(
        'hz_learning_publish',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('hub_id', sa.String(255), nullable=False, index=True),
        sa.Column('state', sa.String(16), nullable=False),
        sa.Column('target', sa.String(500)),
        sa.Column('branch', sa.String(255)),
        sa.Column('commit_sha', sa.String(64)),
        sa.Column('items_json', sa.Text),
        sa.Column('problem', sa.Text),
        sa.Column('requested_by', sa.String(320)),
        sa.Column('started_at', sa.Float),
        sa.Column('finished_at', sa.Float),
        sa.Column('created_at', sa.Float, nullable=False),
    )
    op.create_table(
        'hz_learning_revisions',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('learning_id', sa.Integer, nullable=False, index=True),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('find_text', sa.Text),
        sa.Column('new_text', sa.Text),
        sa.Column('why', sa.Text),
        sa.Column('by', sa.String(320), nullable=False),
        sa.Column('at', sa.Float, nullable=False),
    )
    op.create_table(
        'hz_learning_settings',
        sa.Column('hub_id', sa.String(255), primary_key=True),
        sa.Column('key', sa.String(64), primary_key=True),
        sa.Column('value', sa.Text, nullable=False),
        sa.Column('updated_by', sa.String(320)),
        sa.Column('updated_at', sa.Float),
    )
    op.create_table(
        'hz_learnings',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('hub_id', sa.String(255), nullable=False, index=True),
        sa.Column('path', sa.String(500), nullable=False),
        sa.Column('kind', sa.String(16), nullable=False),
        sa.Column('title', sa.String(300), nullable=False),
        sa.Column('find_text', sa.Text),
        sa.Column('new_text', sa.Text),
        sa.Column('why', sa.Text),
        sa.Column('level', sa.String(16), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('digest', sa.String(80), nullable=False),
        sa.Column('proposed_by', sa.String(320), nullable=False),
        sa.Column('proposed_via', sa.String(24), nullable=False),
        sa.Column('source', sa.String(16), nullable=False),
        sa.Column('origin', sa.String(16), nullable=False),
        sa.Column('conversation_id', sa.String(64)),
        sa.Column('message_id', sa.String(64)),
        sa.Column('decided_by', sa.String(320)),
        sa.Column('decided_at', sa.Float),
        sa.Column('note', sa.Text),
        sa.Column('end_date', sa.Float),
        sa.Column('flags_json', sa.Text),
        sa.Column('undoes', sa.Integer),
        sa.Column('joined_into', sa.Integer),
        sa.Column('dream_run', sa.Integer),
        sa.Column('created_at', sa.Float, nullable=False),
        sa.Column('updated_at', sa.Float, nullable=False),
    )
    op.create_table(
        'hz_memories',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('hub_id', sa.String(255), nullable=False),
        sa.Column('account_id', sa.String(255), nullable=False),
        sa.Column('email', sa.String(320), nullable=False),
        sa.Column('text', sa.Text, nullable=False),
        sa.Column('origin', sa.String(24), nullable=False),
        sa.Column('conversation_id', sa.String(64)),
        sa.Column('message_id', sa.String(64)),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('replaced_by', sa.Integer),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('created_at', sa.Float, nullable=False),
        sa.Column('updated_at', sa.Float, nullable=False),
    )
    op.create_index('hz_memories_person', 'hz_memories', ['hub_id', 'account_id', 'status'])
    op.create_table(
        'hz_message_origin',
        sa.Column('message_id', sa.String(64), primary_key=True),
        sa.Column('hub_id', sa.String(255), nullable=False),
        sa.Column('conversation_id', sa.String(64), index=True),
        sa.Column('author', sa.String(320)),
        sa.Column('via', sa.String(24)),
        sa.Column('own_words', sa.Integer, nullable=False),
        sa.Column('outside', sa.Integer, nullable=False),
        sa.Column('shared', sa.Integer, nullable=False, server_default='0'),
        sa.Column('at', sa.Float, nullable=False),
    )
    op.create_table(
        'hz_offers',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('hub_id', sa.String(255), nullable=False, index=True),
        sa.Column('account_id', sa.String(255)),
        sa.Column('email', sa.String(320)),
        sa.Column('conversation_id', sa.String(64)),
        sa.Column('message_id', sa.String(64)),
        sa.Column('moment', sa.String(24), nullable=False),
        sa.Column('path', sa.String(500)),
        sa.Column('kind', sa.String(16)),
        sa.Column('find_text', sa.Text),
        sa.Column('new_text', sa.Text),
        sa.Column('why', sa.Text),
        sa.Column('origin', sa.String(16)),
        sa.Column('digest', sa.String(80), nullable=False),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('learning_id', sa.Integer),
        sa.Column('created_at', sa.Float, nullable=False),
        sa.Column('decided_at', sa.Float),
    )
    op.create_table(
        'hz_review_log',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('hub_id', sa.String(255), nullable=False, index=True),
        sa.Column('at', sa.Float, nullable=False),
        sa.Column('reviewer', sa.String(320), nullable=False),
        sa.Column('via', sa.String(24), nullable=False),
        sa.Column('credential', sa.String(120)),
        sa.Column('action', sa.String(16), nullable=False),
        sa.Column('query', sa.Text),
        sa.Column('conversation_ids_json', sa.Text),
        sa.Column('owner_ids_json', sa.Text),
        sa.Column('message_count', sa.Integer, nullable=False, server_default='0'),
    )
    op.create_table(
        'hz_run_reads',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('hub_id', sa.String(255), nullable=False),
        sa.Column('conversation_id', sa.String(64), index=True),
        sa.Column('message_id', sa.String(64), index=True),
        sa.Column('account_id', sa.String(255)),
        sa.Column('path', sa.String(500), nullable=False),
        sa.Column('sha', sa.String(64)),
        sa.Column('learnings_json', sa.Text),
        sa.Column('at', sa.Float, nullable=False),
    )
    op.create_table(
        'hz_signal_optouts',
        sa.Column('hub_id', sa.String(255), primary_key=True),
        sa.Column('account_id', sa.String(255), primary_key=True),
        sa.Column('signals', sa.Integer, nullable=False, server_default='0'),
        sa.Column('offers', sa.Integer, nullable=False, server_default='0'),
        sa.Column('updated_at', sa.Float, nullable=False),
    )
    op.create_table(
        'hz_signals',
        sa.Column('id', sa.Integer, primary_key=True, autoincrement=True),
        sa.Column('hub_id', sa.String(255), nullable=False, index=True),
        sa.Column('kind', sa.String(24), nullable=False),
        sa.Column('account_id', sa.String(255)),
        sa.Column('email', sa.String(320)),
        sa.Column('conversation_id', sa.String(64)),
        sa.Column('message_id', sa.String(64)),
        sa.Column('run_id', sa.String(64)),
        sa.Column('surface', sa.String(24)),
        sa.Column('note', sa.Text),
        sa.Column('targets_json', sa.Text),
        sa.Column('topic', sa.String(200)),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('created_at', sa.Float, nullable=False),
    )


def downgrade() -> None:
    raise NotImplementedError("Hubzoid migrations are forward-only; restore a backup instead")
