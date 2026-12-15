from fastapi import APIRouter, Depends, Header, Request, Query
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..auth import Principal, require_scope, authenticate
from .templates import get_template, list_templates
from .jobs import JobStore
from .urls import public_url
from .evidence import ContactEvidence
from .sending import SendStore, email_address
from typing import Literal
from ..usage import Ledger

router = APIRouter(prefix="/v1/email")


@router.get("/inbox")
def inbox_messages(
    request: Request,
    mailbox_id: str = Query(min_length=1, max_length=40),
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=80),
    message_id: str | None = Query(default=None, max_length=80),
    principal: Principal = Depends(require_scope("email:read")),
):
    from .folders import read_inbox
    from ..errors import ApiError

    if cursor and message_id:
        raise ApiError(
            422, "inbox_reference_invalid", "Use cursor or message_id, not both."
        )
    config = request.app.state.mailboxes.current().settings_for(mailbox_id)
    return result(
        request,
        read_inbox(
            config, mailbox_id, limit=limit, cursor=cursor, message_id=message_id
        ),
    )


@router.get("/sent")
def sent_messages(
    request: Request,
    mailbox_id: str = Query(min_length=1, max_length=40),
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=80),
    message_id: str | None = Query(default=None, max_length=80),
    principal: Principal = Depends(require_scope("email:read")),
):
    from .sent import read_sent
    from ..errors import ApiError

    if cursor and message_id:
        raise ApiError(
            422, "sent_reference_invalid", "Use cursor or message_id, not both."
        )
    config = request.app.state.mailboxes.current().settings_for(mailbox_id)
    return result(
        request,
        read_sent(
            config, mailbox_id, limit=limit, cursor=cursor, message_id=message_id
        ),
    )


@router.get("/mailboxes")
def mailboxes(request: Request, principal: Principal = Depends(authenticate)):
    from ..errors import ApiError

    if not {"email:send", "email:read"}.intersection(principal.scopes):
        raise ApiError(
            403, "insufficient_scope", "This token does not allow this operation."
        )
    return {
        "data": request.app.state.mailboxes.current().public_entries(),
        "meta": {"request_id": request.state.request_id, "mailboxes_version": 1},
    }


def preview_result(request, preview):
    from .formatting import public_message

    return result(request, {**preview, "message": public_message(preview["message"])})


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mailbox_id: str | None = Field(default=None, max_length=40)
    template_id: str | None = Field(default=None, max_length=100)
    template_version: str | None = Field(default=None, max_length=40)
    variables: dict[str, str] = Field(default_factory=dict)
    subject: str | None = Field(default=None, min_length=1, max_length=998)
    text: str | None = Field(default=None, min_length=1, max_length=50000)
    inline_images: dict[str, str] = Field(default_factory=dict, max_length=5)
    body_format: Literal["plain_text", "markdown"] = "plain_text"
    to: str = Field(max_length=254)

    @field_validator("to")
    @classmethod
    def validate_to(cls, value):
        return email_address(value)

    @model_validator(mode="after")
    def content_choice(self):
        if self.template_id is not None:
            if (
                not self.template_version
                or self.subject is not None
                or self.text is not None
            ):
                raise ValueError(
                    "Choose a versioned template or custom subject and text, not both."
                )
        elif (
            not self.mailbox_id
            or not self.mailbox_id.strip()
            or not self.subject
            or not self.subject.strip()
            or not self.text
            or not self.text.strip()
            or self.template_version is not None
            or self.variables
        ):
            raise ValueError(
                "Custom mail requires mailbox_id, subject and text, with no template variables."
            )
        if self.subject is not None and any(
            ord(c) < 32 or ord(c) == 127 for c in self.subject
        ):
            raise ValueError(
                "Subject must be a single line without control characters."
            )
        return self


class ReplyPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reply_id: str | None = Field(default=None, min_length=1, max_length=36)
    folder: str | None = Field(default=None, min_length=1, max_length=512)
    folder_id: str | None = Field(default=None, min_length=1, max_length=80)
    inbox_id: str | None = Field(default=None, min_length=1, max_length=80)
    sent_id: str | None = Field(default=None, min_length=1, max_length=80)
    message_id: str | None = Field(default=None, min_length=1, max_length=500)
    mailbox_id: str = Field(min_length=1, max_length=40)
    template_id: str | None = Field(default=None, max_length=100)
    template_version: str | None = Field(default=None, max_length=40)
    variables: dict[str, str] = Field(default_factory=dict)
    text: str | None = Field(default=None, min_length=1, max_length=50000)
    inline_images: dict[str, str] = Field(default_factory=dict, max_length=5)
    body_format: Literal["plain_text", "markdown"] = "plain_text"
    text_confirmed: Literal[True] | None = None
    recipient_mode: Literal["sender", "reply_to"] = "sender"

    @model_validator(mode="after")
    def source_choice(self):
        from .threading import valid_message_id

        if (self.folder is None) != (self.folder_id is None):
            raise ValueError("Select folder and folder_id together.")
        if (
            sum(
                v is not None
                for v in (self.reply_id, self.inbox_id, self.sent_id, self.message_id, self.folder_id)
            )
            != 1
        ):
            raise ValueError(
                "Select exactly one reply_id, inbox_id, sent_id, message_id or folder + folder_id."
            )
        if self.message_id is not None and not valid_message_id(self.message_id):
            raise ValueError(
                "Use a complete RFC Message-ID enclosed in angle brackets."
            )
        return self

    @model_validator(mode="after")
    def content_choice(self):
        if self.template_id:
            if (
                self.template_id == "custom-reply"
                or not self.template_version
                or self.text is not None
                or self.text_confirmed is not None
            ):
                raise ValueError(
                    "Choose a versioned reply template or confirmed custom text, not both."
                )
        elif (
            not self.text
            or not self.text.strip()
            or self.text_confirmed is not True
            or self.template_version
            or self.variables
        ):
            raise ValueError(
                "Custom text requires text_confirmed=true and no template variables."
            )
        if any(len(v) > 300 or "\r" in v or "\n" in v for v in self.variables.values()):
            raise ValueError(
                "Reply template variables must be single-line text up to 300 characters."
            )
        return self


@router.post("/reply-previews", status_code=201)
def create_reply_preview(
    request: Request,
    body: ReplyPreviewRequest,
    principal: Principal = Depends(require_scope("email:send")),
):
    from .replies import create_reply_preview as prepare
    from ..errors import ApiError

    if body.reply_id is None and "email:read" not in principal.scopes:
        raise ApiError(
            403,
            "insufficient_scope",
            "Mailbox replies require email:read and email:send.",
        )

    return preview_result(
        request,
        prepare(
            request.app.state.sessions,
            principal.id,
            body.model_dump(),
            request.app.state.settings,
            request.app.state.mailboxes.current(),
        ),
    )


@router.get("/reply-history")
def read_reply_history(
    request: Request,
    task_id: str = Query(min_length=1, max_length=36),
    creator_id: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=10, ge=1, le=20),
    cursor: str | None = Query(default=None, max_length=36),
    principal: Principal = Depends(require_scope("email:send")),
):
    from .replies import reply_history

    return result(
        request,
        reply_history(
            request.app.state.sessions,
            principal.id,
            task_id,
            creator_id=creator_id,
            limit=limit,
            cursor=cursor,
        ),
    )


@router.get("/replies/{reply_id}")
def read_reply(
    request: Request,
    reply_id: str,
    principal: Principal = Depends(require_scope("email:send")),
):
    from .replies import owned_reply, source_context

    with request.app.state.sessions() as session:
        reply, send, preview = owned_reply(session, reply_id, principal.id)
        return result(
            request,
            {
                **source_context(session, reply, send, preview),
                "mailbox_id": preview.mailbox_id,
                "kind": reply.kind,
                "thread_headers": (reply.diagnostics or {}).get("thread_headers"),
            },
        )


@router.get("/receipts")
def read_receipt_by_key(
    request: Request,
    idempotency_key: str = Query(min_length=1, max_length=200),
    principal: Principal = Depends(require_scope("email:send")),
):
    return result(
        request,
        SendStore(request.app.state.sessions).get_receipt_by_key(
            idempotency_key, principal.id
        ),
    )


class SendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_id: str = Field(min_length=1, max_length=36)
    confirm: Literal[True]


@router.post("/previews", status_code=201)
def create_preview(
    request: Request,
    body: PreviewRequest,
    principal: Principal = Depends(require_scope("email:send")),
):
    return preview_result(
        request,
        SendStore(request.app.state.sessions).preview(
            principal.id,
            body.model_dump(),
            request.app.state.settings,
            registry=request.app.state.mailboxes.current(),
        ),
    )


@router.get("/previews/{preview_id}")
def read_preview(
    request: Request,
    preview_id: str,
    principal: Principal = Depends(require_scope("email:send")),
):
    return preview_result(
        request,
        SendStore(request.app.state.sessions).get_preview(
            preview_id,
            principal.id,
            request.app.state.settings,
            registry=request.app.state.mailboxes.current(),
        ),
    )


