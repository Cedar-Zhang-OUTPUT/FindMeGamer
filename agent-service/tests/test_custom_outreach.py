from copy import deepcopy
import pytest
from sqlalchemy import select, func
from test_email_sending import sending, headers
from fmg_agent.outreach import (
    OutreachTask,
    OutreachRecipient,
    pending,
    process_recipient,
)
from fmg_agent.email.models import EmailPreview


def payload():
    return {
        "name": "Custom batch",
        "mailbox_id": "ontologyplay",
        "custom_template": {
            "subject": "Hello ${creator_name}",
            "text": "Hi **${creator_name}**, ==demo ready==. Price: $$5.",
        },
        "body_format": "markdown",
        "recipients": [
            {
                "creator_id": name,
                "to": name + "@example.com",
                "variables": {"creator_name": name},
            }
            for name in ["alice", "bob"]
        ],
    }


def create(client, owner, body):
    return client.post(
        "/v1/outreach/tasks", headers=headers(owner, "custom-batch"), json=body
    )


def test_custom_batch_frozen_approved_and_delivered_once(sending):
    app, client, owner, other, _ = sending
    body = payload()
    response = create(client, owner, body)
    assert response.status_code == 201, response.text
    task = response.json()["data"]
    path = "/v1/outreach/tasks/" + task["id"]
    assert task["state"] == "awaiting_approval"
    assert pending(app.state.sessions, mailbox_id="ontologyplay") == []
    assert create(client, owner, body).json()["data"]["id"] == task["id"]
    changed = deepcopy(body)
    changed["custom_template"]["text"] += " Changed"
    assert create(client, owner, changed).status_code == 409
    assert (
        client.post(
            path + "/start",
            headers=headers(other),
            json={"confirm": True, "revision": task["revision"]},
        ).status_code
        == 404
    )
    assert (
        client.post(
            path + "/start",
            headers=headers(owner),
            json={"confirm": True, "revision": "wrong"},
        ).status_code
        == 409
    )
    with app.state.sessions() as session:
        frozen = [
            p.message
            for p in session.scalars(
                select(EmailPreview)
                .join(OutreachRecipient)
                .where(OutreachRecipient.task_id == task["id"])
            )
        ]
    assert {m["subject"] for m in frozen} == {"Hello alice", "Hello bob"}
    assert all("$5" in m["text"] and "<strong>" in m["html"] for m in frozen)
    started = client.post(
        path + "/start",
        headers=headers(owner),
        json={"confirm": True, "revision": task["revision"]},
    )
    assert started.status_code == 200, started.text
    delivered = []

    def transport(config, message, send_id):
        delivered.append(message)
        return {"state": "sent", "code": None}

    ids = pending(app.state.sessions, mailbox_id="ontologyplay")
    for rid in ids + ids:
        process_recipient(app.state.sessions, rid, app.state.settings, transport)
    assert len(delivered) == 2
    assert sorted(delivered, key=lambda m: m["to"]) == sorted(
        frozen, key=lambda m: m["to"]
    )


@pytest.mark.parametrize(
    "kind",
    [
        "missing",
        "extra",
        "mixed",
        "mailbox",
        "invalid_placeholder",
        "header",
        "expanded_header",
        "length",
        "duplicate",
        "late_invalid",
    ],
)
def test_invalid_custom_batch_is_atomic(sending, kind):
    app, client, owner, _, _ = sending
    body = payload()
    if kind == "missing":
        body["recipients"][1]["variables"] = {}
    if kind == "extra":
        body["recipients"][1]["variables"]["extra"] = "x"
    if kind == "mixed":
        body["template_id"] = "game-outreach"
        body["template_version"] = "5"
    if kind == "mailbox":
        body.pop("mailbox_id")
    if kind == "invalid_placeholder":
        body["custom_template"]["text"] = "Hi ${broken"
    if kind == "header":
        body["custom_template"]["subject"] = "Hi\r\nBcc: x@example.com"
    if kind == "expanded_header":
        body["recipients"][1]["variables"]["creator_name"] = "bob\x00hidden"
    if kind == "length":
        body["recipients"][1]["variables"]["creator_name"] = "a" * 1000
    if kind == "duplicate":
        body["recipients"][1]["to"] = body["recipients"][0]["to"].upper()
    if kind == "late_invalid":
        body["recipients"][1]["variables"]["creator_name"] = "bob\nBcc: x@example.com"
    response = create(client, owner, body)
    assert response.status_code == 422, response.text
    with app.state.sessions() as session:
        assert session.scalar(select(func.count()).select_from(OutreachTask)) == 0
        assert session.scalar(select(func.count()).select_from(EmailPreview)) == 0


def test_literal_custom_batch_and_pause_after_approval(sending):
    from fmg_agent.email import safety

    app, client, owner, _, _ = sending
    body = payload()
    body["custom_template"] = {
        "subject": "Demo access",
        "text": "Same body for everyone",
    }
    for entry in body["recipients"]:
        entry["variables"] = {}
    result = create(client, owner, body)
    assert result.status_code == 201, result.text
    task = result.json()["data"]
    path = "/v1/outreach/tasks/" + task["id"]
    assert (
        client.post(
            path + "/start",
            headers=headers(owner),
            json={"confirm": True, "revision": task["revision"]},
        ).status_code
        == 200
    )
    ids = pending(app.state.sessions, mailbox_id="ontologyplay")
    with app.state.sessions() as session:
        safety.trip(session, "publisher@example.com", "manual_hold")
        session.commit()

    def transport(*args):
        pytest.fail("Paused mailbox reached transport")

    for rid in ids:
        process_recipient(app.state.sessions, rid, app.state.settings, transport)
    from fmg_agent.email.models import EmailSend

    with app.state.sessions() as session:
        assert session.scalar(select(func.count()).select_from(EmailSend)) == 0


def test_registered_task_keeps_pre_custom_fingerprint(sending):
    from hashlib import sha256
    import json
    from test_mailbox_outreach import payload as old_payload

    app, client, owner, _, _ = sending
    body = old_payload()
    body["mailbox_id"] = "ontologyplay"
    result = create(client, owner, body)
    assert result.status_code == 201, result.text
    task_id = result.json()["data"]["id"]
    original_fingerprint = sha256(
        json.dumps(
            {
                **body,
                "display_name": app.state.mailboxes.select(
                    "ontologyplay", allow_legacy=False
                ).display_name,
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()
    with app.state.sessions() as session:
        assert session.get(OutreachTask, task_id).fingerprint == original_fingerprint
