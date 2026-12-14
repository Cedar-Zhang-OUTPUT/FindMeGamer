"""Frozen, explicitly approved batches; delivery reuses single-send reservations."""

from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
import secrets
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, Request
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
    ValidationError,
)
from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column, defer, load_only

from .auth import Principal, require_scope
from .db import Base
from .email.models import EmailPreview, EmailSend, EmailBounceRetry
from .email.routes import PreviewRequest, result
from .email.sending import SendStore, smtp_ready, email_address
from .email.templates import get_template, render_template
from .errors import ApiError
from .usage import Ledger


class OutreachTask(Base):
    __tablename__ = "outreach_tasks"
    __table_args__ = (UniqueConstraint("token_id", "idempotency_key"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    token_id: Mapped[str] = mapped_column(ForeignKey("access_tokens.id"))
    mailbox_id: Mapped[str | None] = mapped_column(
        ForeignKey("mailbox_identities.id"), nullable=True
    )
    idempotency_key: Mapped[str] = mapped_column(String(200))
    fingerprint: Mapped[str] = mapped_column(String(64))
    revision: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(30))
    name: Mapped[str] = mapped_column(String(200))
    run_id: Mapped[str] = mapped_column(String(100))
    template: Mapped[dict] = mapped_column(JSON)


class OutreachRecipient(Base):
    __tablename__ = "outreach_recipients"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("outreach_tasks.id"), index=True)
    creator_id: Mapped[str] = mapped_column(String(300))
    preview_id: Mapped[str] = mapped_column(
        ForeignKey("email_previews.id"), unique=True
    )


class RecipientInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    creator_id: str = Field(min_length=1, max_length=300)
    to: str = Field(max_length=254)
    variables: dict[str, str]

    @field_validator("to")
    @classmethod
    def validate_to(cls, value):
        return email_address(value)


class CustomTemplateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    subject: str = Field(min_length=1, max_length=998)
    text: str = Field(min_length=1, max_length=50000)

    @model_validator(mode="after")
    def validate_template(self):
        from string import Template

        if not self.subject.strip() or not self.text.strip():
            raise ValueError("Custom subject and text must not be blank.")
        if any(ord(c) < 32 or ord(c) == 127 for c in self.subject):
            raise ValueError("Subject must not contain control characters.")
        for value in (self.subject, self.text):
            if not Template(value).is_valid():
                raise ValueError(
                    "Use ${variable} placeholders; escape literal dollars as $$."
                )
        if len(self.variable_names()) > 50:
            raise ValueError("Use at most 50 custom template variables.")
        return self

    def variable_names(self):
        from string import Template

        return sorted(
            set(
                Template(self.subject).get_identifiers()
                + Template(self.text).get_identifiers()
            )
        )

    def definition(self):
        return {
            "id": "custom-message",
            "version": "1",
            "custom_template": True,
            "subject": self.subject,
            "text": self.text,
            "variables": {
                name: {"type": "text", "required": True}
                for name in self.variable_names()
            },
        }


class TaskInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mailbox_id: str | None = Field(default=None, max_length=40)
    name: str = Field(min_length=1, max_length=200)
    template_id: str | None = Field(default=None, max_length=100)
    template_version: str | None = Field(default=None, max_length=40)
    inline_images: dict[str, str] = Field(default_factory=dict, max_length=5)
    custom_template: CustomTemplateInput | None = None
    body_format: Literal["plain_text", "markdown"] = "plain_text"
    recipients: list[RecipientInput] = Field(min_length=1, max_length=1000)

    @model_validator(mode="after")
    def template_choice(self):
        if self.custom_template is not None:
            if (
                not self.mailbox_id
                or not self.mailbox_id.strip()
                or self.template_id is not None
                or self.template_version is not None
            ):
                raise ValueError(
                    "Custom templates require mailbox_id and no registered template selection."
                )
            for recipient in self.recipients:
                if any(len(value) > 3000 for value in recipient.variables.values()):
                    raise ValueError(
                        "Custom template variable values must be at most 3000 characters."
                    )
        elif self.inline_images:
            raise ValueError("Inline images require a custom template.")
        elif not self.template_id or not self.template_version:
            raise ValueError("Select a versioned template or provide custom_template.")
        return self


class TaskControl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal[True]


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal[True]
    revision: str


router = APIRouter()
owner = require_scope("email:send")


