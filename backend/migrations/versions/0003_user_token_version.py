"""users.token_version for server-side logout / token revocation

Revision ID: 0003
Revises: 0002

Existing users get token_version = 0 (server_default), which matches tokens issued before this
migration (they carry no `tv` claim and are treated as version 0), so nobody is logged out by deploying it.

Migration numbering across the planned phases is tracked in docs/migrations.md.
"""
from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as b:
        b.add_column(sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table("users") as b:
        b.drop_column("token_version")
