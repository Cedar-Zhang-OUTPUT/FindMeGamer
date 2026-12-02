"""Server-configured SMTP, TLS by default; post-DATA uncertainty is not retried."""

import smtplib
import ssl
from email import policy

from .sending import email_address, smtp_ready
from .microsoft import MailOAuthError, access_token, authenticate_smtp
from .mime import build_message


def rejection(code, raw):
    """Retain only classification evidence, never raw provider prose/addresses."""
    import re

    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    match = re.search(r"\b([245]\.\d{1,3}\.\d{1,3})\b", text)
    status = match[1] if match else ""
    invalid = status in {"5.1.1", "5.1.3"}
    # Enhanced policy status alone includes ordinary list access restrictions.
    # Trip the sender only on explicit reputation evidence, never generic 5.7.1.
    reputation = bool(
        re.search(
            r"\b(?:blocked|rejected)\s+(?:as|for|due to|because of)\s+"
            r"(?:suspected\s+)?(?:spam|unsolicited mail)\b|"
            r"\b(?:identified|flagged|classified|detected|marked)\s+as\s+"
            r"(?:spam|unsolicited mail)\b|"
            r"\b(?:spam|unsolicited mail)\s+(?:detected|blocked|rejected)\b|"
            r"\btriggered our junk email filters\b|"
            r"\bfound on one or more RBLs\b|\b(?:abusixdblblack|abusixip)\b|"
            r"\b(?:listed|blocked|blacklisted)\s+(?:on|by|in)\s+(?:the\s+)?"
            r"(?:Spamhaus|SpamCop|Abusix|RBL|DNSBL)\b",
            text,
            re.I,
        )
    )
    return {
        "provider": "smtp",
        "smtp_status": int(code),
        "action": "failed",
        "status": status,
        "category": (
            "invalid_recipient"
            if invalid
            else "spam_blocked" if reputation else "delivery_failure"
        ),
        "diagnostic": "421 4.7.28" if status == "4.7.28" else "",
    }


def deliver(config, message, message_id):
    if config.smtp_allowed_recipients and message["to"].casefold() not in {
        address.casefold() for address in config.smtp_allowed_recipients
    }:
        return {"state": "failed", "code": "smtp_recipient_not_allowed"}
    if not smtp_ready(config):
        return {"state": "failed", "code": "configuration_missing"}
    if config.email_transport == "microsoft_graph":
        from .graph import deliver as graph_deliver

        return graph_deliver(config, message, message_id)
    connection = None
    attempting_data = False
    try:
        sender = email_address(message["from"])
        recipient = email_address(message["to"])
        mail = build_message(message, message_id)
        # Freeze MIME boundaries before SMTP so the stored copy is byte-for-byte
        # identical to what was submitted (excluding SMTP dot stuffing).
        sent_copy = (
            mail.as_bytes(policy=policy.SMTP) if config.smtp_save_sent_copy else None
        )
        if config.smtp_encryption == "tls":
            connection = smtplib.SMTP_SSL(
                config.smtp_host,
                config.smtp_port,
                timeout=10,
                context=ssl.create_default_context(),
            )
        else:
            connection = smtplib.SMTP(config.smtp_host, config.smtp_port, timeout=10)
            if config.smtp_encryption == "starttls":
                connection.starttls(context=ssl.create_default_context())
        if config.smtp_encryption != "none":
            if config.smtp_auth == "microsoft_oauth":
                token = access_token(config, config.smtp_username)
                authenticate_smtp(connection, config.smtp_username, token)
            else:
                connection.login(
                    config.smtp_username, config.smtp_password.get_secret_value()
                )
        attempting_data = True
        refusals = connection.send_message(mail, from_addr=sender, to_addrs=[recipient])
        if refusals:
            code, detail = next(iter(refusals.values()))
            return {
                "state": "failed",
                "code": "smtp_recipient_rejected",
                "diagnostics": rejection(code, detail),
            }
        result = {"state": "sent", "code": None}
        if sent_copy is not None:
            # Internal only. SendStore never persists these bytes in diagnostics
            # or returns them to the API caller.
            result["_sent_copy_mime"] = sent_copy
        return result
    except MailOAuthError as exc:
        result = {"state": "failed", "code": exc.code}
        if exc.smtp_status is not None:
            result["diagnostics"] = {"provider": "smtp", "smtp_status": exc.smtp_status}
        return result
    except smtplib.SMTPAuthenticationError:
        return {"state": "failed", "code": "smtp_authentication_rejected"}
    except smtplib.SMTPRecipientsRefused as exc:
        code, detail = next(iter(exc.recipients.values()), (550, b""))
        return {
            "state": "failed",
            "code": "smtp_recipient_rejected",
            "diagnostics": rejection(code, detail),
        }
    except smtplib.SMTPResponseException as exc:
        return {
            "state": "failed",
            "code": "smtp_request_rejected",
            "diagnostics": rejection(exc.smtp_code, exc.smtp_error),
        }
    except smtplib.SMTPNotSupportedError:
        # An explicit negative SMTP response is not an ambiguous acceptance.
        return {"state": "failed", "code": "smtp_request_rejected"}
    except Exception:
        return {
            "state": "unknown" if attempting_data else "failed",
            "code": (
                "smtp_confirmation_lost"
                if attempting_data
                else "smtp_connection_failed"
            ),
        }
    finally:
        if connection is not None:
            try:
                connection.quit()
            except Exception:
                pass
            try:
                connection.close()
            except Exception:
                pass
