"""Global attempt budget and durable recipient delivery protections."""

from alembic import op
import sqlalchemy as sa

revision = "0014_delivery_policy"
down_revision = "0013_mail_runtime"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "email_delivery_mutex", sa.Column("id", sa.Integer(), primary_key=True)
    )
    op.create_table(
        "email_daily_usage",
        sa.Column("date", sa.String(10), primary_key=True),
        sa.Column("used", sa.Integer(), nullable=False),
    )
    op.create_table(
        "email_suppressions",
        sa.Column("recipient", sa.String(254), primary_key=True),
        sa.Column("reason", sa.String(60), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "email_provider_holds",
        sa.Column("provider", sa.String(254), primary_key=True),
        sa.Column("reason", sa.String(60), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "email_unsubscribe_tokens",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("recipient", sa.String(254), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    # Only recipient-verified evidence may become global. Legacy diagnostics without
    # the affected recipient remain read-only; do not infer it from message ID.
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(
            """INSERT INTO email_suppressions(recipient, reason, created_at)
          SELECT DISTINCT lower(p.message->>'to'), 'invalid_recipient', CURRENT_TIMESTAMP
          FROM email_replies r JOIN email_sends s ON s.id=r.send_id JOIN email_previews p ON p.id=s.preview_id
          WHERE r.kind='bounce' AND r.diagnostics->>'action'='failed'
          AND r.diagnostics->>'recipient_verified'='true'
          AND lower(r.diagnostics->>'recipient') = lower(p.message->>'to')
          AND (r.diagnostics->>'category'='invalid_recipient' OR r.diagnostics->>'status' IN ('5.1.1','5.1.3'))
          AND p.message->>'to' IS NOT NULL ON CONFLICT DO NOTHING"""
        )
    else:
        op.execute(
            """INSERT OR IGNORE INTO email_suppressions(recipient, reason, created_at)
          SELECT DISTINCT lower(json_extract(p.message,'$.to')), 'invalid_recipient', CURRENT_TIMESTAMP
          FROM email_replies r JOIN email_sends s ON s.id=r.send_id JOIN email_previews p ON p.id=s.preview_id
          WHERE r.kind='bounce' AND json_extract(r.diagnostics,'$.action')='failed'
          AND json_extract(r.diagnostics,'$.recipient_verified')=1
          AND lower(json_extract(r.diagnostics,'$.recipient')) = lower(json_extract(p.message,'$.to'))
          AND (json_extract(r.diagnostics,'$.category')='invalid_recipient' OR json_extract(r.diagnostics,'$.status') IN ('5.1.1','5.1.3'))
          AND json_extract(p.message,'$.to') IS NOT NULL"""
        )
    # Count pre-upgrade attempts too: upgrading must not grant another daily budget.
    # Unknown outcomes and failed attempts count; only explicit local exclusions do not.
    if bind.dialect.name == "postgresql":
        op.execute(
            """INSERT INTO email_daily_usage(date, used)
          SELECT to_char(created_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD'), count(*)
          FROM email_sends WHERE COALESCE(diagnostics->>'transport_attempted', 'true') <> 'false'
          GROUP BY 1"""
        )
    else:
        op.execute(
            """INSERT INTO email_daily_usage(date, used)
          SELECT date(created_at, '+8 hours'), count(*) FROM email_sends
          WHERE COALESCE(json_extract(diagnostics,'$.transport_attempted'), 1) <> 0 GROUP BY 1"""
        )
    # Never replay the old spam retry queue after upgrading its semantics.
    op.execute(
        "UPDATE email_bounce_retries SET state='cancelled', cancel_reason='delivery_policy_reapproval_required' WHERE state='queued'"
    )


def downgrade():
    raise RuntimeError(
        "Do not discard unsubscribe or delivery protection records; restore a reviewed backup."
    )
