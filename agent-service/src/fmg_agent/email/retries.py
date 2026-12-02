"""Bounded retries for explicit terminal transient failure, never queued delivery."""

from copy import deepcopy
from datetime import timedelta, timezone
from uuid import uuid4

from sqlalchemy import select, func

from ..db import AccessToken
from ..errors import ApiError
from ..usage import Ledger
from .jobs import utcnow
from .models import EmailBounceRetry, EmailPreview, EmailSend
from . import safety


def aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def by_preview(session, preview_id):
    return session.scalar(
        select(EmailBounceRetry).where(EmailBounceRetry.preview_id == preview_id)
    )


def root_send(session, send):
    # The policy caps this chain at three retries.
    for _ in range(3):
        parent = by_preview(session, send.preview_id)
        if parent is None:
            return send
        send = session.get(EmailSend, parent.original_send_id)
    return send


def human_reply(session, original_send_id, retry_preview_id=None):
    from .inbox import EmailReply

    send_ids = select(EmailSend.id).where(
        (EmailSend.id == original_send_id) | (EmailSend.preview_id == retry_preview_id)
    )
    return (
        session.scalar(
            select(EmailReply.id)
            .where(EmailReply.send_id.in_(send_ids), EmailReply.kind == "human")
            .limit(1)
        )
        is not None
    )


def observe(session, send, diagnostic, now):
    """Only explicit terminal transient failures authorize a bounded new attempt."""
    from . import policy

    preview = session.get(EmailPreview, send.preview_id)
    guard = safety.locked(session, preview.message["from"])
    policy.observe(session, preview.message, diagnostic, now)
    retry = by_preview(session, preview.id)
    if diagnostic.get("action") != "failed":
        return  # A queued/delayed delivery is still owned by the provider.
    if retry is not None:
        fail(session, retry, now)
    if session.get(policy.ProviderHold, policy.provider_for(preview.message["to"])):
        return
    if diagnostic.get("blocklisted") or diagnostic.get("category") == "spam_blocked":
        safety.trip(session, preview.message["from"], "outbound_spam_blocked", now)
        return
    status = diagnostic.get("status", "")
    if (
        not status.startswith("4.")
        or status.startswith("4.7.")
        or guard.reason
        or policy.suppression(session, preview.message["to"])
        or session.get(policy.ProviderHold, policy.provider_for(preview.message["to"]))
    ):
        return
    if send.state not in {"sent", "failed"}:
        return  # Unknown/in-flight submissions never authorize automatic resends.
    if (
        aware(send.created_at) < aware(guard.retry_enabled_at)
        or preview.mailbox_id is None
    ):
        return
    if session.get(EmailBounceRetry, send.id):
        return
    # Each child has an immutable preview. Walk its lineage to cap total retries.
    depth = 0
    ancestor = send
    while True:
        parent = by_preview(session, ancestor.preview_id)
        if human_reply(session, ancestor.id) or depth >= 3:
            return
        if parent is None:
            break
        depth += 1
        ancestor = session.get(EmailSend, parent.original_send_id)
    try:
        policy.require_frozen(session, preview.message)
    except ApiError:
        return
    child = EmailPreview(
        id=str(uuid4()),
        token_id=preview.token_id,
        mailbox_id=preview.mailbox_id,
        template_id=preview.template_id,
        template_version=preview.template_version,
        message=deepcopy(preview.message),
        created_at=preview.created_at,
    )
    session.add(child)
    session.flush()
    session.add(
        EmailBounceRetry(
            original_send_id=send.id,
            preview_id=child.id,
            due_at=now + timedelta(seconds=(900, 3600, 21600)[depth]),
            state="queued",
        )
    )


def fail(session, retry, now):
    if retry.failed_at is None:
        retry.failed_at = now
        retry.state = "failed"
        session.flush()
        # Transient destination failures do not imply sender reputation failure.


def preflight(session, preview_id, key):
    """Called under sender safety lock, at the final send reservation boundary."""
    retry = by_preview(session, preview_id)
    if retry is None:
        return None, preview_id
    if key != "bounce-retry:" + retry.original_send_id:
        raise ApiError(
            409, "bounce_retry_managed", "This resend is managed by the server."
        )
    if retry.state != "queued" or aware(retry.due_at) > utcnow():
        raise ApiError(409, "bounce_retry_not_due", "This resend is not ready.")
    original = session.get(EmailSend, retry.original_send_id)
    original_preview = session.get(EmailPreview, original.preview_id)
    if safety.recipient_invalid(
        session, original_preview.message["from"], original_preview.message["to"]
    ):
        raise ApiError(
            409,
            "email_recipient_invalid",
            "A confirmed nonexistent recipient is excluded from resends.",
        )
    token = session.get(AccessToken, original.token_id)
    if not token or token.revoked_at or "email:send" not in token.scopes:
        raise ApiError(
            409, "bounce_retry_access_revoked", "Resend authorization was revoked."
        )
    ancestor = original
    while True:
        if human_reply(session, ancestor.id, retry.preview_id):
            raise ApiError(
                409,
                "bounce_retry_human_reply",
                "A human already replied; do not resend.",
            )
        parent = by_preview(session, ancestor.preview_id)
        if parent is None:
            break
        ancestor = session.get(EmailSend, parent.original_send_id)
    return retry, ancestor.preview_id


