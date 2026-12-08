import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from fmg_agent.db import Base
from fmg_agent.email import mail_management as mm
from fmg_agent.email.folders import _identity
from fmg_agent.email.routes import MailOperationRequest
from fmg_agent.errors import ApiError
from test_sent_read import config


class IMAP:
    capabilities = (b"IMAP4REV1", b"MOVE", b"UNSELECT")

    def __init__(self):
        self.folders = {
            "INBOX": {},
            "Sent": {},
            "Source": {4: 100, 7: 200},
            "Target": {},
        }
        self.selected = "Source"
        self.calls = []
        self.validity = 7
        self.disconnect = False

    def login(self, *a):
        pass

    def logout(self):
        pass

    def list(self):
        return "OK", [
            f'(\\Sent) "/" "{n}"'.encode() if n == "Sent" else f'() "/" "{n}"'.encode()
            for n in self.folders
        ]

    def select(self, name, readonly=False):
        self.selected = name.strip('"')
        return ("OK", [b"0"]) if self.selected in self.folders else ("NO", [])

    def response(self, key):
        return key, [str(self.validity).encode()]

    def status(self, name, what):
        return "OK", [
            f'"{name}" (MESSAGES {len(self.folders[name.strip(chr(34))])} UIDNEXT 8 UIDVALIDITY {self.validity})'.encode()
        ]

    def unselect(self):
        return "OK", []

    def uid(self, verb, seq, *args):
        ids = [int(u) for u in seq.split(",")]
        if verb == "FETCH":
            return "OK", [
                f"1 (UID {u} RFC822.SIZE {self.folders[self.selected][u]})".encode()
                for u in ids
                if u in self.folders[self.selected]
            ]
        assert verb == "MOVE"
        self.calls.append(("MOVE", seq))
        for u in ids:
            self.folders[args[0].strip('"')][u] = self.folders[self.selected].pop(u)
        if self.disconnect:
            raise OSError("secret server failure")
        return "OK", [b"moved"]

    def create(self, name):
        self.calls.append(("CREATE", name))
        self.folders[name.strip('"')] = {}
        return "OK", []

    def rename(self, name, target):
        self.calls.append(("RENAME", name))
        self.folders[target.strip('"')] = self.folders.pop(name.strip('"'))
        return "OK", []

    def delete(self, name):
        self.calls.append(("DELETE", name))
        del self.folders[name.strip('"')]
        return "OK", []


@pytest.fixture
def setup(tmp_path):
    engine = create_engine("sqlite:///" + str(tmp_path / "test.sqlite"))
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False), IMAP()


def body(action="move", **kw):
    c = config()
    identity = _identity(
        "liminal", "Source", f"{c.imap_host}:{c.imap_port}:{c.imap_username}"
    )
    return MailOperationRequest(
        mailbox_id="liminal",
        action=action,
        folder="Source",
        target="Target" if action in {"move", "rename"} else None,
        message_ids=[f"{identity}:7:4", f"{identity}:7:7"] if action == "move" else [],
        **kw,
    ).model_dump()


def preview(setup, b):
    s, c = setup
    return mm.prepare(s, "owner", config(), b, lambda *a, **k: c)["operation_id"]


def test_move_once_and_receipt(setup):
    s, c = setup
    op = preview(setup, body())
    assert not c.calls
    result = mm.execute(s, "owner", op, config(), lambda *a, **k: c)
    assert (
        result["state"] == "completed"
        and result["outcome"]["requested_message_count"] == 2
    )
    assert not c.folders["Source"] and len(c.folders["Target"]) == 2
    assert (
        mm.execute(s, "owner", op, config(), lambda *a, **k: c)["state"] == "completed"
    )
    assert len(c.calls) == 1


