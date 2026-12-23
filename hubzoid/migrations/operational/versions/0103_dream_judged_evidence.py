"""Dreaming judges evidence: how a finding shows, how serious, how sure.

Revision op_0103. New nullable columns only, so an older Hubzoid keeps working
during a deploy (it ignores them):

* ``hz_dream_findings.evidence``   stated | implied | observed
* ``hz_dream_findings.severity``   1 to 3
* ``hz_dream_findings.confidence`` 0 to 1
* ``hz_dream_findings.lesson``     0 to 1: a reusable lesson, not a one-off
* ``hz_dream_findings.rule``       1 when a team member stated a rule
* ``hz_dream_findings.fact_ids_json`` the team members' own lines that state the right answer
* ``hz_dream_findings.people_json`` the cited team authors, as one-way hashes
* ``hz_dream_findings.reviewer``   1 when a reviewer of the agent stated it
* ``hz_dream_findings.occurred_at`` when the cited messages were written (not when Dreaming read them)

Revision ID: op_0103
Revises: op_0101
"""
import sqlalchemy as sa
from alembic import op

revision = "op_0103"
down_revision = "op_0101"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("hz_dream_findings") as b:
        b.add_column(sa.Column("evidence", sa.String(12)))
        b.add_column(sa.Column("severity", sa.Integer))
        b.add_column(sa.Column("confidence", sa.Float))
        b.add_column(sa.Column("lesson", sa.Float))
        b.add_column(sa.Column("rule", sa.Integer))
        b.add_column(sa.Column("fact_ids_json", sa.Text))
        b.add_column(sa.Column("people_json", sa.Text))
        b.add_column(sa.Column("reviewer", sa.Integer))
        b.add_column(sa.Column("occurred_at", sa.Float))


def downgrade() -> None:
    with op.batch_alter_table("hz_dream_findings") as b:
        for c in ("occurred_at", "reviewer", "people_json", "fact_ids_json", "rule", "lesson", "confidence",
                  "severity", "evidence"):
            b.drop_column(c)