@router.post("/sends")
def create_send(
    request: Request,
    body: SendRequest,
    idempotency_key: str = Header(min_length=1, max_length=200),
    principal: Principal = Depends(require_scope("email:send")),
):
    from .smtp import deliver

    transport = getattr(request.app.state, "smtp_transport", None) or deliver

    def tracked(config, message, send_id):
        ledger = Ledger(request.app.state.sessions)
        key = "smtp:" + send_id
        ledger.start(key, principal.id, request.state.run_id, "smtp", "send")
        try:
            outcome = transport(config, message, send_id)
        except Exception:
            ledger.finish(key, "unknown")
            raise
        ledger.finish(key, outcome["state"])
        return outcome

    return result(
        request,
        SendStore(request.app.state.sessions).send(
            principal.id,
            body.preview_id,
            idempotency_key,
            request.app.state.settings,
            tracked,
            registry=request.app.state.mailboxes,
        ),
    )


@router.get("/sends/{send_id}")
def read_send(
    request: Request,
    send_id: str,
    principal: Principal = Depends(require_scope("email:send")),
):
    return result(
        request,
        SendStore(request.app.state.sessions).get_receipt(send_id, principal.id),
    )


class EnrichRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=4096)
    name: str | None = Field(default=None, max_length=300)
    platform: str | None = Field(default=None, max_length=40)
    evidence: list[ContactEvidence] | None = Field(default=None, max_length=10)

    @field_validator("evidence")
    @classmethod
    def validate_evidence_size(cls, value):
        if value is not None and sum(len(item.text) for item in value) > 32000:
            raise ValueError("Evidence text exceeds 32000 characters.")
        return value

    @field_validator("url")
    @classmethod
    def validate_url(cls, value):
        return public_url(value)


def result(request, data):
    return {"data": data, "meta": {"request_id": request.state.request_id}}


@router.get("/templates")
def templates(request: Request, principal: Principal = Depends(authenticate)):
    return result(request, list_templates())


@router.get("/templates/{template_id}")
def template(
    request: Request,
    template_id: str,
    version: str | None = Query(default=None, max_length=40),
    principal: Principal = Depends(authenticate),
):
    return result(request, get_template(template_id, version))


@router.post("/enrich", status_code=202)
def enrich(
    request: Request,
    body: EnrichRequest,
    idempotency_key: str = Header(min_length=1, max_length=200),
    principal: Principal = Depends(require_scope("email:enrich")),
):
    store = JobStore(request.app.state.sessions)
    payload = body.model_dump()
    if payload["evidence"] is None:
        del payload["evidence"]
    return result(
        request,
        store.create(principal.id, idempotency_key, payload, request.state.run_id),
    )


@router.get("/jobs/{job_id}")
def job(
    request: Request,
    job_id: str,
    principal: Principal = Depends(require_scope("email:enrich")),
):
    store = JobStore(request.app.state.sessions)
    return result(request, store.load(job_id, principal.id))


@router.post("/jobs/{job_id}/retry", status_code=202)
def retry(
    request: Request,
    job_id: str,
    principal: Principal = Depends(require_scope("email:enrich")),
):
    store = JobStore(request.app.state.sessions)
    return result(request, store.retry(job_id, principal.id))


@router.get("/delivery-policy")
def delivery_policy(
    request: Request,
    recipient: str | None = Query(default=None, max_length=254),
    principal: Principal = Depends(require_scope("email:send")),
):
    from . import policy
    from ..errors import ApiError

    if recipient:
        try:
            recipient = email_address(recipient)
        except ValueError:
            raise ApiError(
                422, "recipient_invalid", "Use one plain email address."
            ) from None
    with request.app.state.sessions() as session:
        return result(request, policy.snapshot(session, recipient))


@router.get("/unsubscribe/{token}")
def unsubscribe_page(token: str):
    from fastapi.responses import HTMLResponse

    # Deliberately identical for valid, revoked, unknown and already-used tokens.
    return HTMLResponse(
        '<!doctype html><html lang="en"><meta name="referrer" content="no-referrer"><title>Unsubscribe</title><h1>Unsubscribe from future outreach</h1><form method="post"><button name="confirm" value="unsubscribe">Confirm unsubscribe</button></form></html>',
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'; form-action 'self'; frame-ancestors 'none'",
        },
    )


