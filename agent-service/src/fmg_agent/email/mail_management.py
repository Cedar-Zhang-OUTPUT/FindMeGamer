"""Explicit, bounded IMAP management. No SMTP; uncertain writes never replay."""

import base64
import imaplib
import re
import ssl
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import JSON, String, update
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from ..errors import ApiError
from .folders import _READ_SLOTS, _identity, _decode, _number
from .sent_copy import _quote


class MailOperation(Base):
    __tablename__ = "mail_operations"
    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid4())
    )
    owner: Mapped[str] = mapped_column(String(36), index=True)
    state: Mapped[str] = mapped_column(String(20), default="preview")
    plan: Mapped[dict] = mapped_column(JSON)
    outcome: Mapped[dict | None] = mapped_column(JSON)


def error(code, status=409):
    return ApiError(
        status,
        "mail_" + code,
        "Mailbox operation stopped: " + code + ". No email was sent.",
    )


def wire(name):
    if (
        not isinstance(name, str)
        or not name
        or len(name) > 512
        or any(ord(c) < 32 or ord(c) == 127 for c in name)
    ):
        raise error("folder_invalid", 422)

    def encode(match):
        return (
            "&"
            + base64.b64encode(match[0].encode("utf-16be"))
            .decode()
            .rstrip("=")
            .replace("/", ",")
            + "-"
        )

    return re.sub(r"[^\x20-\x7e]+", encode, name.replace("&", "&-"))


def display(name):
    def decode(match):
        s = match[1]
        return (
            "&"
            if not s
            else base64.b64decode(
                s.replace(",", "/") + "=" * ((-len(s)) % 4), validate=True
            ).decode("utf-16be")
        )

    return re.sub(r"&([^-]*)-", decode, name)


def account(config, mailbox):
    return _identity(
        mailbox,
        "",
        f"{config.imap_host.lower()}:{config.imap_port}:{config.imap_username.casefold()}",
    )


@contextmanager
def connection(config, connect=None):
    if (
        not config.imap_host
        or config.imap_auth != "password"
        or not config.imap_password.get_secret_value()
        or config.imap_username.casefold() != config.smtp_from.casefold()
    ):
        raise error("not_configured", 503)
    if not _READ_SLOTS.acquire(blocking=False):
        raise error("busy", 503)
    client = None
    try:
        client = (connect or imaplib.IMAP4_SSL)(
            config.imap_host,
            config.imap_port,
            ssl_context=ssl.create_default_context(),
            timeout=10,
        )
        client.login(config.imap_username, config.imap_password.get_secret_value())
        yield client
    finally:
        if client:
            try:
                client.logout()
            except Exception:
                pass
        _READ_SLOTS.release()


def catalog(client):
    status, rows = client.list()
    if status != "OK" or len(rows or []) > 200:
        raise error("folder_list_incomplete")
    result = []
    for row in rows or []:
        if not isinstance(row, bytes):
            raise error("folder_list_incomplete")
        m = re.fullmatch(rb'\(([^)]*)\)\s+("(?:[^"\\]|\\.)*"|NIL)\s+(.*)', row)
        if not m:
            raise error("folder_list_incomplete")
        name = m[3].decode("ascii")
        if name.startswith('"') and name.endswith('"'):
            name = re.sub(r"\\(.)", r"\1", name[1:-1])
        delimiter = None if m[2] == b"NIL" else m[2].decode()[1:-1]
        result.append(
            {
                "name": display(name),
                "wire": name,
                "delimiter": delimiter,
                "flags": m[1].decode().split(),
            }
        )
    return result


def folder_list(config, connect=None):
    try:
        with connection(config, connect) as c:
            return {
                "folders": [
                    {k: v for k, v in f.items() if k != "wire"} for f in catalog(c)
                ]
            }
    except ApiError:
        raise
    except Exception:
        raise error("read_failed", 502) from None


def snapshot(c, config, mailbox, folder, ids):
    if c.select(_quote(folder), readonly=True)[0] != "OK":
        raise error("folder_unavailable")
    validity = _number(c, "UIDVALIDITY", "folder")
    identity = _identity(
        mailbox,
        folder,
        f"{config.imap_host.lower()}:{config.imap_port}:{config.imap_username.casefold()}",
    )
    uids = sorted({_decode(i, identity, validity, "folder") for i in ids})
    if len(uids) != len(ids):
        raise error("duplicate_ids", 422)
    status, data = c.uid("FETCH", ",".join(map(str, uids)), "(UID RFC822.SIZE)")
    if status != "OK":
        raise error("read_failed", 502)
    found = {}
    for row in data or []:
        if isinstance(row, bytes):
            u = re.search(rb"\bUID (\d+)\b", row)
            s = re.search(rb"\bRFC822.SIZE (\d+)\b", row)
            if u and s:
                found[str(int(u[1]))] = int(s[1])
    if set(map(int, found)) != set(uids):
        raise error("messages_changed")
    return {"uidvalidity": validity, "sizes": found}