def digest(value):
    return sha256(value.encode()).hexdigest()


def owned(session, task_id, token_id, *, lock=False, summary=False):
    query = select(OutreachTask).where(
        OutreachTask.id == task_id, OutreachTask.token_id == token_id
    )
    if summary:
        query = query.options(defer(OutreachTask.template, raiseload=True))
    if lock:
        query = query.with_for_update()
    task = session.scalar(query)
    if task is None or task.token_id != token_id:
        raise ApiError(404, "task_not_found", "Task was not found.")
    return task


def view(sessions, task_id, token_id, *, summary=False):
    SendStore(sessions).recover_interrupted()
    with sessions() as session:
        task = owned(session, task_id, token_id, summary=summary)
        query = (
            select(
                OutreachRecipient,
                EmailPreview,
                EmailSend,
                EmailPreview.message["from"].as_string(),
                EmailPreview.message["to"].as_string(),
            )
            .join(EmailPreview, OutreachRecipient.preview_id == EmailPreview.id)
            .outerjoin(EmailSend, EmailSend.preview_id == EmailPreview.id)
            .where(OutreachRecipient.task_id == task_id)
            .order_by(EmailPreview.created_at, OutreachRecipient.id)
        )
        if summary:
            # Do not load megabytes of frozen images just to count send states.
            query = query.options(defer(EmailPreview.message, raiseload=True))
        rows = session.execute(query).all()
        from .email.inbox import EmailReply
        from .email.retries import details

        send_ids = [s.id for _, _, s, _, _ in rows if s]
        retry_rows = (
            session.execute(
                select(EmailBounceRetry, EmailSend)
                .outerjoin(
                    EmailSend, EmailSend.preview_id == EmailBounceRetry.preview_id
                )
                .where(EmailBounceRetry.original_send_id.in_(send_ids))
            ).all()
            if send_ids
            else []
        )
        roots = {ident: ident for ident in send_ids}
        retries = {}
        # Read all bounded retry generations so a queued second/third retry is
        # never presented as a completed batch and intermediate human replies remain visible.
        for generation in range(3):
            next_ids = []
            for retry, attempt in retry_rows:
                root = roots[retry.original_send_id]
                retries[root] = (retry, attempt)
                if attempt:
                    roots[attempt.id] = root
                    next_ids.append(attempt.id)
            send_ids.extend(next_ids)
            if not next_ids or generation == 2:
                break
            retry_rows = session.execute(
                select(EmailBounceRetry, EmailSend)
                .outerjoin(
                    EmailSend, EmailSend.preview_id == EmailBounceRetry.preview_id
                )
                .where(EmailBounceRetry.original_send_id.in_(next_ids))
            ).all()
        reply_query = (
            select(EmailReply)
            .where(EmailReply.send_id.in_(send_ids))
            .order_by(EmailReply.received_at)
        )
        if summary:
            reply_query = reply_query.options(
                load_only(EmailReply.send_id, EmailReply.kind, raiseload=True)
            )
        replies = session.scalars(reply_query).all() if send_ids else []
        grouped = {}
        for reply in replies:
            grouped.setdefault(reply.send_id, []).append(
                {
                    key: getattr(reply, key)
                    for key in (
                        ("kind",)
                        if summary
                        else (
                            "id",
                            "send_id",
                            "kind",
                            "sender",
                            "subject",
                            "body",
                            "received_at",
                            "diagnostics",
                        )
                    )
                }
            )
        recipients = []
        from .email import policy

        for r, p, s, _, address in rows:
            retry, attempt = retries.get(s.id, (None, None)) if s else (None, None)
            messages = [
                message
                for ident, messages_for_send in grouped.items()
                if s and roots.get(ident) == s.id
                for message in messages_for_send
            ]
            latest_messages = grouped.get(attempt.id, []) if attempt else messages
            kinds = {m["kind"] for m in latest_messages}
            if any(m["kind"] == "human" for m in messages):
                kinds.add("human")
            retry_data = details(retry, attempt)
            current = attempt or s
            suppressed = (
                policy.suppression(session, address) if current is None else None
            )
            reply_state = (
                "replied"
                if "human" in kinds
                else (
                    "bounced"
                    if "bounce" in kinds
                    else "automatic" if "automatic" in kinds else "no_reply"
                )
            )
            recipients.append(
                {
                    "id": r.id,
                    "creator_id": r.creator_id,
                    "preview_id": p.id,
                    # Polling must not repeat binary assets for every recipient.
                    # Copy, never mutate the frozen payload used by the sender.
                    # The owned /v1/email/previews/{preview_id} retains all assets.
                    "message": (
                        {}
                        if summary
                        else {
                            key: value
                            for key, value in p.message.items()
                            if key
                            not in {
                                "signature_png_base64",
                                "footer_png_base64",
                                "footer_jpeg_base64",
                            }
                        }
                    ),
                    "state": (
                        current.state
                        if current
                        else "failed" if suppressed else "pending"
                    ),
                    "code": (
                        current.code
                        if current
                        else "email_recipient_suppressed" if suppressed else None
                    ),
                    "diagnostics": (
                        current.diagnostics
                        if current
                        else (
                            {
                                "provider": "local",
                                "transport_attempted": False,
                                "suppression_reason": suppressed,
                            }
                            if suppressed
                            else None
                        )
                    ),
                    "bounce_retry": retry_data,
                    "reply_state": reply_state,
                    "replies": messages,
                }
            )
        stats = {
            key: sum(r["state"] == key for r in recipients)
            for key in ("sent", "failed", "unknown", "sending", "pending")
        }
        stats.update(
            {
                key: sum(r["reply_state"] == value for r in recipients)
                for key, value in (
                    ("replied", "replied"),
                    ("automatic", "automatic"),
                    ("bounced", "bounced"),
                )
            }
        )
        stats.update(
            {
                "retry_"
                + state: sum(
                    r["bounce_retry"] is not None
                    and r["bounce_retry"]["state"] == state
                    for r in recipients
                )
                for state in (
                    "queued",
                    "sending",
                    "sent",
                    "failed",
                    "unknown",
                    "cancelled",
                )
            }
        )
        replied_sent = sum(
            r["state"] == "sent" and r["reply_state"] == "replied" for r in recipients
        )
        stats["reply_rate"] = replied_sent / stats["sent"] if stats["sent"] else None
        state = task.state
        if state == "sending" and not any(
            stats[k] for k in ("pending", "sending", "retry_queued", "retry_sending")
        ):
            state = (
                "finished_with_issues"
                if stats["failed"] + stats["unknown"] + stats["bounced"]
                else "completed"
            )
        from .email.safety import status as sender_status

        from .email.replies import history_summary

        sender = rows[0][3] if rows else None
        return {
            "id": task.id,
            "mailbox_id": task.mailbox_id,
            "sender": sender,
            "display_name": (
                session.scalar(
                    select(EmailPreview.message["from_name"].as_string())
                    .join(
                        OutreachRecipient,
                        OutreachRecipient.preview_id == EmailPreview.id,
                    )
                    .where(OutreachRecipient.task_id == task_id)
                    .limit(1)
                )
            ),
            "template_version": (
                session.scalar(
                    select(OutreachTask.template["version"].as_string()).where(
                        OutreachTask.id == task_id
                    )
                )
                if summary
                else task.template.get("version")
            ),
            "name": task.name,
            "revision": task.revision,
            "state": state,
            "stats": stats,
            "sender_safety": sender_status(session, sender) if sender else None,
            **history_summary(session, token_id, task_id),
            **(
                {}
                if summary
                else {
                    "template": {
                        k: v for k, v in task.template.items() if k != "_image_data"
                    },
                    "recipients": recipients,
                }
            ),
        }


