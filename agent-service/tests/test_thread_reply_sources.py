from email.message import EmailMessage
import pytest
from fmg_agent.auth import issue_token
from fmg_agent.email.folders import _identity
from test_inbox_read import mailbox_api


def raw_mail(outgoing=False, **headers):
    m = EmailMessage()
    m["From"] = "liminal@example.com" if outgoing else "Alice <alice@example.net>"
    m["To"] = "alice@example.net" if outgoing else "liminal@example.com"
    m["Subject"] = "Demo"
    m["Message-ID"] = "<parent@example.net>"
    m["References"] = "<root@example.net>"
    m.set_content("Source body")
    for k, v in headers.items():
        if k in m:
            del m[k]
        m[k] = v
    return m.as_bytes()


def prepare(env, selector, *, reader=True, **payload):
    client, _, _, fake = env
    client.app.state.settings.email_unsubscribe_base_url = "https://example.com"
    with client.app.state.sessions() as s:
        tok = issue_token(
            s,
            label="both",
            scopes=["email:send", "email:read"] if reader else ["email:send"],
        )
    return client.post(
        "/v1/email/reply-previews",
        json={
            "mailbox_id": "liminal",
            "text": "Approved response",
            "text_confirmed": True,
            **selector,
            **payload,
        },
        headers={"Authorization": "Bearer " + tok.token},
    )


def ref(kind="INBOX", mailbox="liminal"):
    return (
        _identity(mailbox, kind, f"imap.example.com:993:{mailbox}@example.com")
        + ":7:41"
    )


@pytest.mark.parametrize(
    "field,folder,outgoing", [("inbox_id", "INBOX", False), ("sent_id", "Sent", True)]
)
def test_folder_reply(mailbox_api, field, folder, outgoing):
    fake = mailbox_api[3]
    fake.messages = {41: raw_mail(outgoing, **{"Reply-To": "manager@example.net"})}
    r = prepare(mailbox_api, {field: ref(folder)})
    assert r.status_code == 201, r.text
    m = r.json()["data"]["message"]
    assert m["to"] == "alice@example.net"
    assert m["in_reply_to"] == "<parent@example.net>"
    assert m["references"] == ["<root@example.net>", "<parent@example.net>"]
    assert m["reply_context"]["source_kind"] == ("sent" if outgoing else "inbox")
    assert m["reply_context"]["original_body"].strip() == "Source body"
    assert all(c[0] in {"login", "select", "FETCH", "logout"} for c in fake.calls)


def test_scope_and_multiple_sources(mailbox_api):
    assert prepare(mailbox_api, {"inbox_id": ref()}, reader=False).status_code == 403
    assert (
        prepare(mailbox_api, {"inbox_id": ref(), "sent_id": ref("Sent")}).status_code
        == 422
    )
    assert mailbox_api[3].calls == []


@pytest.mark.parametrize(
    "headers",
    [
        {"From": "a@example.net, b@example.net"},
        {"Auto-Submitted": "auto-replied"},
        {"Content-Type": "multipart/report; report-type=delivery-status"},
        {"Message-ID": "invalid"},
    ],
)
def test_unsafe_incoming(mailbox_api, headers):
    mailbox_api[3].messages = {41: raw_mail(**headers)}
    assert prepare(mailbox_api, {"inbox_id": ref()}).status_code == 409


def test_sent_multiple_and_reply_to(mailbox_api):
    fake = mailbox_api[3]
    fake.messages = {41: raw_mail(True, To="a@example.net, b@example.net")}
    assert prepare(mailbox_api, {"sent_id": ref("Sent")}).status_code == 409
    fake.messages = {41: raw_mail(True)}
    assert (
        prepare(
            mailbox_api, {"sent_id": ref("Sent")}, recipient_mode="reply_to"
        ).status_code
        == 422
    )


def test_wrong_mailbox_and_reply_to(mailbox_api):
    fake = mailbox_api[3]
    fake.messages = {41: raw_mail(**{"Reply-To": "manager@example.net"})}
    assert prepare(mailbox_api, {"inbox_id": ref(mailbox="second")}).status_code == 422
    assert (
        prepare(mailbox_api, {"inbox_id": ref()}, recipient_mode="reply_to").json()[
            "data"
        ]["message"]["to"]
        == "manager@example.net"
    )


