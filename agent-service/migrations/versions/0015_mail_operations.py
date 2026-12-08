"""Auditable single-use mailbox operation previews."""

from alembic import op
import sqlalchemy as sa

revision = "0015_mail_operations"
down_revision = "0014_delivery_policy"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mail_operations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("owner", sa.String(36), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("plan", sa.JSON(), nullable=False),
        sa.Column("outcome", sa.JSON()),
    )
    op.create_index("ix_mail_operations_owner", "mail_operations", ["owner"])


def downgrade():
    raise RuntimeError(
        "Retain mailbox operation audit records; restore a reviewed backup."
    )
