"""Global delivery reservations, durable protections and frozen unsubscribe consent."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from hashlib import sha256
from html import escape
import re
import secrets
from urllib.parse import urlsplit

from sqlalchemy import DateTime, Integer, String, select, update, func
from sqlalchemy.orm import Mapped, mapped_column
from ..db import Base
from ..errors import ApiError

LIMIT = 500
BEIJING = ZoneInfo("Asia/Shanghai")


class DeliveryMutex(Base):
    __tablename__ = "email_delivery_mutex"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)


class DailyUsage(Base):
    __tablename__ = "email_daily_usage"
    date: Mapped[str] = mapped_column(String(10), primary_key=True)
    used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class Suppression(Base):
    __tablename__ = "email_suppressions"
    recipient: Mapped[str] = mapped_column(String(254), primary_key=True)
    reason: Mapped[str] = mapped_column(String(60), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class ProviderHold(Base):
    __tablename__ = "email_provider_holds"
    provider: Mapped[str] = mapped_column(String(254), primary_key=True)
    reason: Mapped[str] = mapped_column(String(60), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class UnsubscribeToken(Base):
    __tablename__ = "email_unsubscribe_tokens"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    recipient: Mapped[str] = mapped_column(String(254), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


def now():
    return datetime.now(timezone.utc)


def locked(session):
    """Always acquire BEFORE sender locks. INSERT serializes SQLite as well."""
    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    session.execute(insert(DeliveryMutex).values(id=1).on_conflict_do_nothing())
    return session.scalar(
        select(DeliveryMutex).where(DeliveryMutex.id == 1).with_for_update()
    )


def provider_for(recipient):
    domain = recipient.rsplit("@", 1)[-1].casefold()
    return "gmail" if domain in {"gmail.com", "googlemail.com"} else "domain:" + domain


def suppress(session, recipient, reason, at=None):
    locked(session)
    recipient = recipient.casefold()
    row = session.get(Suppression, recipient)
    if row is None:
        session.add(
            Suppression(recipient=recipient, reason=reason, created_at=at or now())
        )
    elif reason == "unsubscribe":
        row.reason = reason
    # Queued retries are terminally cancelled; in-flight sends cannot be recalled.
    from .models import EmailBounceRetry, EmailPreview

    session.execute(
        update(EmailBounceRetry)
        .where(
            EmailBounceRetry.state == "queued",
            EmailBounceRetry.preview_id.in_(
                select(EmailPreview.id).where(
                    func.lower(EmailPreview.message["to"].as_string()) == recipient
                )
            ),
        )
        .values(state="cancelled", cancel_reason="email_recipient_suppressed")
    )


def hold_provider(session, recipient, reason="provider_reputation", at=None):
    locked(session)
    provider = provider_for(recipient)
    if session.get(ProviderHold, provider) is None:
        session.add(
            ProviderHold(provider=provider, reason=reason, created_at=at or now())
        )


def suppression(session, recipient):
    row = session.get(Suppression, recipient.casefold())
    return row.reason if row else None


def base_url(config):
    value = config.email_unsubscribe_base_url.rstrip("/")
    from .urls import public_url

    try:
        public_url(value)
    except ValueError:
        raise ApiError(
            503,
            "email_unsubscribe_unconfigured",
            "Configure a public HTTPS unsubscribe base URL before creating drafts.",
        ) from None
    parsed = urlsplit(value)
    if (
        len(value) > 512
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or any(c.isspace() for c in value)
    ):
        raise ApiError(
            503,
            "email_unsubscribe_unconfigured",
            "Configure a public HTTPS unsubscribe base URL before creating drafts.",
        )
    return value


def freeze(session, message, config):
    """Append only at draft creation, never mutate approved historical snapshots."""
    base = base_url(config)
    token = secrets.token_urlsafe(32)
    url = base + "/v1/email/unsubscribe/" + token
    session.add(
        UnsubscribeToken(
            digest=sha256(token.encode()).hexdigest(),
            recipient=message["to"].casefold(),
            created_at=now(),
        )
    )
    message = dict(message)
    footer = "\n\nUnsubscribe from future outreach: " + url
    message["text"] += footer
    html_footer = (
        '<p>Unsubscribe from future outreach: <a href="'
        + escape(url, quote=True)
        + '">Unsubscribe</a></p>'
    )
    body = (
        message.get("html")
        or "<pre>" + escape(message["text"][: -len(footer)]) + "</pre>"
    )
    # Place within the document, including templates with a closing body tag.
    if re.search(r"</body\s*>", body, re.I):
        body = re.sub(
            r"</body\s*>", lambda m: html_footer + m.group(), body, count=1, flags=re.I
        )
    else:
        body += html_footer
    message["html"] = body
    message["unsubscribe"] = {"version": 1, "url": url}
    return message


def require_frozen(session, message):
    data = message.get("unsubscribe") or {}
    url = data.get("url", "")
    token = url.rsplit("/", 1)[-1]
    row = (
        session.get(UnsubscribeToken, sha256(token.encode()).hexdigest())
        if re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
        else None
    )
    if (
        data.get("version") != 1
        or not url.startswith("https://")
        or not row
        or row.recipient != message["to"].casefold()
        or url not in message.get("text", "")
        or escape(url, quote=True) not in message.get("html", "")
    ):
        raise ApiError(
            409,
            "email_unsubscribe_reapproval_required",
            "Create and approve a fresh draft with its unsubscribe footer; this frozen draft cannot be sent.",
        )


def check(session, message):
    require_frozen(session, message)
    reason = suppression(session, message["to"])
    if reason:
        raise ApiError(
            409,
            "email_recipient_suppressed",
            "This recipient is globally suppressed; no send attempt was created.",
        )
    if session.get(ProviderHold, provider_for(message["to"])):
        raise ApiError(
            409,
            "email_provider_paused",
            "This recipient provider is on a durable hold pending administrator review; no send attempt was created.",
        )


def reserve(session, at=None):
    # Caller holds global delivery lock and commits atomically with EmailSend.
    at = at or now()
    date = at.astimezone(BEIJING).date()
    row = session.get(DailyUsage, date.isoformat())
    if row is None:
        row = DailyUsage(date=date.isoformat(), used=0)
        session.add(row)
    if row.used >= LIMIT:
        midnight = datetime.combine(
            date + timedelta(days=1), datetime.min.time(), tzinfo=BEIJING
        )
        raise ApiError(
            429,
            "email_daily_quota_exhausted",
            "The shared Beijing daily limit of 500 attempts is reached; this approved draft can wait until the next day. Sender and provider holds remain in force.",
            retryable=True,
            retry_after_seconds=max(1, int((midnight - at).total_seconds()) + 1),
        )
    row.used += 1


def snapshot(session, recipient=None, at=None):
    from .safety import SenderSafety

    at = at or now()
    date = at.astimezone(BEIJING).date().isoformat()
    row = session.get(DailyUsage, date)
    used = row.used if row else 0
    data = dict(
        date=date,
        timezone="Asia/Shanghai",
        limit=LIMIT,
        used=used,
        remaining=max(0, LIMIT - used),
        provider_mapping={
            "gmail": ["gmail.com", "googlemail.com"],
            "fallback": "domain:<lowercase recipient domain>; no MX inference",
        },
        sender_holds=[
            dict(sender=r.sender, reason=r.reason, paused_at=r.paused_at)
            for r in session.scalars(
                select(SenderSafety).where(SenderSafety.reason.is_not(None))
            )
        ],
        provider_holds=[
            dict(provider=r.provider, reason=r.reason, paused_at=r.created_at)
            for r in session.scalars(select(ProviderHold))
        ],
    )
    if recipient:
        reason = suppression(session, recipient)
        provider = provider_for(recipient)
        data["recipient"] = dict(
            address=recipient,
            suppressed=bool(reason),
            reason=reason,
            provider=provider,
            provider_held=session.get(ProviderHold, provider) is not None,
        )
    return data


def observe(session, message, diagnostic, at=None):
    """Only explicit evidence trips protections; delayed notices never resend."""
    at = at or now()
    diagnostic = diagnostic or {}
    evidence = diagnostic.get("diagnostic", "")
    if re.search(r"\b421[ -]+4\.7\.28\b|\b4\.7\.28\b", evidence):
        hold_provider(session, message["to"], at=at)
        # 4.7.28 is Gmail reputation evidence, including a Workspace domain.
        # Keep the explicit domain fallback protected and also protect known aliases.
        if provider_for(message["to"]) != "gmail":
            hold_provider(session, "provider@gmail.com", at=at)
    if diagnostic.get("action") == "failed" and (
        diagnostic.get("category") == "invalid_recipient"
        or diagnostic.get("status") in {"5.1.1", "5.1.3"}
    ):
        suppress(session, message["to"], "invalid_recipient", at)
