"""Whether a chat read was an organization administrator's. Revision op_0101.

``hz_review_log.reviewer_admin`` is 1 when the reader was an organization
administrator (``manage_access`` for the whole organization) at the time of
the read. Those reads stay in the owner's "Who read what" log and its CSV,
and are left out of each person's "Who opened your chats". Rows written before this revision read 0, so they
stay listed as they were. Additive: an older Hubzoid ignores the column.

Revision ID: op_0101
Revises: op_0100
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "op_0101"
down_revision = "op_0100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("hz_review_log") as batch:
        batch.add_column(sa.Column("reviewer_admin", sa.Integer, nullable=False, server_default="0"))


def downgrade() -> None:
    raise NotImplementedError("Hubzoid migrations are forward-only; restore a backup instead")
