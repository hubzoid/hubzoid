"""Dreaming judges evidence: how a finding shows, how serious, how sure.

Revision op_0101. New nullable columns only, so an older Hubzoid keeps working
during a deploy (it ignores them):

* ``hz_dream_findings.evidence``   stated | implied | observed
* ``hz_dream_findings.severity``   1 to 3
* ``hz_dream_findings.confidence`` 0 to 1
* ``hz_dream_findings.lesson``     0 to 1: a reusable lesson, not a one-off
* ``hz_dream_findings.rule``       1 when a team member stated a rule

Revision ID: op_0101
Revises: op_0100
"""
import sqlalchemy as sa
from alembic import op

revision = "op_0101"
down_revision = "op_0100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("hz_dream_findings") as b:
        b.add_column(sa.Column("evidence", sa.String(12)))
        b.add_column(sa.Column("severity", sa.Integer))
        b.add_column(sa.Column("confidence", sa.Float))
        b.add_column(sa.Column("lesson", sa.Float))
        b.add_column(sa.Column("rule", sa.Integer))


def downgrade() -> None:
    with op.batch_alter_table("hz_dream_findings") as b:
        for c in ("rule", "lesson", "confidence", "severity", "evidence"):
            b.drop_column(c)
