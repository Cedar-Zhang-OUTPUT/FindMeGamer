"""Immutable previews and one transport attempt per preview; no automatic resend."""

from datetime import timedelta, timezone
from email.utils import format_datetime
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from ..errors import ApiError
from .enrichment import EMAIL
from .jobs import utcnow
from .models import EmailPreview, EmailSend, EmailBounceRetry
from .templates import get_template, render_template, check_mailbox_template
from . import pacing
from . import safety, policy
from ..mail_runtime import runtime_gate


def email_address(value):
    if (
        not isinstance(value, str)
        or not value.isascii()
        or len(value) > 254
        or not EMAIL.fullmatch(value)
    ):
        raise ValueError("Use one plain email address without display names.")
    return value


def smtp_ready(config):
    try:
        email_address(config.smtp_from)
    except ValueError:
        return False
    if config.email_transport == "microsoft_graph":
        from .microsoft import ready

        return ready(config, profile="graph")
    if not config.smtp_host:
        return False
    if config.smtp_encryption == "none":
        return (
            config.smtp_auth == "password"
            and config.smtp_allow_insecure_loopback
            and config.smtp_host
            in {
                "127.0.0.1",
                "::1",
            }
        )
    if config.smtp_auth == "microsoft_oauth":
        from .microsoft import ready

        return bool(
            config.smtp_username
            and config.smtp_username.casefold() == config.smtp_from.casefold()
            and ready(config)
        )
    return bool(config.smtp_username and config.smtp_password.get_secret_value())


def receipt(row, preview=None):
    data = {
        key: getattr(row, key)
        for key in (
            "id",
            "preview_id",
            "state",
            "code",
            "diagnostics",
            "created_at",
            "updated_at",
        )
    }
    data["idempotency_key"] = row.idempotency_key
    data["sent_at"] = (row.diagnostics or {}).get("accepted_at")
    if preview is not None:
        message = preview if isinstance(preview, dict) else preview.message
        sender = message.get("from") or ""
        data["message_id"] = (
            f'<fmg-{row.id}@{sender.split("@", 1)[1]}>' if "@" in sender else None
        )
        data["reply_id"] = (message.get("reply_context") or {}).get("reply_id")
        data["recipient"] = message.get("to")
    data["sent_copy"] = (row.diagnostics or {}).get(
        "sent_copy", {"state": "not_requested", "code": None}
    )
    return data


def receipt_context(session, preview_id):
    # Receipts must not load legacy inline images or full message bodies.
    row = session.execute(
        select(
            EmailPreview.message["from"].as_string(),
            EmailPreview.message["to"].as_string(),
            EmailPreview.message["reply_context"]["reply_id"].as_string(),
        ).where(EmailPreview.id == preview_id)
    ).first()
    return (
        {"from": row[0], "to": row[1], "reply_context": {"reply_id": row[2]}}
        if row
        else None
    )


