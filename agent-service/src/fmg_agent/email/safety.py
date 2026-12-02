"""Durable sender circuit breaker; only an administrator can release a hold."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import DateTime, String, func, select, update, and_, or_
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from ..errors import ApiError


class SenderSafety(Base):
    __tablename__ = "email_sender_safety"
    sender: Mapped[str] = mapped_column(String(254), primary_key=True)
    reason: Mapped[str | None] = mapped_column(String(60))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retry_enabled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )


def locked(session, sender):
    from . import policy

    policy.locked(session)
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    sender = sender.casefold()
    session.execute(insert(SenderSafety).values(sender=sender).on_conflict_do_nothing())
    return session.scalar(
        select(SenderSafety).where(SenderSafety.sender == sender).with_for_update()
    )


def check(session, sender):
    row = locked(session, sender)
    if row.reason:
        raise ApiError(
            409,
            "email_sender_paused",
            "Sending is paused for this mailbox. An administrator must review delivery failures and explicitly release the hold; no send attempt was created.",
        )


def status(session, sender):
    row = session.get(SenderSafety, sender.casefold())
    return {
        "state": "paused" if row and row.reason else "ready",
        "reason": row.reason if row else None,
        "paused_at": row.paused_at if row else None,
    }


def trip(session, sender, reason, now=None):
    from ..outreach import OutreachTask, OutreachRecipient
    from .models import EmailPreview, EmailSend, EmailBounceRetry

    row = locked(session, sender)
    if not row.reason:
        row.reason = reason
        row.paused_at = now or datetime.now(timezone.utc)
    # Do not rewrite completed historical batches that retain a stored 'sending' state.
    # Filter pending work before reading frozen message JSON. Historical previews
    # can contain large inline images; scanning them under the sender lock stalls
    # both the circuit breaker and send reservations on PostgreSQL.
    candidates = (
        select(OutreachRecipient.task_id, OutreachRecipient.preview_id)
        .join(OutreachTask, OutreachTask.id == OutreachRecipient.task_id)
        .outerjoin(EmailSend, EmailSend.preview_id == OutreachRecipient.preview_id)
        .where(
            OutreachTask.state == "sending",
            (EmailSend.id.is_(None))
            | (EmailSend.state == "sending")
            | EmailSend.id.in_(
                select(EmailBounceRetry.original_send_id).where(
                    EmailBounceRetry.state.in_(["queued", "sending"])
                )
            ),
        )
        .cte("pending_sender_tasks")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    active = (
        select(candidates.c.task_id)
        .join(EmailPreview, EmailPreview.id == candidates.c.preview_id)
        .where(
            func.lower(EmailPreview.message["from"].as_string()) == sender.casefold()
        )
    )
    session.execute(
        update(OutreachTask)
        .where(OutreachTask.state == "sending", OutreachTask.id.in_(active))
        .values(state="blocked")
    )

    session.execute(
        update(EmailBounceRetry)
        .where(
            EmailBounceRetry.state == "queued",
            EmailBounceRetry.preview_id.in_(
                select(EmailPreview.id).where(
                    func.lower(EmailPreview.message["from"].as_string())
                    == sender.casefold()
                )
            ),
        )
        .values(
            state="cancelled",
            cancel_reason=(
                "sender_blocklisted"
                if reason == "outbound_spam_blocked"
                else "email_sender_paused"
            ),
        )
    )


def invalid_addresses(sender):
    """Confirmed hard bounces only; include legacy misclassified 5.1.3 DSNs."""
    from .models import EmailPreview, EmailSend
    from .inbox import EmailReply

    return (
        select(func.lower(EmailPreview.message["to"].as_string()))
        .select_from(EmailReply)
        .join(EmailSend, EmailSend.id == EmailReply.send_id)
        .join(EmailPreview, EmailPreview.id == EmailSend.preview_id)
        .where(
            EmailReply.kind == "bounce",
            EmailReply.diagnostics["recipient_verified"].as_boolean().is_(True),
            func.lower(EmailReply.diagnostics["recipient"].as_string())
            == func.lower(EmailPreview.message["to"].as_string()),
            func.lower(EmailPreview.message["from"].as_string()) == sender.casefold(),
            EmailPreview.message["to"].as_string().is_not(None),
            and_(
                EmailReply.diagnostics["action"].as_string() == "failed",
                or_(
                    EmailReply.diagnostics["category"].as_string()
                    == "invalid_recipient",
                    EmailReply.diagnostics["status"]
                    .as_string()
                    .in_(["5.1.1", "5.1.3"]),
                ),
            ),
        )
        .correlate(None)
    )


def recipient_invalid(session, sender, recipient):
    from .models import EmailPreview

    return session.scalar(
        select(
            invalid_addresses(sender)
            .where(
                func.lower(EmailPreview.message["to"].as_string())
                == recipient.casefold()
            )
            .exists()
        )
    )


def observe_retry_failure(session, sender, now):
    from .models import EmailPreview, EmailSend, EmailBounceRetry

    # Serialize counting and the final send reservation on the same sender row.
    locked(session, sender)
    count = session.scalar(
        select(
            func.count(
                func.distinct(func.lower(EmailPreview.message["to"].as_string()))
            )
        )
        .select_from(EmailBounceRetry)
        .join(EmailSend, EmailSend.id == EmailBounceRetry.original_send_id)
        .join(EmailPreview, EmailPreview.id == EmailSend.preview_id)
        .where(
            func.lower(EmailPreview.message["from"].as_string()) == sender.casefold(),
            EmailBounceRetry.failed_at >= now - timedelta(minutes=15),
            func.lower(EmailPreview.message["to"].as_string()).not_in(
                invalid_addresses(sender)
            ),
        )
    )
    if count >= 3:
        trip(session, sender, "outbound_spam_blocked", now)