@router.post("/v1/outreach/tasks", status_code=201)
def create_task(
    request: Request,
    body: TaskInput,
    idempotency_key: str = Header(min_length=1, max_length=200),
    principal: Principal = Depends(owner),
):
    sessions = request.app.state.sessions
    registry = request.app.state.mailboxes.current()
    payload = body.model_dump()
    if not body.inline_images:
        payload.pop("inline_images")
    if body.custom_template is None:
        payload.pop("custom_template")
    if body.body_format == "plain_text":
        payload.pop("body_format")
    legacy_payload = {
        key: value for key, value in payload.items() if key != "mailbox_id"
    }
    legacy_fingerprint = digest(json.dumps(legacy_payload, sort_keys=True))

    def selected():
        return registry.select(body.mailbox_id, allow_legacy=True)

    def fingerprint_for(profile):
        return digest(
            json.dumps(
                {
                    **payload,
                    "mailbox_id": profile.id,
                    "display_name": profile.display_name,
                },
                sort_keys=True,
            )
        )

    def existing(session):
        task = session.scalar(
            select(OutreachTask).where(
                OutreachTask.token_id == principal.id,
                OutreachTask.idempotency_key == idempotency_key,
            )
        )
        if task and body.mailbox_id is None and task.fingerprint == legacy_fingerprint:
            return task
        if task and task.fingerprint != fingerprint_for(selected()):
            raise ApiError(
                409,
                "idempotency_conflict",
                "This key belongs to different task contents.",
            )
        return task

    with sessions() as session:
        old = existing(session)
        if old:
            return result(request, view(sessions, old.id, principal.id))
        profile = selected()
        from .email.templates import check_mailbox_template

        if body.custom_template is None:
            check_mailbox_template(profile, body.template_id)
        from .email.identity import register_identities

        register_identities(session, registry)
        definition = (
            body.custom_template.definition()
            if body.custom_template
            else get_template(body.template_id, body.template_version)
        )
        from .email.formatting import embed_images, prepare_images, public_message

        prepared = prepare_images(body.inline_images)
        task = OutreachTask(
            id=str(uuid4()),
            token_id=principal.id,
            idempotency_key=idempotency_key,
            mailbox_id=profile.id,
            fingerprint=fingerprint_for(profile),
            revision=secrets.token_hex(32),
            name=body.name,
            state="awaiting_approval",
            run_id=request.state.run_id,
            template=(
                {**definition, "_image_data": body.inline_images}
                if prepared
                else definition
            ),
        )
        session.add(task)
        try:
            session.flush()
        except IntegrityError:
            session.rollback()
            old = existing(session)
            if old is None:
                raise
            return result(request, view(sessions, old.id, principal.id))
        seen = set()
        for entry in body.recipients:
            identity = entry.to.casefold()
            if identity in seen:
                raise ApiError(
                    422,
                    "duplicate_recipient",
                    "Use each recipient email only once per task.",
                )
            seen.add(identity)
            from .email.formatting import format_body

            rendered = render_template(definition, entry.variables)
            if body.custom_template is not None:
                # Apply the same final subject/body limits as individual custom mail.
                try:
                    PreviewRequest(
                        mailbox_id=profile.id,
                        to=entry.to,
                        subject=rendered["subject"],
                        text=rendered["text"],
                    )
                except ValidationError:
                    raise ApiError(
                        422,
                        "custom_template_invalid",
                        "Rendered custom subject or body exceeds limits or contains invalid characters.",
                    ) from None
                rendered["custom_message"] = True
            message = format_body(rendered, body.body_format)
            if body.custom_template is not None:
                message = embed_images(
                    message,
                    {
                        "text": body.custom_template.text,
                        "inline_images": body.inline_images,
                    },
                    prepared=prepared,
                )
                if prepared:
                    message = public_message(message)
                    message["image_task_id"] = task.id
            message.update(
                {
                    "to": entry.to,
                    "from": profile.smtp_from or None,
                    "from_name": profile.display_name,
                }
            )
            from .email import policy

            message = policy.freeze(session, message, request.app.state.settings)
            preview = EmailPreview(
                id=str(uuid4()),
                token_id=principal.id,
                mailbox_id=profile.id,
                template_id=definition["id"],
                template_version=definition["version"],
                message=message,
            )
            session.add(preview)
            session.flush()
            session.add(
                OutreachRecipient(
                    id=str(uuid4()),
                    task_id=task.id,
                    creator_id=entry.creator_id,
                    preview_id=preview.id,
                )
            )
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            task = existing(session)
            if task is None:
                raise
        return result(request, view(sessions, task.id, principal.id))