class SendStore:
    def __init__(self, sessions):
        self.sessions = sessions

    def preview(self, token_id, payload, config, *, registry=None):
        from ..mailboxes import MailboxRegistry
        from .identity import register_identities

        registry = registry or MailboxRegistry.load(config)
        profile = registry.select(payload.get("mailbox_id"), allow_legacy=True)
        from .formatting import format_body, embed_images

        if payload.get("template_id") is None:
            definition = {"id": "custom-message", "version": "1"}
            rendered = {
                "subject": payload["subject"],
                "text": payload["text"],
                "format": "plain_text",
                "custom_message": True,
            }
        else:
            check_mailbox_template(profile, payload["template_id"])
            definition = get_template(
                payload["template_id"], payload["template_version"]
            )
            rendered = render_template(definition, payload["variables"])
        message = format_body(rendered, payload.get("body_format", "plain_text"))
        message = embed_images(message, payload)
        message.update(
            to=email_address(payload["to"]),
            **{"from": profile.smtp_from or None, "from_name": profile.display_name},
        )
        with self.sessions() as session:
            register_identities(session, registry)
            message = policy.freeze(session, message, config)
            row = EmailPreview(
                token_id=token_id,
                mailbox_id=profile.id,
                template_id=definition["id"],
                template_version=definition["version"],
                message=message,
            )
            session.add(row)
            session.commit()
            preview_id = row.id
        return self.get_preview(preview_id, token_id, config, registry=registry)

    def get_preview(self, preview_id, token_id, config, *, registry=None):
        with self.sessions() as session:
            row = session.get(EmailPreview, preview_id)
            if row is None or row.token_id != token_id:
                raise ApiError(404, "preview_not_found", "Preview was not found.")
            from ..mailboxes import MailboxRegistry
            from .identity import preview_mailbox

            registry = registry or MailboxRegistry.load(config)
            try:
                profile = preview_mailbox(session, row, registry)
                from .replies import check_frozen_template

                check_frozen_template(profile, row)
                policy.require_frozen(session, row.message)
                send_ready = registry._ready(profile)
                from ..mail_runtime import MailRuntime

                runtime = session.get(MailRuntime, 1)
                send_ready = bool(
                    send_ready
                    and runtime
                    and runtime.send_enabled
                    and not safety.status(session, profile.smtp_from)["reason"]
                    and not policy.suppression(session, row.message["to"])
                    and session.get(
                        policy.ProviderHold, policy.provider_for(row.message["to"])
                    )
                    is None
                    and not safety.recipient_invalid(
                        session, profile.smtp_from, row.message["to"]
                    )
                )
                created = row.created_at.replace(tzinfo=timezone.utc)
                send_ready = send_ready and created >= utcnow() - timedelta(days=30)
                send_ready = (
                    send_ready
                    and session.scalar(
                        select(EmailSend.id).where(EmailSend.preview_id == row.id)
                    )
                    is None
                )
            except ApiError:
                send_ready = False
            return {
                "id": row.id,
                "mailbox_id": row.mailbox_id,
                "display_name": row.message.get("from_name"),
                "template_id": row.template_id,
                "template_version": row.template_version,
                "message": row.message,
                "created_at": row.created_at,
                "send_ready": send_ready,
            }

    def recover_interrupted(self):
        with self.sessions() as session:
            session.execute(
                update(EmailSend)
                .where(
                    EmailSend.state == "sending",
                    EmailSend.updated_at < utcnow() - timedelta(minutes=5),
                )
                .values(
                    state="unknown",
                    code="smtp_execution_interrupted",
                    updated_at=utcnow(),
                )
            )
            session.execute(
                update(EmailBounceRetry)
                .where(
                    EmailBounceRetry.state == "sending",
                    EmailBounceRetry.preview_id.in_(
                        select(EmailSend.preview_id).where(EmailSend.state == "unknown")
                    ),
                )
                .values(state="unknown")
            )
            session.commit()

    def get_receipt(self, send_id, token_id):
        self.recover_interrupted()
        with self.sessions() as session:
            row = session.get(EmailSend, send_id)
            if row is None or row.token_id != token_id:
                raise ApiError(404, "send_not_found", "Send receipt was not found.")
            data = receipt(row, receipt_context(session, row.preview_id))
            from .retries import details

            retry = session.get(EmailBounceRetry, row.id)
            attempt = (
                session.scalar(
                    select(EmailSend).where(EmailSend.preview_id == retry.preview_id)
                )
                if retry
                else None
            )
            data["bounce_retry"] = details(retry, attempt)
            return data

    def get_receipt_by_key(self, key, token_id):
        with self.sessions() as session:
            send_id = session.scalar(
                select(EmailSend.id).where(
                    EmailSend.token_id == token_id, EmailSend.idempotency_key == key
                )
            )
        if send_id is None:
            raise ApiError(
                404,
                "send_not_found",
                "No receipt is currently recorded for this key. This is not proof that an interrupted request cannot still create one; reconcile using the same preview and key.",
            )
        return self.get_receipt(send_id, token_id)

    def _existing(self, session, token_id, preview_id, key):
        row = session.scalar(
            select(EmailSend).where(
                EmailSend.token_id == token_id, EmailSend.idempotency_key == key
            )
        )
        if row is not None:
            if row.preview_id != preview_id:
                raise ApiError(
                    409,
                    "idempotency_conflict",
                    "This send key belongs to another preview.",
                )
            return receipt(row, receipt_context(session, row.preview_id))
        row = session.scalar(
            select(EmailSend).where(EmailSend.preview_id == preview_id)
        )
        if row is not None:
            # Another request may commit between the two SELECTs under READ COMMITTED.
            if row.token_id == token_id and row.idempotency_key == key:
                return receipt(row, receipt_context(session, row.preview_id))
            raise ApiError(
                409,
                "preview_already_sent",
                f"This preview already has a send attempt. Query receipt {row.id}.",
            )
        return None

    def send(
        self,
        token_id,
        preview_id,
        key,
        config,
        transport,
        *,
        registry=None,
        expected_mailbox_id: str | None = None,
    ):
        # Receipt replays remain available while another mail occupies the gate.
        with self.sessions() as session:
            frozen = session.get(EmailPreview, preview_id)
            if frozen is None or frozen.token_id != token_id:
                raise ApiError(404, "preview_not_found", "Preview was not found.")
            self.recover_interrupted()
            existing = self._existing(session, token_id, preview_id, key)
            if existing is not None:
                return existing
            if (
                expected_mailbox_id is not None
                and frozen.mailbox_id != expected_mailbox_id
            ):
                raise ApiError(
                    409,
                    "mailbox_queue_mismatch",
                    "This preview belongs to another mailbox queue.",
                )
        with runtime_gate(self.sessions, sending=True) as check:
            return self._send_guarded(
                token_id,
                preview_id,
                key,
                config,
                transport,
                registry=registry,
                runtime_check=check,
            )

    def _send_guarded(
        self, token_id, preview_id, key, config, transport, *, registry, runtime_check
    ):
        """Configuration may be in flux during hold; preflight only after the gate."""
        from ..mailboxes import MailboxRegistry
        from .identity import preview_mailbox

        with self.sessions() as session:
            frozen = session.get(EmailPreview, preview_id)
            registry = registry.current() if registry else MailboxRegistry.load(config)
            profile = preview_mailbox(session, frozen, registry)
            from .replies import check_frozen_template

            check_frozen_template(profile, frozen)
            config = registry.settings_for(profile.id)
            if (
                config.email_transport == "microsoft_graph"
                or config.smtp_auth == "microsoft_oauth"
            ):
                from .microsoft import MailOAuthError, read_store, token_path, client_id

                kind = (
                    "graph"
                    if config.email_transport == "microsoft_graph"
                    else "outlook"
                )
                try:
                    if (
                        kind == "outlook"
                        and config.smtp_username.casefold()
                        != config.smtp_from.casefold()
                    ):
                        raise MailOAuthError("mail_oauth_mailbox_mismatch")
                    app_id = client_id(config.microsoft_client_id)
                    read_store(
                        token_path(config, kind),
                        app_id,
                        config.smtp_from if kind == "graph" else config.smtp_username,
                        profile=kind,
                    )
                except (MailOAuthError, AttributeError) as exc:
                    raise ApiError(
                        409,
                        getattr(exc, "code", "mail_oauth_authorization_required"),
                        "Mailbox authorization must be verified before sending.",
                    ) from None
        with pacing.live_lock(
            self.sessions, config.smtp_from, config.email_send_interval_seconds
        ) as acquired:
            if not acquired:
                with self.sessions() as session:
                    existing = self._existing(session, token_id, preview_id, key)
                    if existing is not None:
                        return existing
                raise ApiError(
                    429,
                    "email_send_throttled",
                    "The sender is busy. No send attempt was created; retry this same confirmed preview and key after the delay.",
                    retryable=True,
                    retry_after_seconds=pacing.minimum_interval(
                        config.email_send_interval_seconds
                    ),
                )
            return self._send(
                token_id,
                preview_id,
                key,
                config,
                transport,
                registry=registry,
                runtime_check=runtime_check,
            )

    def _send(
        self,
        token_id,
        preview_id,
        key,
        config,
        transport,
        *,
        registry=None,
        runtime_check,
    ):
        preview = self.get_preview(preview_id, token_id, config, registry=registry)
        self.recover_interrupted()
        with self.sessions() as session:
            existing = self._existing(session, token_id, preview_id, key)
            if existing is not None:
                return existing
            if not preview["mailbox_id"]:
                raise ApiError(
                    409,
                    "mailbox_backfill_required",
                    "Mailbox identity must be verified before sending.",
                )
            safety.check(session, config.smtp_from)
            # Another request may have reserved this preview while we waited
            # for the sender lock. Do not wait on its unique key while holding
            # the lock needed by its final receipt transaction.
            existing = self._existing(session, token_id, preview_id, key)
            if existing is not None:
                return existing
            policy.check(session, preview["message"])
            from .retries import preflight

            retry, task_preview_id = preflight(session, preview_id, key)
            # Recheck queued batch state at the durable reservation boundary.
            from ..outreach import OutreachTask, OutreachRecipient

            task = session.scalar(
                select(OutreachTask)
                .join(OutreachRecipient)
                .where(OutreachRecipient.preview_id == task_preview_id)
                .with_for_update()
            )
            if task and task.state != "sending":
                raise ApiError(
                    409,
                    "outreach_task_paused",
                    "This batch is not sending. No attempt was created.",
                )
            if preview["message"].get("image_task_id"):
                from .formatting import resolve_images

                preview["message"] = resolve_images(
                    session, session.get(EmailPreview, preview_id), task
                )
            if preview["message"].get("format") not in {
                "plain_text",
                "rich_text",
                "signature_image",
            }:
                raise ApiError(
                    409,
                    "preview_format_retired",
                    "Create and approve a new plain-text draft; this older draft is no longer sendable.",
                )
            if not smtp_ready(config):
                raise ApiError(
                    503,
                    "configuration_missing",
                    "Email transport is not configured for sending.",
                )
            if preview["message"]["from"] != config.smtp_from:
                raise ApiError(
                    409,
                    "sender_changed",
                    "The sender changed; create and confirm a new preview.",
                )
            created = preview["created_at"]
            if created.replace(tzinfo=timezone.utc) < utcnow() - timedelta(days=30):
                raise ApiError(
                    409, "preview_expired", "Create and confirm a fresh preview."
                )
            send_id = str(uuid4())
            if safety.recipient_invalid(
                session, config.smtp_from, preview["message"]["to"]
            ):
                # Durable, idempotent exclusion receipt; no gate reservation,
                # transport request or usage charge is created for this address.
                session.add(
                    EmailSend(
                        id=send_id,
                        token_id=token_id,
                        preview_id=preview_id,
                        idempotency_key=key,
                        state="failed",
                        code="email_recipient_invalid",
                        diagnostics={"provider": "local", "transport_attempted": False},
                    )
                )
                session.commit()
                return self.get_receipt(send_id, token_id)
            retry_after = pacing.reserve(
                session,
                config.smtp_from,
                send_id,
                utcnow(),
                config.email_send_interval_seconds,
            )
            if retry_after is not None:
                # Persist a possible stale-owner recovery cooldown. No EmailSend
                # has been added yet; busy requests never consume their preview.
                session.commit()
                # A duplicate can have committed while this request waited on the gate.
                existing = self._existing(session, token_id, preview_id, key)
                if existing is not None:
                    return existing
                raise ApiError(
                    429,
                    "email_send_throttled",
                    "The sender is busy or cooling down. No send attempt was created; retry this same confirmed preview and key after the delay.",
                    retryable=True,
                    retry_after_seconds=retry_after,
                )
            sent_at = utcnow()
            policy.reserve(session, sent_at)
            row = EmailSend(
                id=send_id,
                token_id=token_id,
                preview_id=preview_id,
                idempotency_key=key,
                state="sending",
                created_at=sent_at,
            )
            session.add(row)
            if retry is not None:
                retry.state = "sending"
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                existing = self._existing(session, token_id, preview_id, key)
                if existing is None:
                    raise
                return existing
        # Durable reservation precedes the external side effect. No auto retry.
        try:
            runtime_check()
            outbound = preview["message"]
            if config.email_transport == "smtp" and config.smtp_save_sent_copy:
                outbound = dict(outbound, _smtp_date=format_datetime(sent_at))
            outcome = transport(config, outbound, send_id)
            if outcome.get("state") not in {"sent", "failed", "unknown"}:
                raise ValueError()
        except Exception:
            outcome = {"state": "unknown", "code": "smtp_execution_uncertain"}
        from .sent_copy import enabled, archive_sent_copy

        if outcome["state"] == "sent" and preview["message"].get("reply_context"):
            outcome["diagnostics"] = {
                **(outcome.get("diagnostics") or {}),
                "accepted_at": utcnow().isoformat(),
            }
        archive = outcome["state"] == "sent" and enabled(config)
        if archive:
            outcome["diagnostics"] = {
                **(outcome.get("diagnostics") or {}),
                "sent_copy": {"state": "pending", "code": None},
            }
        with self.sessions() as session:
            # Match reservation/inbox lock order: sender, then send/retry rows.
            # Taking this after UPDATE EmailSend can deadlock a concurrent replay.
            safety.locked(session, config.smtp_from)
            session.execute(
                update(EmailSend)
                .where(EmailSend.id == send_id, EmailSend.state == "sending")
                .values(
                    state=outcome["state"],
                    code=outcome.get("code"),
                    diagnostics=outcome.get("diagnostics"),
                    updated_at=utcnow(),
                )
            )
            pacing.finish(
                session,
                config.smtp_from,
                send_id,
                utcnow(),
                config.email_send_interval_seconds,
            )
            policy.observe(session, preview["message"], outcome.get("diagnostics"))
            if outcome.get("code") in {
                "smtp_authentication_rejected",
                "smtp_mailbox_auth_disabled",
            }:
                safety.trip(session, config.smtp_from, "smtp_authentication_rejected")
            if outcome.get("code") == "graph_rate_limited":
                safety.trip(session, config.smtp_from, "provider_rate_limited")
            from .retries import finish

            finish(session, preview_id, outcome, utcnow())
            if (
                outcome["state"] == "failed"
                and outcome.get("diagnostics", {}).get("action") == "failed"
            ):
                from .retries import observe

                session.flush()
                observe(
                    session,
                    session.get(EmailSend, send_id),
                    outcome["diagnostics"],
                    utcnow(),
                )
            session.commit()
        # Persist SMTP acceptance BEFORE IMAP. Archive errors must never turn
        # an accepted message into failed/unknown or make it eligible to resend.
        if archive:
            try:
                archive_sent_copy(
                    self.sessions, send_id, config, raw=outcome.get("_sent_copy_mime")
                )
            except Exception:
                # A failed DB write leaves durable "pending", not a send failure.
                import logging

                logging.getLogger(__name__).warning(
                    "Sent copy incomplete for send %s; SMTP receipt preserved", send_id
                )
        return self.get_receipt(send_id, token_id)
