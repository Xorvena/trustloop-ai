"""Phase 2 governance: daily/weekly limits (policy + agent), policy expiry, merchant blocklist

Revision ID: 0004
Revises: 0003

All new columns are nullable (NULL = "not set"), so existing policies and agents behave exactly as before. The new table is empty.
Nothing is dropped or rewritten; downgrade removes only what this revision added.
Migration numbering across the planned phases is tracked in docs/migrations.md.
"""
from alembic import op
import sqlalchemy as sa

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("policies") as b:
        b.add_column(sa.Column("daily_limit", sa.Numeric(14, 2), nullable=True))
        b.add_column(sa.Column("weekly_limit", sa.Numeric(14, 2), nullable=True))
        b.add_column(sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("agents") as b:
        b.add_column(sa.Column("daily_limit", sa.Numeric(14, 2), nullable=True))
        b.add_column(sa.Column("weekly_limit", sa.Numeric(14, 2), nullable=True))
    op.create_table(
        "blocked_merchants",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("user_id", sa.String(32), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("name", sa.String(160), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("user_id", "name", name="uq_blocked_merchant_per_user"),
    )
    op.create_index("ix_blocked_merchants_user_id", "blocked_merchants", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_blocked_merchants_user_id", table_name="blocked_merchants")
    op.drop_table("blocked_merchants")
    with op.batch_alter_table("agents") as b:
        b.drop_column("weekly_limit")
        b.drop_column("daily_limit")
    with op.batch_alter_table("policies") as b:
        b.drop_column("expires_at")
        b.drop_column("weekly_limit")
        b.drop_column("daily_limit")
