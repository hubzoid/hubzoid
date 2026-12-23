"""Phone numbers an agent manager recorded, kept apart from confirmed ones.

Revision op_0102. One new table, so an older Hubzoid keeps working during a
deploy: it reads only ``hz_identities.phone`` and never sees these numbers, so a
manager's number can't match a sender on an older process.

* ``hz_manager_phones``: one row per person whose number an agent manager set.
  ``set_by`` is the manager's account id (stable across an email change).
  Inbound matching counts the number only in agents that account still
  manages; an organization administrator's Confirm moves it to
  ``hz_identities.phone``.

Revision ID: op_0102
Revises: op_0101
"""
import sqlalchemy as sa
from alembic import op

revision = "op_0102"
down_revision = "op_0101"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "hz_manager_phones",
        sa.Column("subject", sa.Text, primary_key=True),
        sa.Column("phone", sa.Text, nullable=False),
        sa.Column("set_by", sa.Text, nullable=False),
        sa.Column("created", sa.Float, nullable=False),
    )
    op.create_index("hz_manager_phones_phone_unique", "hz_manager_phones", ["phone"], unique=True)


def downgrade() -> None:
    raise NotImplementedError("Hubzoid migrations are forward-only; restore a backup instead")