def inspect(c, config, mailbox, body):
    action = body["action"]
    source = wire(body["folder"])
    target = wire(body["target"]) if body.get("target") else None
    folders = catalog(c)
    names = {f["wire"]: f for f in folders}
    if action == "create":
        if source in names:
            raise error("folder_exists")
        return {}
    if source not in names:
        raise error("folder_not_found", 404)
    f = names[source]
    if any(v.lower() == "\\noselect" for v in f["flags"]):
        raise error("folder_not_selectable")
    if action in {"rename", "delete"}:
        protected = {
            config.imap_folder,
            config.imap_sent_folder,
            *config.imap_extra_folders,
            "INBOX",
        }
        special = {
            "\\inbox",
            "\\sent",
            "\\drafts",
            "\\trash",
            "\\junk",
            "\\archive",
            "\\all",
        }
        if source.casefold() in {
            p.casefold() for p in protected
        } or special.intersection(v.lower() for v in f["flags"]):
            raise error("protected_folder")
        if f["delimiter"] and any(n.startswith(source + f["delimiter"]) for n in names):
            raise error("folder_has_children")
    if action == "rename":
        if not target or target in names:
            raise error("target_invalid")
    if action == "move":
        if (
            not target
            or target == source
            or target not in names
            or any(v.lower() == "\\noselect" for v in names[target]["flags"])
        ):
            raise error("target_invalid")
        caps = {
            v.decode().upper() if isinstance(v, bytes) else v.upper()
            for v in c.capabilities
        }
        if "MOVE" not in caps:
            raise error("native_move_required")
        return snapshot(c, config, mailbox, source, body["message_ids"])
    if c.select(_quote(source), readonly=True)[0] != "OK":
        raise error("folder_unavailable")
    validity = _number(c, "UIDVALIDITY", "folder")
    # STATUS avoids unbounded SEARCH ALL and rejects deleting nonempty folders.
    status, data = c.status(_quote(source), "(MESSAGES UIDNEXT UIDVALIDITY)")
    if status != "OK" or not data or not isinstance(data[0], bytes):
        raise error("read_failed", 502)
    values = {
        k.decode(): int(v)
        for k, v in re.findall(rb"\b(MESSAGES|UIDNEXT|UIDVALIDITY) (\d+)", data[0])
    }
    if len(values) != 3 or values["UIDVALIDITY"] != validity:
        raise error("folder_changed")
    if action == "delete" and values["MESSAGES"] != 0:
        raise error("folder_not_empty")
    return values


def prepare(sessions, owner, config, body, connect=None):
    try:
        with connection(config, connect) as c:
            check = inspect(c, config, body["mailbox_id"], body)
    except ApiError:
        raise
    except Exception:
        raise error("read_failed", 502) from None
    plan = {
        **body,
        "account": account(config, body["mailbox_id"]),
        "checked": check,
        "created": datetime.now(timezone.utc).timestamp(),
    }
    with sessions() as s:
        op = MailOperation(owner=owner, plan=plan)
        s.add(op)
        s.commit()
        return {
            "operation_id": op.id,
            "state": op.state,
            "preview": body,
            "checked": check,
            "expires_in_seconds": 600,
        }


def receipt(sessions, owner, opid):
    with sessions() as s:
        op = s.get(MailOperation, opid)
        if not op or op.owner != owner:
            raise error("operation_not_found", 404)
        return {
            "operation_id": op.id,
            "state": op.state,
            "preview": {
                k: v
                for k, v in op.plan.items()
                if k not in {"account", "checked", "created"}
            },
            "outcome": op.outcome,
            "automatic_retry_allowed": False,
        }


def execute(sessions, owner, opid, config, connect=None):
    with sessions() as s:
        op = s.get(MailOperation, opid)
        if not op or op.owner != owner:
            raise error("operation_not_found", 404)
        if op.state != "preview":
            return receipt(sessions, owner, opid)
        plan = op.plan
        if account(config, plan["mailbox_id"]) != plan["account"]:
            raise error("account_changed")
        if datetime.now(timezone.utc).timestamp() - plan["created"] > 600:
            raise error("preview_expired")
        changed = s.execute(
            update(MailOperation)
            .where(MailOperation.id == opid, MailOperation.state == "preview")
            .values(state="executing")
        ).rowcount
        s.commit()
        if changed != 1:
            return receipt(sessions, owner, opid)
    attempted = False
    state = "failed"
    outcome = {"code": "precondition_failed"}
    try:
        with connection(config, connect) as c:
            check = inspect(c, config, plan["mailbox_id"], plan)
            if check != plan["checked"]:
                raise error("folder_changed")
            source = _quote(wire(plan["folder"]))
            target = _quote(wire(plan["target"])) if plan.get("target") else None
            if plan["action"] == "move":
                if c.select(source, readonly=False)[0] != "OK":
                    raise error("folder_unavailable")
                if _number(c, "UIDVALIDITY", "folder") != check["uidvalidity"]:
                    raise error("folder_changed")
            elif plan["action"] == "delete":
                # Close the read-only selection; never EXPUNGE or recursively delete.
                c.unselect()
            attempted = True
            if plan["action"] == "move":
                status, data = c.uid("MOVE", ",".join(check["sizes"]), target)
            elif plan["action"] == "create":
                status, data = c.create(source)
            elif plan["action"] == "rename":
                status, data = c.rename(source, target)
            else:
                status, data = c.delete(source)
            if status == "OK":
                state = "completed"
                outcome = {
                    "code": "server_confirmed",
                    "requested_message_count": len(check.get("sizes", {})),
                    "verification_required": True,
                }
            else:
                state = "unknown"
                outcome = {"code": "write_not_confirmed"}
    except ApiError as exc:
        outcome = {"code": exc.code}
    except Exception:
        outcome = {"code": "confirmation_lost" if attempted else "connection_failed"}
    finally:
        if attempted and state != "completed":
            state = "unknown"
        with sessions() as s:
            s.execute(
                update(MailOperation)
                .where(MailOperation.id == opid)
                .values(state=state, outcome=outcome)
            )
            s.commit()
    return receipt(sessions, owner, opid)
