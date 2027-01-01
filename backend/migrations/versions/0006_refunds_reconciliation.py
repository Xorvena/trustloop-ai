"""refunds, reconciliation issues, notification outbox, persistent reconciliation schedule

Revision ID: 0006
Revises: 0005

Upgrade is additive (new tables; new columns are nullable or have defaults). Downgrade DESTROYS refund, issue and notification history.
"""
from alembic import op
import sqlalchemy as sa

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TS = sa.DateTime(timezone=True)


def _schedule_columns():
    return (sa.Column("next_check_at", TS, nullable=True),
            sa.Column("check_attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("claim_token", sa.String(32), nullable=True))


def _lock_timeout():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")


def upgrade() -> None:
    _lock_timeout()
    op.create_table(
        "refunds",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("transaction_id", sa.String(32), sa.ForeignKey("transactions.id"), nullable=False),
        sa.Column("paypal_refund_id", sa.String(64), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("updated_at", TS, nullable=False),
        *_schedule_columns(),
        sa.UniqueConstraint("paypal_refund_id", name="uq_refunds_paypal_refund_id"),
        sa.CheckConstraint("amount > 0", name="ck_refunds_amount_positive"),
        sa.CheckConstraint("length(currency) = 3 AND currency = upper(currency)", name="ck_refunds_currency_code"),
        sa.CheckConstraint("status IN ('PENDING','COMPLETED','FAILED','CANCELLED','MISMATCH')", name="ck_refunds_status"),
        sa.CheckConstraint("check_attempts >= 0", name="ck_refunds_check_attempts"),
    )
    op.create_index("ix_refunds_transaction_id", "refunds", ["transaction_id"])
    op.create_index("ix_refunds_status_next_check_at", "refunds", ["status", "next_check_at"])

    with op.batch_alter_table("webhook_events") as b:
        b.add_column(sa.Column("outcome", sa.String(16), nullable=True))
        b.add_column(sa.Column("resource_id", sa.String(64), nullable=True))

    with op.batch_alter_table("payment_orders") as b:
        for column in _schedule_columns():
            b.add_column(column)
        b.add_column(sa.Column("refund_watch_until", TS, nullable=True))
        b.add_column(sa.Column("refund_watch_closed_at", TS, nullable=True))
        b.create_index("ix_payment_orders_status_next_check_at", ["status", "next_check_at"])

    op.create_table(
        "reconciliation_issues",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("dedupe_key", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("proposal_id", sa.String(32), sa.ForeignKey("purchase_proposals.id"), nullable=True),
        sa.Column("webhook_event_id", sa.String(64), sa.ForeignKey("webhook_events.id"), nullable=True),
        sa.Column("resource_id", sa.String(64), nullable=True),
        sa.Column("auto_retry", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("occurrences", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("details", sa.JSON(), nullable=False),
        *_schedule_columns(),
        sa.Column("first_seen_at", TS, nullable=False),
        sa.Column("last_seen_at", TS, nullable=False),
        sa.Column("resolved_at", TS, nullable=True),
        sa.Column("resolution_note", sa.String(200), nullable=True),
        sa.UniqueConstraint("dedupe_key", name="uq_reconciliation_issues_dedupe_key"),
        sa.CheckConstraint("status IN ('OPEN','RESOLVED','DISMISSED')", name="ck_reconciliation_issues_status"),
        sa.CheckConstraint("occurrences > 0", name="ck_reconciliation_issues_occurrences"),
    )
    op.create_index("ix_reconciliation_issues_status_next_check_at", "reconciliation_issues", ["status", "next_check_at"])
    op.create_index("ix_reconciliation_issues_proposal_id", "reconciliation_issues", ["proposal_id"])
    op.create_index("ix_reconciliation_issues_resource_id", "reconciliation_issues", ["resource_id"])

    op.create_table(
        "notification_outbox",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("issue_id", sa.String(32), sa.ForeignKey("reconciliation_issues.id"), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("audience", sa.String(8), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        *_schedule_columns(),
        sa.Column("last_error", sa.String(80), nullable=True),
        sa.Column("created_at", TS, nullable=False),
        sa.Column("sent_at", TS, nullable=True),
        sa.UniqueConstraint("issue_id", "generation", "audience", name="uq_notification_outbox_issue_generation_audience"),
        sa.CheckConstraint("status IN ('PENDING','SENT')", name="ck_notification_outbox_status"),
        sa.CheckConstraint("audience IN ('owner','ops')", name="ck_notification_outbox_audience"),
    )
    op.create_index("ix_notification_outbox_status_next_check_at", "notification_outbox", ["status", "next_check_at"])


def downgrade() -> None:
    _lock_timeout()
    op.drop_table("notification_outbox")
    op.drop_table("reconciliation_issues")
    with op.batch_alter_table("payment_orders") as b:
        b.drop_index("ix_payment_orders_status_next_check_at")
        for name in ("refund_watch_closed_at", "refund_watch_until", "claim_token", "check_attempts", "next_check_at"):
            b.drop_column(name)
    with op.batch_alter_table("webhook_events") as b:
        b.drop_column("resource_id")
        b.drop_column("outcome")
    op.drop_table("refunds")