@router.post("/unsubscribe/{token}")
async def unsubscribe_post(token: str, request: Request):
    import re
    from hashlib import sha256
    from fastapi.responses import HTMLResponse, Response
    from urllib.parse import parse_qs
    from . import policy

    # Stream with a strict bound even when Content-Length is absent or false.
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 1024:
            return Response(status_code=413)
    try:
        content_type = request.headers.get(
            "content-type", "application/x-www-form-urlencoded"
        )
        if len(content_type) > 256 or any(c in content_type for c in "\r\n"):
            return Response(status_code=400)
        if content_type.split(";", 1)[0].strip().lower() == "multipart/form-data":
            from email.parser import BytesParser
            from email.policy import default

            form = BytesParser(policy=default).parsebytes(
                b"Content-Type: "
                + content_type.encode("ascii")
                + b"\r\n\r\n"
                + bytes(body)
            )
            parts = list(form.iter_parts())
            if form.defects or len(parts) != 1:
                return Response(status_code=400)
            part = parts[0]
            if (
                part.is_multipart()
                or part.defects
                or part.get_content_disposition() != "form-data"
                or part.get_filename()
            ):
                return Response(status_code=400)
            name = part.get_param("name", header="content-disposition")
            value = (part.get_payload(decode=True) or b"").decode("ascii")
            fields = {name: [value]}
        else:
            fields = parse_qs(
                body.decode("ascii"), max_num_fields=4, strict_parsing=True
            )
    except (ValueError, UnicodeError):
        return Response(status_code=400)
    if fields not in (
        {"List-Unsubscribe": ["One-Click"]},
        {"confirm": ["unsubscribe"]},
    ):
        return Response(status_code=400)
    if re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        from starlette.concurrency import run_in_threadpool

        def apply_unsubscribe():
            with request.app.state.sessions() as session:
                # Tokens are immutable. Unknown tokens never contend on the global
                # send mutex; verified requests serialize only the suppression write.
                row = session.get(
                    policy.UnsubscribeToken, sha256(token.encode()).hexdigest()
                )
                if row:
                    policy.suppress(session, row.recipient, "unsubscribe")
                    session.commit()

        await run_in_threadpool(apply_unsubscribe)
    return HTMLResponse(
        '<!doctype html><html lang="en"><title>Unsubscribe</title><p>Your request has been processed. Future outreach will be stopped for valid links. Mail already in transit cannot be recalled.</p></html>',
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


# Mailbox mutations require a separate scope; email:read never permits writes.
from . import mail_management


class MailOperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mailbox_id: str = Field(min_length=1, max_length=40)
    action: Literal["create", "rename", "delete", "move"]
    folder: str = Field(min_length=1, max_length=512)
    target: str | None = Field(default=None, min_length=1, max_length=512)
    message_ids: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def valid_operation(self):
        if bool(self.target) != (self.action in {"rename", "move"}):
            raise ValueError("Only rename/move require target.")
        if bool(self.message_ids) != (self.action == "move") or any(
            not 1 <= len(i) <= 80 for i in self.message_ids
        ):
            raise ValueError(
                "Move requires 1–100 listed message IDs; other actions accept none."
            )
        return self


@router.get("/folders")
def folders_list(
    request: Request,
    mailbox_id: str = Query(min_length=1, max_length=40),
    principal: Principal = Depends(require_scope("email:read")),
):
    config = request.app.state.mailboxes.current().settings_for(mailbox_id)
    return result(request, mail_management.folder_list(config))


@router.get("/folder-messages")
def folder_messages(
    request: Request,
    mailbox_id: str = Query(min_length=1, max_length=40),
    folder: str = Query(min_length=1, max_length=512),
    limit: int = Query(default=20, ge=1, le=50),
    cursor: str | None = Query(default=None, max_length=80),
    message_id: str | None = Query(default=None, max_length=80),
    principal: Principal = Depends(require_scope("email:read")),
):
    from .folders import read_folder

    config = request.app.state.mailboxes.current().settings_for(mailbox_id)
    return result(
        request,
        read_folder(
            config,
            mailbox_id,
            "folder",
            folder_name=mail_management.wire(folder),
            limit=limit,
            cursor=cursor,
            message_id=message_id,
        ),
    )


@router.post("/folder-operations")
def folder_preview(
    body: MailOperationRequest,
    request: Request,
    principal: Principal = Depends(require_scope("email:manage")),
):
    config = request.app.state.mailboxes.current().settings_for(body.mailbox_id)
    return result(
        request,
        mail_management.prepare(
            request.app.state.sessions, principal.id, config, body.model_dump()
        ),
    )


@router.get("/folder-operations/{operation_id}")
def folder_receipt(
    operation_id: str,
    request: Request,
    principal: Principal = Depends(require_scope("email:manage")),
):
    return result(
        request,
        mail_management.receipt(request.app.state.sessions, principal.id, operation_id),
    )


class ConfirmFolderOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm: Literal[True]


@router.post("/folder-operations/{operation_id}/execute")
def folder_execute(
    operation_id: str,
    body: ConfirmFolderOperation,
    request: Request,
    principal: Principal = Depends(require_scope("email:manage")),
):
    existing = mail_management.receipt(
        request.app.state.sessions, principal.id, operation_id
    )
    config = request.app.state.mailboxes.current().settings_for(
        existing["preview"]["mailbox_id"]
    )
    return result(
        request,
        mail_management.execute(
            request.app.state.sessions, principal.id, operation_id, config
        ),
    )