def finish(session, preview_id, outcome, now):
    retry = by_preview(session, preview_id)
    if retry is None or retry.failed_at is not None:
        return  # Do not overwrite a DSN received while the transport was in flight.
    if outcome["state"] == "failed":
        fail(session, retry, now)
    else:
        retry.state = outcome["state"]


def details(retry, send):
    if retry is None:
        return None
    return {
        "state": retry.state,
        "due_at": retry.due_at,
        "failed_at": retry.failed_at,
        "cancel_reason": retry.cancel_reason,
        "send_id": send.id if send else None,
        "code": send.code if send else None,
        "diagnostics": send.diagnostics if send else None,
    }


def pending_retries(sessions, *, mailbox_id: str):
    from ..outreach import OutreachRecipient, OutreachTask

    from . import policy

    with sessions() as session:
        if policy.snapshot(session)["remaining"] == 0:
            return []
        candidates = list(
            session.scalars(
                select(EmailBounceRetry.original_send_id)
                .join(EmailSend, EmailSend.id == EmailBounceRetry.original_send_id)
                .join(EmailPreview, EmailPreview.id == EmailSend.preview_id)
                .join(
                    safety.SenderSafety,
                    safety.SenderSafety.sender
                    == func.lower(EmailPreview.message["from"].as_string()),
                )
                .outerjoin(
                    OutreachRecipient, OutreachRecipient.preview_id == EmailPreview.id
                )
                .outerjoin(OutreachTask, OutreachTask.id == OutreachRecipient.task_id)
                .where(
                    EmailPreview.mailbox_id == mailbox_id,
                    EmailBounceRetry.state == "queued",
                    EmailBounceRetry.due_at <= utcnow(),
                    safety.SenderSafety.reason.is_(None),
                    (OutreachTask.id.is_(None)) | (OutreachTask.state == "sending"),
                )
                .order_by(EmailBounceRetry.due_at)
            )
        )

        result = []
        for original_id in candidates:
            original = session.get(EmailSend, original_id)
            message = session.get(EmailPreview, original.preview_id).message
            root = root_send(session, original)
            task = session.scalar(
                select(OutreachTask)
                .join(OutreachRecipient)
                .where(OutreachRecipient.preview_id == root.preview_id)
            )
            if task and task.state != "sending":
                continue
            if policy.suppression(session, message["to"]) or session.get(
                policy.ProviderHold, policy.provider_for(message["to"])
            ):
                continue
            result.append(original_id)
            if len(result) == 20:
                break
        return result


def process_retry(
    sessions,
    original_send_id,
    settings,
    transport,
    *,
    expected_mailbox_id: str | None = None,
    registry=None,
):
    from .sending import SendStore
    from ..outreach import OutreachRecipient, OutreachTask

    with sessions() as session:
        retry = session.get(EmailBounceRetry, original_send_id)
        if retry is None or retry.state != "queued" or aware(retry.due_at) > utcnow():
            return
        original = session.get(EmailSend, original_send_id)
        frozen = session.get(EmailPreview, retry.preview_id)
        if expected_mailbox_id is not None and frozen.mailbox_id != expected_mailbox_id:
            return {"code": "mailbox_queue_mismatch", "transport_attempted": False}
        root = root_send(session, original)
        task = session.scalar(
            select(OutreachTask)
            .join(OutreachRecipient)
            .where(OutreachRecipient.preview_id == root.preview_id)
        )
        run_id = task.run_id if task else "bounce-retry:" + original.id

        def tracked(config, message, send_id):
            ledger = Ledger(sessions)
            key = "smtp:" + send_id
            ledger.start(key, original.token_id, run_id, "smtp", "send")
            try:
                outcome = transport(config, message, send_id)
            except Exception:
                ledger.finish(key, "unknown")
                raise
            ledger.finish(key, outcome["state"])
            return outcome

        try:
            SendStore(sessions).send(
                original.token_id,
                retry.preview_id,
                "bounce-retry:" + original.id,
                settings,
                tracked,
                registry=registry,
                expected_mailbox_id=expected_mailbox_id,
            )
        except ApiError as exc:
            if exc.code in {"mailbox_queue_mismatch", "mail_service_maintenance"}:
                return {"code": exc.code, "transport_attempted": False}
            if exc.code in {
                "email_send_throttled",
                "email_daily_quota_exhausted",
                "email_provider_paused",
                "email_sender_paused",
                "outreach_task_paused",
                "bounce_retry_not_due",
            }:
                return  # No attempt; a later tick or explicit batch resume may proceed.
            with sessions() as update_session:
                # Serialize cancellation with inbox observation and reservations.
                sender = session.get(EmailPreview, original.preview_id).message["from"]
                safety.locked(update_session, sender)
                record = update_session.get(EmailBounceRetry, original.id)
                if record.state == "queued":
                    record.state = "cancelled"
                    record.cancel_reason = exc.code
                update_session.commit()