def test_exact_lookup(mailbox_api):
    fake = mailbox_api[3]
    fake.messages = {41: raw_mail()}
    fake.list = lambda: (
        "OK",
        [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren) "/" "Archive"'],
    )
    select = fake.select

    def sel(folder, readonly=False):
        fake.folder = folder
        return select(folder, readonly)

    fake.select = sel
    uid = fake.uid

    def command(verb, *args):
        if verb == "SEARCH":
            fake.calls.append(("SEARCH", *args))
            return "OK", [b"41" if fake.folder == '"Archive"' else b""]
        return uid(verb, *args)

    fake.uid = command
    r = prepare(mailbox_api, {"message_id": "<parent@example.net>"})
    assert r.status_code == 201, r.text
    assert r.json()["data"]["message"]["reply_context"]["source_folder"] == "Archive"
    fake.messages = {41: raw_mail(**{"Message-ID": "<other@example.net>"})}
    assert (
        prepare(mailbox_api, {"message_id": "<parent@example.net>"}).status_code == 404
    )
    assert (
        prepare(mailbox_api, {"message_id": "<bad\r\n@example.net>"}).status_code == 422
    )


@pytest.mark.parametrize(
    "tail",
    [
        b"X-Pad: " + b"x" * 140000 + b"\r\nAuto-Submitted: auto-replied\r\n",
        b"Cc:\r\nCc: hidden@example.net\r\n",
        b"Bcc:\r\nBcc: hidden@example.net\r\n",
        b"Auto-Submitted: no\r\nAuto-Submitted: auto-replied\r\n",
        b"Precedence: normal\r\nPrecedence: bulk\r\n",
    ],
    ids=[
        "oversize-header",
        "duplicate-cc",
        "duplicate-bcc",
        "duplicate-auto",
        "duplicate-precedence",
    ],
)
def test_incomplete_or_duplicate_headers_rejected(mailbox_api, tail):
    mailbox_api[3].messages = {
        41: b"From: liminal@example.com\r\nTo: alice@example.net\r\nMessage-ID: <x@example.net>\r\nSubject: Hi\r\n"
        + tail
        + b"\r\nBody"
    }
    assert prepare(mailbox_api, {"sent_id": ref("Sent")}).status_code == 409


def test_duplicate_rfc_id_is_not_chosen(mailbox_api):
    fake = mailbox_api[3]
    fake.messages = {41: raw_mail()}
    fake.list = lambda: ("OK", [b'(\\HasNoChildren) "/" "INBOX"'])
    uid = fake.uid
    fake.uid = lambda verb, *args: (
        ("OK", [b"41"]) if verb == "SEARCH" else uid(verb, *args)
    )
    r = prepare(mailbox_api, {"message_id": "<parent@example.net>"})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "thread_message_ambiguous"


def test_reply_to_own_mailbox_rejected(mailbox_api):
    mailbox_api[3].messages = {41: raw_mail(**{"Reply-To": "liminal@example.com"})}
    assert (
        prepare(mailbox_api, {"inbox_id": ref()}, recipient_mode="reply_to").status_code
        == 409
    )


from test_email_sending import sending, headers, send
from test_inbox import sent_task
from test_email_replies import incoming
from fmg_agent.db import AccessToken
from fmg_agent.email.folders import _records


def mock_mail(monkeypatch, raw):
    record = _records(
        [(f"1 (UID 41 RFC822.SIZE {len(raw)}".encode(), raw)],
        "test:7",
        "inbox",
        full=True,
    )[0]
    monkeypatch.setattr(
        "fmg_agent.email.thread_sources.read_folder",
        lambda *a, **k: {"folder": "INBOX", "message": record},
    )


def grant_read(app, token):
    with app.state.sessions() as s:
        s.get(AccessToken, token.id).scopes = ["email:read", "email:send"]
        s.commit()


