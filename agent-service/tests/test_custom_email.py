import pytest
from test_email_sending import sending, headers, send


def payload(**changes):
    return {
        "mailbox_id": "ontologyplay",
        "to": "creator@example.com",
        "subject": "Demo access",
        "text": "Hi **Creator**, ==your key==",
        "body_format": "markdown",
        **changes,
    }


def test_custom_preview_send_is_frozen_and_idempotent(sending):
    app, client, owner, other, _ = sending
    response = client.post("/v1/email/previews", headers=headers(owner), json=payload())
    assert response.status_code == 201, response.text
    preview = response.json()["data"]
    assert preview["send_ready"] is True
    message = preview["message"]
    assert message["to"] == "creator@example.com"
    assert message["subject"] == "Demo access"
    assert "<strong>Creator</strong>" in message["html"]
    assert "reply_context" not in message
    delivered = []

    def transport(config, frozen, send_id):
        delivered.append(frozen)
        return {"state": "sent", "code": None}

    app.state.smtp_transport = transport
    assert send(client, other, preview["id"]).status_code == 404
    assert send(client, owner, preview["id"], confirm=False).status_code == 422
    first = send(client, owner, preview["id"])
    assert first.status_code == 200, first.text
    assert (
        send(client, owner, preview["id"]).json()["data"]["id"]
        == first.json()["data"]["id"]
    )
    assert delivered == [message]


@pytest.mark.parametrize(
    "changes",
    [
        {"mailbox_id": None},
        {"subject": "x\r\nBcc: victim@example.com"},
        {"subject": "   "},
        {"text": "   "},
        {"variables": {"name": "X"}},
        {"template_version": "1"},
        {"template_id": "game-outreach", "template_version": "5"},
        {"to": "a@example.com,b@example.com"},
    ],
)
def test_invalid_custom_mail_rejected(sending, changes):
    _, client, owner, _, _ = sending
    assert (
        client.post(
            "/v1/email/previews", headers=headers(owner), json=payload(**changes)
        ).status_code
        == 422
    )


def test_custom_mail_honors_mailbox_hold(sending):
    from fmg_agent.email import safety

    app, client, owner, _, _ = sending
    result = client.post("/v1/email/previews", headers=headers(owner), json=payload())
    preview_id = result.json()["data"]["id"]
    with app.state.sessions() as session:
        safety.trip(session, "publisher@example.com", "manual_hold")
        session.commit()

    def transport(*args):
        pytest.fail("Paused custom mail reached transport")

    app.state.smtp_transport = transport
    assert (
        client.get("/v1/email/previews/" + preview_id, headers=headers(owner)).json()[
            "data"
        ]["send_ready"]
        is False
    )
    response = send(client, owner, preview_id)
    assert response.status_code >= 400
    assert "email_sender_paused" in response.text


def test_custom_inline_image(sending):
    from base64 import b64decode
    from fmg_agent.email.mime import build_message

    app, client, owner, _, _ = sending
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="

    def preview(**changes):
        return client.post(
            "/v1/email/previews",
            headers=headers(owner),
            json=payload(text="**Before** [[image:demo]] After", **changes),
        )

    assert preview().status_code == 422
    assert preview(inline_images={"demo": "bad"}).status_code == 422
    result = preview(inline_images={"demo": png})
    assert result.status_code == 201, result.text
    data = result.json()["data"]
    assert png not in result.text
    assert "<strong>Before</strong> <img" in data["message"]["html"]

    def transport(config, frozen, send_id):
        mail = build_message(frozen, send_id)
        image = next(p for p in mail.walk() if p.get_content_type() == "image/png")
        assert image.get_payload(decode=True) == b64decode(png)
        assert image.get_content_disposition() == "inline"
        assert (
            "cid:" + image["Content-ID"][1:-1] in mail.get_body(("html",)).get_content()
        )
        assert "[Image: demo]" in mail.get_body(("plain",)).get_content()
        return {"state": "sent", "code": None}

    app.state.smtp_transport = transport
    assert send(client, owner, data["id"]).json()["data"]["state"] == "sent"


def test_inline_reply_keeps_thread(sending):
    from test_email_replies import incoming, sent_task, draft
    from fmg_agent.email.mime import build_message

    app, client, owner, _, _ = sending
    sent_task(sending)
    rid, _, _ = incoming(app)
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    response = draft(
        client, owner, rid, text="Hi [[image:logo]]", inline_images={"logo": png}
    )
    assert response.status_code == 201 and png not in response.text

    def transport(config, frozen, sid):
        mail = build_message(frozen, sid)
        assert mail["In-Reply-To"] == "<creator-reply@example.com>"
        assert "cid:logo." in mail.get_body(("html",)).get_content()
        return {"state": "sent", "code": None}

    app.state.smtp_transport = transport
    assert (
        send(client, owner, response.json()["data"]["id"], key="reply-image").json()[
            "data"
        ]["state"]
        == "sent"
    )
