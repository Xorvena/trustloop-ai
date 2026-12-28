"""risk_assessments.score_basis: provenance of a stored risk score

Revision ID: 0005
Revises: 0004

Phase 1 stored risk scores that could include up to 15 points of Gemini advisory remarks; from Phase 2 the score is rule-based only.
Nothing recorded on an existing row says which formula produced its score, so this column is added as NULL for every existing row and
is deliberately NOT backfilled: NULL is reported as "legacy" and such rows keep their stored score, level and decision untouched.
Phase 2 code writes "deterministic" explicitly on new and re-evaluated assessments.

This is its own revision (not part of 0004) so that a database which already ran 0004 gets the column by a plain `alembic upgrade head`.
Migration numbering across the planned phases is tracked in docs/migrations.md.
"""
from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("risk_assessments") as b:
        b.add_column(sa.Column("score_basis", sa.String(24), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("risk_assessments") as b:
        b.drop_column("score_basis")
