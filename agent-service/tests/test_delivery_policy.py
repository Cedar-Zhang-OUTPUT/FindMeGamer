"""Delivery guards are durable and enforced before the transport boundary."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest
from sqlalchemy import func, select

from test_email_sending import sending, headers, send
from test_email_templates import variables
from test_mailbox_delivery import setup_mailboxes


def draft(client, owner, mailbox="alpha", recipient="creator@example.com"):
    response = client.post(
        "/v1/email/previews",
        headers=headers(owner),
        json={
            "mailbox_id": mailbox,
            "template_id": "game-outreach",
            "template_version": "5",
            "variables": variables(),
            "to": recipient,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


def ready(sending):
    app, client, owner, _, _ = sending
    app.state.settings.email_unsubscribe_base_url = "https://mail.example.com"
    setup_mailboxes(app)
    return app, client, owner


def test_policy_requires_send_scope_and_exposes_shared_budget(sending):
    _, client, owner = ready(sending)
    read = sending[4]
    assert client.get("/v1/email/delivery-policy").status_code == 401
    assert (
        client.get("/v1/email/delivery-policy", headers=headers(read)).status_code
        == 403
    )
    result = client.get(
        "/v1/email/delivery-policy",
        headers=headers(owner),
        params={"recipient": "creator@gmail.com"},
    )
    assert result.status_code == 200
    data = result.json()["data"]
    assert (data["timezone"], data["limit"], data["used"], data["remaining"]) == (
        "Asia/Shanghai",
        500,
        0,
        500,
    )
    assert data["recipient"]["suppressed"] is False


def test_unsubscribe_get_is_safe_post_is_idempotent_and_global(sending):
    app, client, owner = ready(sending)
    first = draft(client, owner)
    other = draft(client, owner, "beta", "CREATOR@example.com")
    url = first["message"]["unsubscribe"]["url"]
    assert url.startswith("https://mail.example.com/")
    for _ in range(2):
        assert client.get(url).status_code == 200

    def snapshot():
        return client.get(
            "/v1/email/delivery-policy",
            headers=headers(owner),
            params={"recipient": "creator@example.com"},
        ).json()["data"]

    assert snapshot()["recipient"]["suppressed"] is False
    for _ in range(2):
        assert (
            client.post(
                url,
                content="List-Unsubscribe=One-Click",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ).status_code
            == 200
        )
    assert snapshot()["recipient"]["suppressed"] is True
    calls = []
    app.state.smtp_transport = lambda *args: calls.append(args) or {"state": "sent"}
    for i, frozen in enumerate((first, other)):
        response = send(client, owner, frozen["id"], key=str(i))
        assert response.status_code == 409
        assert response.json()["error"]["code"] == "email_recipient_suppressed"
    assert calls == []
    assert snapshot()["used"] == 0


def test_unsubscribe_token_tampering_does_not_suppress(sending):
    _, client, owner = ready(sending)
    frozen = draft(client, owner)
    url = frozen["message"]["unsubscribe"]["url"]
    response = client.post(url + "x", content="List-Unsubscribe=One-Click")
    assert response.status_code == 200  # Do not reveal token validity.
    result = client.get(
        "/v1/email/delivery-policy",
        headers=headers(owner),
        params={"recipient": "creator@example.com"},
    )
    assert result.json()["data"]["recipient"]["suppressed"] is False


def test_footer_headers_and_snapshot_remain_frozen(sending):
    from fmg_agent.email.mime import build_message

    app, client, owner = ready(sending)
    frozen = draft(client, owner)
    message = frozen["message"]
    url = message["unsubscribe"]["url"]
    assert url in message["text"] and url in message["html"]
    mime = build_message(message, "delivery-policy")
    assert mime["List-Unsubscribe"] == "<" + url + ">"
    assert mime["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert url in mime.get_body(preferencelist=("plain",)).get_content()
    assert url in mime.get_body(preferencelist=("html",)).get_content()
    app.state.settings.email_unsubscribe_base_url = "https://changed.example.com"
    setup_mailboxes(app)
    delivered = []
    app.state.smtp_transport = lambda cfg, msg, sid: delivered.append(msg) or {
        "state": "sent"
    }
    assert send(client, owner, frozen["id"]).status_code == 200
    assert delivered == [message]


def test_legacy_draft_fails_closed_without_consuming_quota(sending):
    from fmg_agent.email.models import EmailPreview

    app, client, owner = ready(sending)
    frozen = draft(client, owner)
    with app.state.sessions() as session:
        row = session.get(EmailPreview, frozen["id"])
        row.message = {
            key: value for key, value in row.message.items() if key != "unsubscribe"
        }
        session.commit()
    app.state.smtp_transport = lambda *args: pytest.fail(
        "legacy draft reached transport"
    )
    response = send(client, owner, frozen["id"])
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_unsubscribe_reapproval_required"
    assert (
        client.get("/v1/email/delivery-policy", headers=headers(owner)).json()["data"][
            "used"
        ]
        == 0
    )


def test_last_daily_slot_is_atomic_across_mailboxes(sending):
    from fmg_agent.email import policy
    from fmg_agent.email.models import EmailSend
    from fmg_agent.email.sending import SendStore
    from fmg_agent.errors import ApiError

    app, client, owner = ready(sending)
    drafts = [draft(client, owner, mailbox) for mailbox in ("alpha", "beta")]
    with app.state.sessions() as session:
        session.add(
            policy.DailyUsage(
                date=policy.now().astimezone(policy.BEIJING).date().isoformat(),
                used=499,
            )
        )
        session.commit()
    barrier = Barrier(2)
    calls = []

    def transport(config, message, sid):
        # Reservation must be committed and visible from another session before I/O.
        with app.state.sessions() as session:
            assert policy.snapshot(session)["used"] == 500
        calls.append(sid)
        return {"state": "unknown", "code": "smtp_confirmation_lost"}

    def attempt(index):
        barrier.wait(timeout=5)
        try:
            SendStore(app.state.sessions).send(
                owner.id,
                drafts[index]["id"],
                str(index),
                app.state.settings,
                transport,
                registry=app.state.mailboxes,
            )
            return "attempted"
        except ApiError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert sorted(results) == ["attempted", "email_daily_quota_exhausted"]
    assert len(calls) == 1
    with app.state.sessions() as session:
        assert policy.snapshot(session)["used"] == 500
        assert session.scalar(select(func.count()).select_from(EmailSend)) == 1


def test_beijing_midnight_resets_budget_but_not_holds(sending):
    from fmg_agent.email import policy

    app, _, _ = ready(sending)
    before = datetime(2026, 12, 2, 15, 59, 59, tzinfo=timezone.utc)
    after = datetime(2026, 12, 2, 16, 0, 0, tzinfo=timezone.utc)
    with app.state.sessions() as session:
        policy.locked(session)
        policy.reserve(session, before)
        policy.hold_provider(session, "a@gmail.com", at=before)
        policy.suppress(session, "a@gmail.com", "unsubscribe", before)
        session.commit()
    with app.state.sessions() as session:
        assert policy.snapshot(session, at=before)["date"] == "2026-12-02"
        assert policy.snapshot(session, at=before)["used"] == 1
        state = policy.snapshot(session, "a@gmail.com", after)
        assert (state["date"], state["used"]) == ("2026-12-03", 0)
        assert state["recipient"]["provider_held"] and state["recipient"]["suppressed"]


def test_reservation_rollback_restores_budget(sending):
    from fmg_agent.email import policy

    app, _, _ = ready(sending)
    with app.state.sessions() as session:
        policy.locked(session)
        policy.reserve(session)
        session.flush()
        session.rollback()
    with app.state.sessions() as session:
        assert policy.snapshot(session)["used"] == 0


def test_gmail_provider_hold_applies_across_mailboxes_and_alias_domain(sending):
    from fmg_agent.email import policy

    app, client, owner = ready(sending)
    blocked = draft(client, owner, "beta", "target@googlemail.com")
    allowed = draft(client, owner, "beta", "target@example.net")
    with app.state.sessions() as session:
        policy.observe(
            session,
            {"to": "a@gmail.com"},
            {
                "diagnostic": "421 4.7.28 Gmail has detected unusual rate of unsolicited mail"
            },
        )
        session.commit()
    calls = []
    app.state.smtp_transport = lambda cfg, msg, sid: calls.append(msg["to"]) or {
        "state": "sent"
    }
    response = send(client, owner, blocked["id"], key="gmail")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_provider_paused"
    assert send(client, owner, allowed["id"], key="other").status_code == 200
    assert calls == ["target@example.net"]


def test_authentication_failure_stops_later_same_sender_attempt(sending, monkeypatch):
    app, client, owner = ready(sending)
    first, second = draft(client, owner), draft(client, owner)
    calls = []
    import smtplib
    from fmg_agent.email.smtp import deliver

    class RejectedAuthentication:
        def __init__(self, *args, **kwargs):
            calls.append(args)

        def starttls(self, **kwargs):
            pass

        def login(self, *args):
            raise smtplib.SMTPAuthenticationError(
                535, b"5.7.3 Authentication unsuccessful"
            )

        def quit(self):
            pass

        def close(self):
            pass

        def send_message(self, *args, **kwargs):
            pytest.fail("535 authentication rejection must prevent DATA")

    monkeypatch.setattr(smtplib, "SMTP", RejectedAuthentication)
    monkeypatch.setattr(smtplib, "SMTP_SSL", RejectedAuthentication)
    app.state.smtp_transport = deliver
    response = send(client, owner, first["id"], key="bad-auth")
    assert response.status_code == 200 and response.json()["data"]["state"] == "failed"
    response = send(client, owner, second["id"], key="later")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_sender_paused"
    assert len(calls) == 1
    data = client.get("/v1/email/delivery-policy", headers=headers(owner)).json()[
        "data"
    ]
    assert data["used"] == 1
    assert any(hold["sender"] == "alpha@example.com" for hold in data["sender_holds"])


def test_unsubscribe_blocks_already_approved_outreach_before_transport(sending):
    from test_mailbox_outreach import payload
    from fmg_agent.outreach import process_recipient, pending

    app, client, owner = ready(sending)
    response = client.post(
        "/v1/outreach/tasks", headers=headers(owner), json=payload("alpha")
    )
    assert response.status_code == 201, response.text
    task = response.json()["data"]
    assert (
        client.post(
            "/v1/outreach/tasks/" + task["id"] + "/start",
            headers=headers(owner),
            json={"confirm": True, "revision": task["revision"]},
        ).status_code
        == 200
    )
    recipient = task["recipients"][0]
    assert (
        client.post(
            recipient["message"]["unsubscribe"]["url"],
            content="List-Unsubscribe=One-Click",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ).status_code
        == 200
    )
    assert recipient["id"] not in pending(app.state.sessions, mailbox_id="alpha")
    calls = []
    result = process_recipient(
        app.state.sessions,
        recipient["id"],
        app.state.settings,
        lambda *args: calls.append(args) or {"state": "sent"},
        registry=app.state.mailboxes,
        expected_mailbox_id="alpha",
    )
    assert result == {
        "code": "email_recipient_suppressed",
        "transport_attempted": False,
    }
    assert calls == []


def test_unsubscribe_cancels_queued_retry_and_preserves_snapshot(sending, monkeypatch):
    from test_bounce_safety import dsn
    from test_bounce_retry import advance, retry_row
    from fmg_agent.email.inbox import ingest
    from fmg_agent.email.retries import pending_retries, process_retry
    from fmg_agent.email.models import EmailPreview

    app, client, owner = ready(sending)
    frozen = draft(client, owner)
    app.state.smtp_transport = lambda *args: {"state": "sent"}
    sid = send(client, owner, frozen["id"]).json()["data"]["id"]
    ingest(
        app.state.sessions,
        "junk",
        "1",
        1,
        dsn(sid, "retry-suppression", "4.2.0", "450 4.2.0 temporarily unavailable"),
        mailbox_id="alpha",
    )
    row = retry_row(app, sid)
    assert row is not None
    with app.state.sessions() as session:
        assert session.get(EmailPreview, row.preview_id).message == frozen["message"]
    assert (
        client.post(
            frozen["message"]["unsubscribe"]["url"],
            content="List-Unsubscribe=One-Click",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        ).status_code
        == 200
    )
    advance(monkeypatch, row.due_at)
    assert sid not in pending_retries(app.state.sessions, mailbox_id="alpha")
    calls = []
    process_retry(
        app.state.sessions,
        sid,
        app.state.settings,
        lambda *args: calls.append(args) or {"state": "sent"},
        registry=app.state.mailboxes,
        expected_mailbox_id="alpha",
    )
    assert calls == []
    assert retry_row(app, sid).state == "cancelled"


@pytest.mark.parametrize("state,action", [("unknown", "failed"), ("sent", "delayed")])
def test_uncertain_or_delayed_mail_never_creates_auto_retry(sending, state, action):
    from test_bounce_safety import dsn
    from test_bounce_retry import retry_row
    from fmg_agent.email.inbox import ingest

    app, client, owner = ready(sending)
    frozen = draft(client, owner)
    app.state.smtp_transport = lambda *args: {"state": state}
    sid = send(client, owner, frozen["id"]).json()["data"]["id"]
    ingest(
        app.state.sessions,
        "junk",
        "1",
        1,
        dsn(sid, "uncertain", action=action),
        mailbox_id="alpha",
    )
    assert retry_row(app, sid) is None


def test_terminal_transient_retries_back_off_and_stop_after_three(sending, monkeypatch):
    from test_bounce_safety import dsn
    from test_bounce_retry import advance, retry_row
    from fmg_agent.email.inbox import ingest
    from fmg_agent.email.retries import process_retry
    from fmg_agent.email.models import EmailPreview, EmailBounceRetry

    app, client, owner = ready(sending)
    frozen = draft(client, owner)
    app.state.smtp_transport = lambda *args: {"state": "sent"}
    sid = send(client, owner, frozen["id"]).json()["data"]["id"]
    calls = []
    for index, delay in enumerate((900, 3600, 21600)):
        before = datetime.now(timezone.utc)
        ingest(
            app.state.sessions,
            "junk",
            "1",
            index + 1,
            dsn(
                sid,
                "transient-" + str(index),
                "4.2.0",
                "450 4.2.0 temporarily unavailable",
            ),
            mailbox_id="alpha",
        )
        after = datetime.now(timezone.utc)
        row = retry_row(app, sid)
        assert row is not None
        due = row.due_at.replace(tzinfo=timezone.utc)
        assert delay <= (due - before).total_seconds()
        assert (due - after).total_seconds() <= delay
        with app.state.sessions() as session:
            assert (
                session.get(EmailPreview, row.preview_id).message == frozen["message"]
            )
        advance(monkeypatch, due)
        process_retry(
            app.state.sessions,
            sid,
            app.state.settings,
            lambda cfg, message, rid: calls.append(rid) or {"state": "sent"},
            registry=app.state.mailboxes,
            expected_mailbox_id="alpha",
        )
        assert len(calls) == index + 1
        process_retry(
            app.state.sessions,
            sid,
            app.state.settings,
            lambda *args: pytest.fail("duplicate retry delivery"),
            registry=app.state.mailboxes,
            expected_mailbox_id="alpha",
        )
        sid = calls[-1]
    ingest(
        app.state.sessions,
        "junk",
        "1",
        4,
        dsn(sid, "cap", "4.2.0", "450 4.2.0 temporarily unavailable"),
        mailbox_id="alpha",
    )
    assert retry_row(app, sid) is None
    with app.state.sessions() as session:
        assert session.scalar(select(func.count()).select_from(EmailBounceRetry)) == 3
    data = client.get("/v1/email/delivery-policy", headers=headers(owner)).json()[
        "data"
    ]
    assert data["used"] == 4


@pytest.mark.parametrize("origin", ["", "http://mail.example.com"])
def test_draft_requires_public_https_unsubscribe_origin(sending, origin):
    app, client, owner = ready(sending)
    app.state.settings.email_unsubscribe_base_url = origin
    setup_mailboxes(app)
    response = client.post(
        "/v1/email/previews",
        headers=headers(owner),
        json={
            "mailbox_id": "alpha",
            "template_id": "game-outreach",
            "template_version": "5",
            "variables": variables(),
            "to": "creator@example.com",
        },
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "email_unsubscribe_unconfigured"


def test_confirmed_hard_bounce_suppresses_other_mailbox(sending):
    from test_bounce_safety import dsn
    from fmg_agent.email.inbox import ingest

    app, client, owner = ready(sending)
    original = draft(client, owner)
    future = draft(client, owner, "beta")
    app.state.smtp_transport = lambda *args: {"state": "sent"}
    sid = send(client, owner, original["id"]).json()["data"]["id"]
    ingest(
        app.state.sessions,
        "junk",
        "1",
        1,
        dsn(sid, "invalid", "5.1.1", "550 5.1.1 recipient does not exist"),
        mailbox_id="alpha",
    )
    app.state.smtp_transport = lambda *args: pytest.fail(
        "globally invalid recipient reached transport"
    )
    response = send(client, owner, future["id"], key="other-mailbox")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_recipient_suppressed"


def test_delayed_gmail_reputation_notice_holds_provider_without_retry(sending):
    from test_bounce_safety import dsn
    from test_bounce_retry import retry_row
    from fmg_agent.email.inbox import ingest

    app, client, owner = ready(sending)
    first = draft(client, owner, "alpha", "one@gmail.com")
    later = draft(client, owner, "beta", "two@googlemail.com")
    app.state.smtp_transport = lambda *args: {"state": "sent"}
    sid = send(client, owner, first["id"]).json()["data"]["id"]
    ingest(
        app.state.sessions,
        "junk",
        "1",
        1,
        dsn(
            sid,
            "gmail-delay",
            "4.7.28",
            "421 4.7.28 unusual rate of unsolicited mail",
            "delayed",
        ),
        mailbox_id="alpha",
    )
    assert retry_row(app, sid) is None
    app.state.smtp_transport = lambda *args: pytest.fail("Gmail hold bypassed")
    response = send(client, owner, later["id"], key="after-hold")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "email_provider_paused"


@pytest.mark.parametrize("recipient_evidence", ["matched", "missing", "different"])
def test_upgrade_preserves_history_and_backfills_beijing_budget_and_suppression(
    tmp_path,
    recipient_evidence,
):
    from sqlalchemy import MetaData, create_engine
    from test_migrations import migrate

    url = f"sqlite:///{tmp_path / 'delivery-upgrade.sqlite'}"
    result = migrate(url, revision="0013_mail_runtime")
    assert result.returncode == 0, result.stderr
    engine = create_engine(url)
    metadata = MetaData()
    metadata.reflect(engine)
    tables = metadata.tables
    before = datetime(2026, 12, 2, 15, 59, 59, tzinfo=timezone.utc)
    after = datetime(2026, 12, 2, 16, 0, 0, tzinfo=timezone.utc)
    with engine.begin() as connection:
        connection.execute(
            tables["access_tokens"].insert(),
            dict(
                id="owner",
                digest="0" * 64,
                label="existing",
                scopes=["email:send"],
                created_at=before,
            ),
        )
        for index, (state, when, diagnostic) in enumerate(
            (
                ("sent", before, None),
                ("unknown", after, None),
                ("failed", after, None),
                ("failed", after, {"transport_attempted": False}),
            )
        ):
            connection.execute(
                tables["email_previews"].insert(),
                dict(
                    id=f"p{index}",
                    token_id="owner",
                    template_id="game-outreach",
                    template_version="5",
                    message={
                        "from": "alpha@example.com",
                        "to": "INVALID@example.com",
                        "text": "legacy snapshot",
                    },
                    created_at=when,
                ),
            )
            connection.execute(
                tables["email_sends"].insert(),
                dict(
                    id=f"s{index}",
                    token_id="owner",
                    preview_id=f"p{index}",
                    idempotency_key=f"k{index}",
                    state=state,
                    diagnostics=diagnostic,
                    created_at=when,
                    updated_at=when,
                ),
            )
        connection.execute(
            tables["email_previews"].insert(),
            dict(
                id="retry-preview",
                token_id="owner",
                template_id="game-outreach",
                template_version="5",
                message={"text": "legacy retry"},
                created_at=before,
            ),
        )
        connection.execute(
            tables["email_bounce_retries"].insert(),
            dict(
                original_send_id="s0",
                preview_id="retry-preview",
                due_at=after,
                state="queued",
            ),
        )
        connection.execute(
            tables["email_replies"].insert(),
            dict(
                id="hard-bounce",
                send_id="s0",
                message_key="bounce",
                kind="bounce",
                sender="postmaster@example.com",
                subject="failure",
                body="",
                received_at=after.isoformat(),
                diagnostics={
                    "action": "failed",
                    "category": "invalid_recipient",
                    "status": "5.1.1",
                    **(
                        {
                            "recipient_verified": True,
                            "recipient": (
                                "invalid@example.com"
                                if recipient_evidence == "matched"
                                else "different@example.com"
                            ),
                        }
                        if recipient_evidence != "missing"
                        else {}
                    ),
                },
            ),
        )
        connection.execute(
            tables["email_sender_safety"].insert(),
            dict(
                sender="alpha@example.com",
                reason="outbound_spam_blocked",
                paused_at=before,
                retry_enabled_at=before,
            ),
        )
    for _ in range(2):
        result = migrate(url)
        assert result.returncode == 0, result.stderr
    metadata = MetaData()
    metadata.reflect(engine)
    tables = metadata.tables
    with engine.connect() as connection:
        usage = dict(
            connection.execute(
                select(
                    tables["email_daily_usage"].c.date,
                    tables["email_daily_usage"].c.used,
                )
            ).all()
        )
        assert usage == {"2026-12-02": 1, "2026-12-03": 2}
        suppressions = (
            connection.execute(select(tables["email_suppressions"])).mappings().all()
        )
        if recipient_evidence == "matched":
            assert [(row["recipient"], row["reason"]) for row in suppressions] == [
                ("invalid@example.com", "invalid_recipient")
            ]
        else:
            assert suppressions == []
        retry = (
            connection.execute(select(tables["email_bounce_retries"])).mappings().one()
        )
        assert (retry["state"], retry["cancel_reason"]) == (
            "cancelled",
            "delivery_policy_reapproval_required",
        )
        assert (
            connection.scalar(select(func.count()).select_from(tables["email_sends"]))
            == 4
        )
        assert (
            connection.scalar(
                select(tables["email_previews"].c.message).where(
                    tables["email_previews"].c.id == "p0"
                )
            )["text"]
            == "legacy snapshot"
        )
        assert (
            connection.scalar(select(tables["email_sender_safety"].c.reason))
            == "outbound_spam_blocked"
        )
    engine.dispose()


@pytest.mark.parametrize(
    "body",
    [
        "",
        "confirm=yes",
        "List-Unsubscribe=One-Click&confirm=unsubscribe",
        "List-Unsubscribe=One-Click&List-Unsubscribe=One-Click",
        "x" * 1025,
    ],
)
def test_unsubscribe_malformed_post_never_changes_suppression(sending, body):
    _, client, owner = ready(sending)
    frozen = draft(client, owner)
    response = client.post(frozen["message"]["unsubscribe"]["url"], content=body)
    assert response.status_code == (413 if len(body) > 1024 else 400)
    data = client.get(
        "/v1/email/delivery-policy",
        headers=headers(owner),
        params={"recipient": "creator@example.com"},
    ).json()["data"]
    assert data["recipient"]["suppressed"] is False


@pytest.mark.parametrize("path", ["custom_plain", "custom_markdown", "batch", "reply"])
def test_all_draft_paths_freeze_both_mime_footers(sending, path):
    from fmg_agent.email.mime import build_message

    app, client, owner = ready(sending)
    if path.startswith("custom_"):
        response = client.post(
            "/v1/email/previews",
            headers=headers(owner),
            json={
                "mailbox_id": "alpha",
                "to": "creator@example.com",
                "subject": "Demo",
                "text": "A short invitation",
                "body_format": "plain_text" if path == "custom_plain" else "markdown",
            },
        )
        assert response.status_code == 201, response.text
        message = response.json()["data"]["message"]
    elif path == "batch":
        from test_mailbox_outreach import payload

        response = client.post(
            "/v1/outreach/tasks", headers=headers(owner), json=payload("alpha")
        )
        assert response.status_code == 201, response.text
        from fmg_agent.outreach import OutreachRecipient
        from fmg_agent.email.models import EmailPreview

        recipient_id = response.json()["data"]["recipients"][0]["id"]
        with app.state.sessions() as session:
            recipient = session.get(OutreachRecipient, recipient_id)
            message = session.get(EmailPreview, recipient.preview_id).message
    else:
        from test_email_replies import incoming, draft as reply_draft

        original = draft(client, owner, recipient="alice@example.com")
        app.state.smtp_transport = lambda *args: {"state": "sent"}
        sid = send(client, owner, original["id"]).json()["data"]["id"]
        rid, _, _ = incoming(app, send_id=sid)
        response = reply_draft(client, owner, rid, mailbox_id="alpha")
        assert response.status_code == 201, response.text
        message = response.json()["data"]["message"]
    url = message["unsubscribe"]["url"]
    mime = build_message(message, "all-paths")
    assert mime["List-Unsubscribe"] == "<" + url + ">"
    assert mime["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert url in mime.get_body(preferencelist=("plain",)).get_content()
    assert url in mime.get_body(preferencelist=("html",)).get_content()