@router.get("/v1/outreach/tasks")
def list_tasks(request: Request, principal: Principal = Depends(owner)):
    with request.app.state.sessions() as session:
        tasks = session.execute(
            select(OutreachTask, OutreachTask.template["version"].as_string())
            .options(defer(OutreachTask.template, raiseload=True))
            .where(OutreachTask.token_id == principal.id)
        ).all()
        from .email.safety import status as sender_status

        entries = []
        for task, version in tasks:
            # Extract only approval metadata, never frozen image/body JSON.
            metadata = session.execute(
                select(
                    EmailPreview.message["from"].as_string(),
                    EmailPreview.message["from_name"].as_string(),
                )
                .join(
                    OutreachRecipient, OutreachRecipient.preview_id == EmailPreview.id
                )
                .where(OutreachRecipient.task_id == task.id)
                .limit(1)
            ).first()
            sender, display_name = metadata if metadata else (None, None)
            entries.append(
                {
                    "id": task.id,
                    "state": task.state,
                    "name": task.name,
                    "mailbox_id": task.mailbox_id,
                    "sender": sender,
                    "display_name": display_name,
                    "template_version": version,
                    "sender_safety": sender_status(session, sender) if sender else None,
                }
            )
        return result(request, entries)


@router.get("/v1/outreach/tasks/{task_id}")
def get_task(
    request: Request,
    task_id: str,
    principal: Principal = Depends(owner),
    summary: bool = False,
):
    data = view(request.app.state.sessions, task_id, principal.id, summary=summary)
    from .email.inbox import monitoring_status

    # A task keeps its original mailbox identity across sender migrations.
    # Never substitute the process-global (legacy) sender's IMAP cursor.
    mailbox_id = data["mailbox_id"]
    if mailbox_id is None:
        data["monitoring"] = {
            "state": "unavailable",
            "last_success": None,
            "error": "mailbox_backfill_required",
        }
    else:
        registry = request.app.state.mailboxes.current()
        try:
            settings = registry.settings_for(mailbox_id)
        except ApiError as exc:
            if exc.code not in {"mailbox_disabled", "mailbox_not_found"}:
                raise
            # Historical tasks remain readable after their mailbox is retired.
            data["monitoring"] = {
                "state": (
                    "disabled" if exc.code == "mailbox_disabled" else "unavailable"
                ),
                "last_success": None,
                "error": None if exc.code == "mailbox_disabled" else exc.code,
            }
        else:
            data["monitoring"] = monitoring_status(request.app.state.sessions, settings)
    return result(request, data)