def test_disconnect_after_move_is_unknown_never_replayed(setup):
    s, c = setup
    op = preview(setup, body())
    c.disconnect = True
    result = mm.execute(s, "owner", op, config(), lambda *a, **k: c)
    assert result["state"] == "unknown" and "secret" not in str(result)
    mm.execute(s, "owner", op, config(), lambda *a, **k: c)
    assert len(c.calls) == 1


def test_message_removed_after_preview_fails_without_move(setup):
    s, c = setup
    op = preview(setup, body())
    c.folders["Source"].pop(4)
    assert mm.execute(s, "owner", op, config(), lambda *a, **k: c)["state"] == "failed"
    assert not c.calls


def test_stale_uidvalidity_rejected(setup):
    s, c = setup
    op = preview(setup, body())
    c.validity = 8
    assert mm.execute(s, "owner", op, config(), lambda *a, **k: c)["state"] == "failed"
    assert not c.calls


def test_ownership_and_expiration(setup):
    s, c = setup
    op = preview(setup, body())
    with pytest.raises(ApiError):
        mm.execute(s, "other", op, config(), lambda *a, **k: c)
    with s() as db:
        rec = db.get(mm.MailOperation, op)
        rec.plan = {**rec.plan, "created": 0}
        db.commit()
    with pytest.raises(ApiError):
        mm.execute(s, "owner", op, config(), lambda *a, **k: c)
    assert not c.calls


@pytest.mark.parametrize("folder", ["INBOX", "Sent", "Source"])
def test_delete_protected_or_nonempty_rejected(setup, folder):
    with pytest.raises(ApiError):
        preview(setup, {**body("delete"), "folder": folder})
    assert not setup[1].calls


def test_delete_new_arrival_after_preview_rejected(setup):
    s, c = setup
    op = preview(setup, {**body("delete"), "folder": "Target"})
    c.folders["Target"][9] = 200
    assert mm.execute(s, "owner", op, config(), lambda *a, **k: c)["state"] == "failed"
    assert not c.calls


@pytest.mark.parametrize("action", ["create", "rename", "delete"])
def test_folder_management(setup, action):
    s, c = setup
    b = body(action)
    b["folder"] = "New" if action == "create" else "Target"
    if action == "rename":
        b["target"] = "Renamed"
    op = preview(setup, b)
    assert (
        mm.execute(s, "owner", op, config(), lambda *a, **k: c)["state"] == "completed"
    )


def test_children_and_no_native_move_rejected(setup):
    s, c = setup
    c.folders["Target/child"] = {}
    with pytest.raises(ApiError):
        preview(setup, {**body("delete"), "folder": "Target"})
    c.capabilities = ()
    with pytest.raises(ApiError):
        preview(setup, body())
    assert not c.calls


def test_folder_encoding_and_controls():
    for name in ["INBOX/主动建联/已验证", "A&B", 'A "quoted"']:
        assert mm.display(mm.wire(name)) == name
    for name in ["", "bad\r\nDELETE INBOX", "bad\x00"]:
        with pytest.raises(ApiError):
            mm.wire(name)


def test_bounds_and_wrong_folder_id(setup):
    with pytest.raises(ValueError):
        MailOperationRequest(**{**body(), "message_ids": ["x"] * 101})
    b = body()
    b["folder"] = "Target"
    with pytest.raises(ApiError):
        preview(setup, b)
    b = body()
    b["message_ids"] *= 2
    with pytest.raises(ApiError):
        preview(setup, b)


