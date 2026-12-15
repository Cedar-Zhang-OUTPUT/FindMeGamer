"""Verified mailbox sources for reply previews; never trust a supplied parent ID alone."""

from email.utils import getaddresses
from hashlib import sha256
from types import SimpleNamespace
import re

from sqlalchemy import select

from ..errors import ApiError
from .folders import read_folder
from .mail_management import wire
from .models import EmailSend, EmailPreview
from .inbox import EmailReply
from .threading import valid_message_id


def addresses(value):
    from .sending import email_address

    try:
        result = [email_address(a) for _, a in getaddresses([value])]
    except ValueError:
        result = []
    if not result:
        raise ApiError(
            409,
            "thread_address_ambiguous",
            "The original address header could not be verified.",
        )
    return list(dict.fromkeys(result))


def mailbox_source(sessions, token_id, payload, registry):
    profile = registry.select(payload["mailbox_id"], allow_legacy=False)
    config = registry.settings_for(profile.id)
    kind = "sent" if payload.get("sent_id") else "inbox"
    if payload.get("folder_id"):
        kind = "folder"
    data = read_folder(
        config,
        profile.id,
        kind,
        folder_name=wire(payload["folder"]) if kind == "folder" else None,
        message_id=payload.get("folder_id") or payload.get("sent_id") or payload.get("inbox_id"),
        rfc_message_id=payload.get("message_id"),
    )
    record = data["message"]
    headers = record["headers"]
    stored = record["thread_headers"]
    if (
        record["headers_truncated"]
        or record["address_headers_ambiguous"]
        or not valid_message_id(stored["message_id"])
    ):
        raise ApiError(
            409,
            "thread_headers_invalid",
            "Original headers are missing, ambiguous or truncated; no reply draft was created.",
        )
    if record["automatic"]:
        raise ApiError(
            409,
            "reply_not_human",
            "Automatic messages and delivery reports cannot be used for replies.",
        )
    senders = addresses(headers["From"])
    if len(senders) != 1:
        raise ApiError(
            409, "thread_address_ambiguous", "Original From must contain one address."
        )
    sender = senders[0]
    outgoing = sender.casefold() == profile.smtp_from.casefold()
    if payload.get("sent_id") and not outgoing:
        raise ApiError(
            409,
            "thread_sender_mismatch",
            "The selected Sent message was not sent by this mailbox.",
        )
    if outgoing:
        recipients = addresses(headers["To"])
        if len(recipients) != 1 or headers["Cc"].strip() or headers["Bcc"].strip():
            raise ApiError(
                409,
                "thread_recipient_ambiguous",
                "Sent follow-up requires one original To recipient and no Cc/Bcc; reply-all is not supported.",
            )
        recipient = recipients[0]
        if payload.get("recipient_mode", "sender") != "sender":
            raise ApiError(
                422,
                "thread_recipient_mode_invalid",
                "Sent follow-ups use the original To address, not the sender Reply-To.",
            )
    else:
        recipient = sender
    if recipient.casefold() == profile.smtp_from.casefold():
        raise ApiError(
            409, "thread_self_reply", "A reply to this mailbox itself is not supported."
        )
    context = {
        "reply_id": None,
        "source_send_id": None,
        "root_send_id": None,
        "task_id": None,
        "creator_id": None,
        "original_sender": sender,
        "original_subject": headers["Subject"],
        "original_body": record.get("text") or record.get("html") or "",
        "original_body_omitted": record.get("body_omitted", False),
        "original_body_format": (
            "plain_text" if record.get("text") is not None else "html"
        ),
        "received_at": None,
        "original_date": headers["Date"],
    }
    # Only associate database history owned by this token and mailbox. Mailbox-wide
    # permission does not grant access to another token's campaign metadata.
    with sessions() as s:
        source = s.execute(
            select(EmailReply, EmailSend, EmailPreview)
            .join(EmailSend, EmailSend.id == EmailReply.send_id)
            .join(EmailPreview, EmailPreview.id == EmailSend.preview_id)
            .where(
                EmailReply.message_key
                == sha256(stored["message_id"].encode()).hexdigest(),
                EmailSend.token_id == token_id,
                EmailPreview.token_id == token_id,
                EmailPreview.mailbox_id == profile.id,
            )
        ).first()
        from .replies import source_context

        if source and source[0].sender.casefold() == sender.casefold():
            if source[0].kind != "human":
                raise ApiError(
                    409,
                    "reply_not_human",
                    "Stored delivery reports cannot be answered.",
                )
            context.update(
                {
                    k: v
                    for k, v in source_context(s, *source).items()
                    if k
                    in {
                        "reply_id",
                        "source_send_id",
                        "root_send_id",
                        "task_id",
                        "creator_id",
                        "received_at",
                    }
                }
            )
        else:
            parents = (
                [stored["message_id"]]
                if outgoing
                else list(
                    dict.fromkeys(
                        (stored.get("in_reply_to") or [])[::-1]
                        + (stored.get("references") or [])[::-1]
                    )
                )
            )
            for parent in parents:
                match = re.fullmatch(r"<fmg-([0-9a-f-]{36})@([^<>]+)>", parent)
                if not match:
                    continue
                row = s.execute(
                    select(EmailSend, EmailPreview)
                    .join(EmailPreview, EmailPreview.id == EmailSend.preview_id)
                    .where(
                        EmailSend.id == match[1],
                        EmailSend.token_id == token_id,
                        EmailPreview.token_id == token_id,
                        EmailPreview.mailbox_id == profile.id,
                    )
                ).first()
                if (
                    row
                    and parent
                    == f'<fmg-{row[0].id}@{row[1].message["from"].split("@",1)[1]}>'
                ):
                    # A copied References value alone is not proof of contact identity.
                    if row[1].message["to"].casefold() != recipient.casefold():
                        continue
                    synthetic = SimpleNamespace(
                        id=None,
                        sender=sender,
                        subject=headers["Subject"],
                        body=context["original_body"],
                        received_at=None,
                    )
                    context.update(source_context(s, synthetic, *row))
                    break
    context.update(
        source_kind="sent" if outgoing else "inbox",
        source_folder=payload.get("folder") or data["folder"],
        source_mail_id=record["id"],
        source_selector=next(
            k for k in ("inbox_id", "sent_id", "message_id", "folder_id") if payload.get(k)
        ),
        original_to=headers["To"],
        original_cc=headers["Cc"],
        direction="outgoing" if outgoing else "incoming",
        original_body_omitted=record.get("body_omitted", False),
    )
    return profile, stored, context, sender, headers["Subject"], recipient, outgoing