def control_task(request, task_id, principal, target):
    sessions = request.app.state.sessions
    with sessions() as session:
        # Serialize with transport reservation and start/stop. An already
        # reserved transport may finish, but no new reservation can pass.
        task = owned(session, task_id, principal.id, lock=True)
        previous = task.state
        terminal = {
            "stopped",
            "cancelled",
            "terminated",
            "completed",
            "finished_with_issues",
        }
        if task.state not in terminal:
            task.state = target
        session.commit()
    data = view(sessions, task_id, principal.id, summary=True)
    data["control"] = {
        "previous_state": previous,
        "requested_state": target,
        "in_flight": data["stats"]["sending"] + data["stats"].get("retry_sending", 0),
        "already_in_flight_may_finish": True,
        "history_preserved": True,
    }
    return result(request, data)


@router.post("/v1/outreach/tasks/{task_id}/pause")
def pause_task(
    request: Request,
    task_id: str,
    body: TaskControl,
    principal: Principal = Depends(owner),
):
    return control_task(request, task_id, principal, "paused")


@router.post("/v1/outreach/tasks/{task_id}/stop")
def stop_task(
    request: Request,
    task_id: str,
    body: TaskControl,
    principal: Principal = Depends(owner),
):
    return control_task(request, task_id, principal, "stopped")