def test_concurrent_execute_claims_once(setup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    s, c = setup
    op = preview(setup, body())
    entered = Event()
    release = Event()

    def connect(*a, **k):
        entered.set()
        assert release.wait(5)
        return c

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(mm.execute, s, "owner", op, config(), connect)
        assert entered.wait(5)
        second = mm.execute(s, "owner", op, config(), lambda *a, **k: c)
        assert second["state"] == "executing"
        release.set()
        assert first.result()["state"] == "completed"
    assert len(c.calls) == 1


def test_arbitrary_folder_read_uses_readonly_peek():
    from test_sent_read import FakeIMAP, message
    from fmg_agent.email.folders import read_folder

    fake = FakeIMAP({41: message()})
    page = read_folder(
        config(),
        "liminal",
        "folder",
        folder_name=mm.wire("INBOX/已验证"),
        connect=lambda *a, **k: fake,
    )
    msg = read_folder(
        config(),
        "liminal",
        "folder",
        folder_name=mm.wire("INBOX/已验证"),
        message_id=page["messages"][0]["id"],
        connect=lambda *a, **k: fake,
    )
    assert msg["message"]["text"].strip() == "plain body"
    assert all(call[2] for call in fake.calls if call[0] == "select")


def test_api_management_requires_separate_scope(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from fmg_agent.app import create_app
    from fmg_agent.auth import issue_token
    from fmg_agent.config import Settings
    from fmg_agent.mailboxes import MailboxRegistry, MailboxProfile

    app = create_app(Settings(database_url=f"sqlite:///{tmp_path}/api.sqlite"))
    Base.metadata.create_all(app.state.engine)
    app.state.mailboxes = MailboxRegistry(
        app.state.settings,
        [
            MailboxProfile(
                id="liminal",
                smtp_from="sender@example.com",
                imap_host="imap.example.com",
            ),
            MailboxProfile(
                id="second",
                smtp_from="other@example.com",
                imap_host="other.example.com",
            ),
        ],
        legacy=False,
    )
    calls = []
    monkeypatch.setattr(
        mm,
        "prepare",
        lambda sessions, owner, settings, body: calls.append(settings.imap_host)
        or {"state": "preview"},
    )
    with app.state.sessions() as s:
        reader = issue_token(s, label="read", scopes=["email:read"])
        manager = issue_token(s, label="manage", scopes=["email:manage"])
    with TestClient(app) as c:
        path = "/v1/email/folder-operations"
        assert c.post(path, json=body()).status_code == 401
        assert (
            c.post(
                path, json=body(), headers={"Authorization": "Bearer " + reader.token}
            ).status_code
            == 403
        )
        headers = {"Authorization": "Bearer " + manager.token}
        assert c.post(path, json=body(), headers=headers).status_code == 200
        assert (
            c.post(
                path, json={**body(), "mailbox_id": "second"}, headers=headers
            ).status_code
            == 200
        )
        assert calls == ["imap.example.com", "other.example.com"]
        assert (
            c.post(
                path, json={**body(), "mailbox_id": "missing"}, headers=headers
            ).status_code
            == 404
        )
        assert (
            c.post(
                "/v1/email/folder-operations/id/execute",
                json={"confirm": False},
                headers=headers,
            ).status_code
            == 422
        )
        assert (
            c.post(
                path, json={**body(), "message_ids": ["a"] * 101}, headers=headers
            ).status_code
            == 422
        )


@pytest.mark.parametrize(
    "revision,accepted",
    [
        ("0014_delivery_policy", True),
        ("0015_mail_operations", True),
        ("0013_mail_runtime", False),
        ("future_unknown", False),
    ],
)
def test_readiness_additive_migration_compatibility(monkeypatch, revision, accepted):
    from unittest.mock import MagicMock
    from fmg_agent.mail_runtime import check_readiness
    from fmg_agent.email import identity

    session = MagicMock()
    session.scalar.return_value = revision
    session.get.return_value = object()
    sessions = MagicMock()
    sessions.return_value.__enter__.return_value = session
    monkeypatch.setattr(identity, "register_identities", lambda *a: None)
    monkeypatch.setattr(
        identity, "backfill_mailboxes", lambda *a: {"previews": 0, "tasks": 0}
    )
    registry = object()
    if accepted:
        assert check_readiness(config(), sessions, registry=registry) is registry
    else:
        with pytest.raises(RuntimeError):
            check_readiness(config(), sessions, registry=registry)