def test_mailbox_reply_history_format_and_idempotency(sending, monkeypatch):
    app, client, owner, other, _ = sending
    task = sent_task(sending)
    rid, parent, _ = incoming(app)
    grant_read(app, owner)
    grant_read(app, other)
    m = EmailMessage()
    m["From"] = "alice@example.com"
    m["To"] = "publisher@example.com"
    m["Subject"] = "Actual source"
    m["Message-ID"] = "<creator-reply@example.com>"
    m["In-Reply-To"] = parent
    m.set_content("<p>Actual HTML source</p>", subtype="html")
    mock_mail(monkeypatch, m.as_bytes())
    payload = {
        "inbox_id": "test:7:41",
        "mailbox_id": "ontologyplay",
        "text": "Approved",
        "text_confirmed": True,
    }
    response = client.post(
        "/v1/email/reply-previews", headers=headers(owner), json=payload
    )
    assert response.status_code == 201, response.text
    draft = response.json()["data"]
    context = draft["message"]["reply_context"]
    assert context["original_body"].strip() == "<p>Actual HTML source</p>"
    assert context["original_body_format"] == "html"
    assert context["original_subject"] == "Actual source"
    assert context["reply_id"] == rid and context["task_id"] == task["id"]
    foreign = client.post(
        "/v1/email/reply-previews", headers=headers(other), json=payload
    ).json()["data"]["message"]["reply_context"]
    assert foreign["reply_id"] is None and foreign["task_id"] is None
    calls = []
    app.state.smtp_transport = lambda *a: calls.append(a) or {
        "state": "sent",
        "code": None,
    }
    first = send(client, owner, draft["id"], key="thread-new").json()["data"]
    assert first["state"] == "sent"
    assert (
        send(client, owner, draft["id"], key="thread-new").json()["data"]["id"]
        == first["id"]
    )
    assert len(calls) == 1
    assert send(client, owner, draft["id"], key="thread-other").status_code == 409


def test_references_used_when_immediate_parent_external(sending, monkeypatch):
    app, client, owner, _, _ = sending
    task = sent_task(sending)
    _, parent, _ = incoming(app)
    grant_read(app, owner)
    m = EmailMessage()
    m["From"] = "alice@example.com"
    m["To"] = "publisher@example.com"
    m["Subject"] = "follow-up"
    m["Message-ID"] = "<untracked@example.net>"
    m["In-Reply-To"] = "<external-parent@example.net>"
    m["References"] = parent
    m.set_content("Body")
    mock_mail(monkeypatch, m.as_bytes())
    r = client.post(
        "/v1/email/reply-previews",
        headers=headers(owner),
        json={
            "inbox_id": "test:7:41",
            "mailbox_id": "ontologyplay",
            "text": "Approved",
            "text_confirmed": True,
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["data"]["message"]["reply_context"]["task_id"] == task["id"]


def test_incomplete_candidate_cannot_establish_uniqueness(mailbox_api):
    fake = mailbox_api[3]
    fake.messages = {
        41: raw_mail(),
        40: b"From: alice@example.net\r\nX-Pad: "
        + b"x" * 140000
        + b"\r\nMessage-ID: <parent@example.net>\r\n\r\nBody",
    }
    fake.list = lambda: ("OK", [b'(\\HasNoChildren) "/" "INBOX"'])
    sel = fake.select

    def select(folder, readonly=False):
        fake.folder = folder
        return sel(folder, readonly)

    fake.select = select
    uid = fake.uid
    fake.uid = lambda verb, *args: (
        ("OK", [b"41 40" if fake.folder == '"INBOX"' else b""])
        if verb == "SEARCH"
        else uid(verb, *args)
    )
    r = prepare(mailbox_api, {"message_id": "<parent@example.net>"})
    assert r.status_code == 409, r.text
    assert r.json()["error"]["code"] == "thread_lookup_incomplete"


def test_direct_folder_reply(mailbox_api):
    from fmg_agent.email.mail_management import wire

    fake = mailbox_api[3]
    fake.messages = {41: raw_mail()}
    name = "INBOX/未回复"
    selector = {"folder": name, "folder_id": ref(wire(name))}
    assert prepare(mailbox_api, selector, reader=False).status_code == 403
    for invalid in ({"folder": name}, {"folder_id": ref()}, dict(selector, inbox_id=ref())):
        assert prepare(mailbox_api, invalid).status_code == 422
    assert not fake.calls
    r = prepare(mailbox_api, selector)
    assert r.status_code == 201, r.text
    m = r.json()["data"]["message"]
    assert m["reply_context"]["source_folder"] == name
    assert m["in_reply_to"] == "<parent@example.net>"
    assert m["references"] == ["<root@example.net>", "<parent@example.net>"]
    assert ("select", f'"{wire(name)}"', True) in fake.calls
    assert all(c[0] in {"login", "select", "FETCH", "logout"} for c in fake.calls)
    assert prepare(mailbox_api, dict(selector, folder_id=ref())).status_code >= 400