@router.post("/v1/outreach/tasks/{task_id}/start")
def start_task(
    request: Request,
    task_id: str,
    body: Approval,
    principal: Principal = Depends(owner),
):
    sessions, settings = request.app.state.sessions, request.app.state.settings
    with sessions() as session:
        # Match send reservation lock order: policy before task/sender locks.
        from .email import policy

        policy.locked(session)
        task = owned(session, task_id, principal.id, lock=True)
        if task.revision != body.revision:
            raise ApiError(
                409, "revision_mismatch", "Review and confirm this exact task revision."
            )
        if task.state not in {"awaiting_approval", "blocked", "paused", "sending"}:
            raise ApiError(
                409,
                "task_not_resumable",
                "This task cannot be restarted. Its history is preserved.",
            )
        if task.state in {"awaiting_approval", "blocked", "paused"}:
            from .email.safety import check
            from .email.identity import preview_mailbox

            registry = request.app.state.mailboxes.current()
            if task.mailbox_id is None:
                raise ApiError(
                    409,
                    "mailbox_backfill_required",
                    "Mailbox identity must be verified before approval.",
                )
            settings = registry.settings_for(task.mailbox_id)
            check(session, settings.smtp_from)
            if not smtp_ready(settings):
                raise ApiError(
                    503, "smtp_not_configured", "Configure SMTP before starting."
                )
            for preview in session.scalars(
                select(EmailPreview)
                .join(OutreachRecipient)
                .where(OutreachRecipient.task_id == task_id)
            ):
                if preview.mailbox_id != task.mailbox_id:
                    raise ApiError(
                        409,
                        "mailbox_identity_conflict",
                        "Task and preview mailbox identities differ.",
                    )
                profile = preview_mailbox(session, preview, registry)
                from .email.replies import check_frozen_template

                check_frozen_template(profile, preview, status_code=409)
                if preview.message.get("format") not in {
                    "plain_text",
                    "rich_text",
                    "signature_image",
                }:
                    raise ApiError(
                        409,
                        "preview_format_retired",
                        "Create and review a task using a current supported template.",
                    )
                if preview.message["from"] != settings.smtp_from:
                    raise ApiError(
                        409,
                        "sender_changed",
                        "Create and review a new task with the configured sender.",
                    )
                created = (
                    preview.created_at.replace(tzinfo=timezone.utc)
                    if preview.created_at.tzinfo is None
                    else preview.created_at
                )
                if created < datetime.now(timezone.utc) - timedelta(days=30):
                    raise ApiError(
                        409, "preview_expired", "Create and review a fresh task."
                    )
            task.state = "sending"
            session.commit()
    return result(request, view(sessions, task_id, principal.id))


def pending(sessions, *, mailbox_id: str):
    from .email import policy, safety

    SendStore(sessions).recover_interrupted()
    with sessions() as session:
        if policy.snapshot(session)["remaining"] == 0:
            return []
        candidates = session.execute(
            select(
                OutreachRecipient.id,
                EmailPreview.message["to"].as_string(),
                EmailPreview.message["from"].as_string(),
            )
            .join(OutreachTask)
            .join(EmailPreview, EmailPreview.id == OutreachRecipient.preview_id)
            .outerjoin(EmailSend, EmailSend.preview_id == OutreachRecipient.preview_id)
            .where(
                OutreachTask.state == "sending",
                EmailSend.id.is_(None),
                OutreachTask.mailbox_id == mailbox_id,
            )
            .order_by(OutreachRecipient.id)
        )
        result = []
        for ident, recipient, sender in candidates:
            if (
                policy.suppression(session, recipient)
                or safety.status(session, sender)["reason"]
                or session.get(policy.ProviderHold, policy.provider_for(recipient))
            ):
                continue
            result.append(ident)
            if len(result) == 20:
                break
        return result


def process_recipient(
    sessions,
    recipient_id,
    settings,
    transport,
    *,
    expected_mailbox_id: str | None = None,
    registry=None,
):
    with sessions() as session:
        recipient = session.get(OutreachRecipient, recipient_id)
        if recipient is None:
            return
        task = session.get(OutreachTask, recipient.task_id)
        if expected_mailbox_id is not None and task.mailbox_id != expected_mailbox_id:
            return {"code": "mailbox_queue_mismatch", "transport_attempted": False}
        if task.state != "sending":
            return

        def tracked(config, message, send_id):
            ledger = Ledger(sessions)
            key = "smtp:" + send_id
            ledger.start(key, task.token_id, task.run_id, "smtp", "send")
            try:
                outcome = transport(config, message, send_id)
            except Exception:
                ledger.finish(key, "unknown")
                raise
            ledger.finish(key, outcome["state"])
            return outcome

        try:
            SendStore(sessions).send(
                task.token_id,
                recipient.preview_id,
                "outreach:" + recipient.id,
                settings,
                tracked,
                registry=registry,
                expected_mailbox_id=expected_mailbox_id,
            )
        except ApiError as exc:
            if exc.code in {
                "mailbox_queue_mismatch",
                "mail_service_maintenance",
                "email_recipient_suppressed",
                "email_provider_paused",
            }:
                return {"code": exc.code, "transport_attempted": False}
            if exc.code in {"email_send_throttled", "email_daily_quota_exhausted"}:
                # No send reservation or provider call occurred. Keep this approved
                # recipient pending for a later dispatcher tick, not failed/blocked.
                return
            # Configuration/preflight failures must not spin endlessly in the dispatcher.
            session.execute(
                update(OutreachTask)
                .where(OutreachTask.id == task.id, OutreachTask.state == "sending")
                .values(state="blocked")
            )
            session.commit()
            raise
