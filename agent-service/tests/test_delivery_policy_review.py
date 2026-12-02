"""Regression coverage for the final mail-policy review findings."""

import asyncio
import smtplib
from threading import Event, Timer, get_ident

import httpx
import pytest

from test_email_sending import sending, send, headers
from test_delivery_policy import ready, draft
from test_bounce_safety import dsn


def test_microsoft_disabled_smtp_auth_pauses_at_sendstore_boundary(
    sending, monkeypatch
):
    from fmg_agent.email.smtp import deliver
    from fmg_agent.mailboxes import MailboxRegistry

    app, client, owner = ready(sending)
    profiles = app.state.mailboxes.profiles()
    profiles[0].smtp_auth = "microsoft_oauth"
    profiles[0].smtp_username = profiles[0].smtp_from
    profiles[0].microsoft_client_id = "00000000-0000-0000-0000-000000000001"
    app.state.mailboxes = MailboxRegistry(app.state.settings, profiles, legacy=False)
    monkeypatch.setattr("fmg_agent.email.microsoft.ready", lambda *a, **kw: True)
    monkeypatch.setattr("fmg_agent.email.microsoft.read_store", lambda *a, **kw: {})
    monkeypatch.setattr("fmg_agent.email.smtp.access_token", lambda *a: "offline-token")
    calls = []

    class Connection:
        def __init__(self, *a, **kw):
            calls.append(1)

        def ehlo(self):
            return 250, b"ok"

        def auth(self, *a):
            raise smtplib.SMTPAuthenticationError(
                535, b"5.7.139 SmtpClientAuthentication is disabled for the Tenant"
            )

        def send_message(self, *a, **kw):
            pytest.fail("AUTH rejection reached DATA")

        def quit(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(smtplib, "SMTP_SSL", Connection)
    first, later = draft(client, owner), draft(client, owner)
    app.state.smtp_transport = deliver
    receipt = send(client, owner, first["id"]).json()["data"]
    assert receipt["code"] == "smtp_mailbox_auth_disabled"
    assert receipt["diagnostics"]["smtp_status"] == 535
    assert (
        send(client, owner, later["id"], key="after-auth").json()["error"]["code"]
        == "email_sender_paused"
    )
    assert calls == [1]
    assert (
        client.get("/v1/email/delivery-policy", headers=headers(owner)).json()["data"][
            "used"
        ]
        == 1
    )


@pytest.mark.parametrize(
    "status,diagnostic",
    [
        ("5.1.1", "550 5.1.1 mailbox nonexistent"),
        ("4.2.0", "450 4.2.0 temporary destination failure"),
        ("4.7.28", "421 4.7.28 Gmail unusual unsolicited mail rate"),
        ("5.7.520", "550 5.7.520 content identified as spam"),
    ],
)
@pytest.mark.parametrize("evidence", ["different", "missing", "forwarded", "duplicate"])
def test_unmatched_dsn_cannot_suppress_retry_or_hold(
    sending, status, diagnostic, evidence
):
    from fmg_agent.email.inbox import ingest, EmailReply
    from fmg_agent.email.policy import snapshot
    from fmg_agent.email.models import EmailBounceRetry
    from sqlalchemy import select

    app, client, owner = ready(sending)
    frozen = draft(client, owner)
    app.state.smtp_transport = lambda *a: {"state": "sent"}
    sid = send(client, owner, frozen["id"]).json()["data"]["id"]
    raw = dsn(
        sid,
        "wrong-recipient",
        status,
        diagnostic,
        recipient=(
            "other@example.com"
            if evidence in {"different", "forwarded"}
            else "creator@example.com"
        ),
    )
    if evidence == "missing":
        raw = raw.replace(b"Final-Recipient: rfc822; creator@example.com\r\n", b"")
    elif evidence == "forwarded":
        raw = raw.replace(
            b"Final-Recipient:",
            b"Original-Recipient: rfc822; creator@example.com\r\nFinal-Recipient:",
        )
    elif evidence == "duplicate":
        raw = raw.replace(
            b"Final-Recipient:",
            b"Final-Recipient: rfc822; creator@example.com\r\nFinal-Recipient:",
        )
    assert (
        ingest(app.state.sessions, "junk", "1", 1, raw, mailbox_id="alpha")
        == "automatic"
    )
    with app.state.sessions() as session:
        state = snapshot(session, "creator@example.com")
        assert not state["recipient"]["suppressed"]
        assert state["sender_holds"] == state["provider_holds"] == []
        assert session.get(EmailBounceRetry, sid) is None
        assert (
            session.scalar(select(EmailReply)).diagnostics["recipient_verified"]
            is False
        )


def test_matching_second_dsn_block_is_used_instead_of_first(sending):
    from fmg_agent.email.inbox import ingest
    from fmg_agent.email.models import EmailBounceRetry
    from fmg_agent.email.policy import snapshot

    app, client, owner = ready(sending)
    frozen = draft(client, owner)
    app.state.smtp_transport = lambda *a: {"state": "sent"}
    sid = send(client, owner, frozen["id"]).json()["data"]["id"]
    raw = dsn(sid, "multirecipient", "4.2.0", "450 4.2.0 temporary failure")
    raw = raw.replace(
        b"Final-Recipient:",
        b"Final-Recipient: rfc822; other@example.com\r\nAction: failed\r\nStatus: 5.1.1\r\nDiagnostic-Code: smtp;550 5.1.1 nonexistent\r\n\r\nFinal-Recipient:",
        1,
    )
    assert (
        ingest(app.state.sessions, "junk", "1", 1, raw, mailbox_id="alpha") == "bounce"
    )
    with app.state.sessions() as session:
        assert session.get(EmailBounceRetry, sid) is not None
        assert not snapshot(session, "creator@example.com")["recipient"]["suppressed"]


@pytest.mark.parametrize(
    "text",
    [
        b"550 5.7.1 Distribution list restricted to approved senders",
        b"550 5.7.1 <spam@example.org>: posting restricted to members",
        b"450 4.7.1 Message requires authentication for this recipient",
    ],
)
def test_destination_policy_rejection_does_not_pause_sender(sending, text):
    from fmg_agent.email.smtp import rejection
    from fmg_agent.email.models import EmailBounceRetry

    app, client, owner = ready(sending)
    first, later = draft(client, owner), draft(
        client, owner, recipient="other@example.net"
    )
    app.state.smtp_transport = lambda *a: {
        "state": "failed",
        "code": "smtp_request_rejected",
        "diagnostics": rejection(int(text[:3]), text),
    }
    sid = send(client, owner, first["id"]).json()["data"]["id"]
    with app.state.sessions() as session:
        assert session.get(EmailBounceRetry, sid) is None
    app.state.smtp_transport = lambda *a: {"state": "sent"}
    assert (
        send(client, owner, later["id"], key="unrelated").json()["data"]["state"]
        == "sent"
    )


def test_public_unsubscribe_db_runs_off_event_loop_and_unknown_token_never_locks(
    sending, monkeypatch
):
    from fmg_agent.email import policy

    app, client, owner = ready(sending)
    frozen = draft(client, owner)
    entered, release = Event(), Event()
    original = policy.suppress
    thread_ids = []

    def slow_suppress(*args):
        thread_ids.append(get_ident())
        entered.set()
        assert release.wait(3)
        return original(*args)

    monkeypatch.setattr(policy, "suppress", slow_suppress)

    async def exercise():
        loop_thread = get_ident()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://mail.example.com"
        ) as async_client:
            timer = Timer(2, release.set)
            timer.start()
            try:
                post = asyncio.create_task(
                    async_client.post(
                        frozen["message"]["unsubscribe"]["url"],
                        content="List-Unsubscribe=One-Click",
                    )
                )
                assert await asyncio.to_thread(entered.wait, 1)
                response = await async_client.get("/v1/email/unsubscribe/unknown")
                assert response.status_code == 200
                assert (
                    not release.is_set()
                ), "A slow DB write blocked the API event loop"
                assert thread_ids == [thread_ids[0]] and thread_ids[0] != loop_thread
                release.set()
                assert (await post).status_code == 200
            finally:
                release.set()
                timer.cancel()

    asyncio.run(exercise())
    monkeypatch.setattr(
        policy, "locked", lambda *a: pytest.fail("Unknown token acquired delivery lock")
    )
    assert (
        client.post(
            "/v1/email/unsubscribe/" + "a" * 43, content="List-Unsubscribe=One-Click"
        ).status_code
        == 200
    )


@pytest.mark.parametrize(
    "text",
    [
        b"550 5.7.1 Message blocked as spam",
        b"550 5.7.520 Message blocked because it contains content identified as spam",
        b"550 5.7.1 Message rejected due to spam",
        b"550 5.7.1 Message flagged as spam",
        b"550 5.0.0 Sender listed on Spamhaus",
    ],
)
def test_explicit_smtp_reputation_evidence_still_pauses_sender(sending, text):
    from fmg_agent.email.smtp import rejection

    app, client, owner = ready(sending)
    first, later = draft(client, owner), draft(
        client, owner, recipient="other@example.net"
    )
    app.state.smtp_transport = lambda *a: {
        "state": "failed",
        "code": "smtp_request_rejected",
        "diagnostics": rejection(550, text),
    }
    assert send(client, owner, first["id"]).json()["data"]["state"] == "failed"
    assert (
        send(client, owner, later["id"], key="held").json()["error"]["code"]
        == "email_sender_paused"
    )
