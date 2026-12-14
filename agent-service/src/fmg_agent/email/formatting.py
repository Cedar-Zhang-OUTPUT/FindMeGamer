"""Explicit, bounded inline formatting with escaped HTML and a text alternative."""

from html import escape
import re

# Deliberately small syntax: bold, highlight and strikethrough, including nesting.
INLINE = re.compile(r"(\*\*|==|~~)(?=\S)(.+?)(?<=\S)\1")
TAGS = {
    "**": ("<strong>", "</strong>"),
    "==": ('<span style="background-color:#fff2cc;color:#000000">', "</span>"),
    "~~": ("<s>", "</s>"),
}


def inline(text, depth=0):
    if depth >= 8:
        return text, escape(text)
    plain, html, offset = [], [], 0
    for match in INLINE.finditer(text):
        prefix = text[offset : match.start()]
        plain.append(prefix)
        html.append(escape(prefix))
        child_text, child_html = inline(match.group(2), depth + 1)
        opening, closing = TAGS[match.group(1)]
        plain.append(child_text)
        html.append(opening + child_html + closing)
        offset = match.end()
    plain.append(text[offset:])
    html.append(escape(text[offset:]))
    return "".join(plain), "".join(html)


def format_body(message, body_format="plain_text"):
    if body_format == "plain_text":
        return message
    if body_format != "markdown":
        raise ValueError("Unsupported body format")
    source = message["text"]
    text, html = inline(source)
    if message.get("format") == "signature_image":
        return {
            **message,
            "body_format": "markdown",
            "markdown": source,
            "text": text,
            "html": message["html"].replace(
                escape(source).replace("\n", "<br>\n"), html.replace("\n", "<br>\n"), 1
            ),
        }
    return {
        **message,
        "format": "rich_text",
        "body_format": "markdown",
        "markdown": source,
        "text": text,
        "html": '<!doctype html><html><body><div style="font-family:Arial,sans-serif;font-size:14px;line-height:1.5">'
        + html.replace("\n", "<br>\n")
        + "</div></body></html>",
    }


def embed_images(message, payload, *, prepared=None):
    from ..errors import ApiError

    images = payload.get("inline_images") or {}
    if payload.get("template_id") is not None:
        if images:
            raise ApiError(422, "custom_body_required", "Images require custom text.")
        return message
    marker = re.compile(r"\[\[image:([a-zA-Z0-9_-]{1,48})\]\]")
    text = message["text"]
    if not images and "[[image:" not in text:
        return message
    html = (
        message.get("html")
        or "<html><body>" + escape(text).replace("\n", "<br>\n") + "</body></html>"
    )
    if (
        set(marker.findall(text)) != set(images)
        or marker.findall(text) != marker.findall(html)
        or "[[image:" in marker.sub("", text)
        or marker.findall(payload["text"]) != marker.findall(text)
    ):
        raise ApiError(
            422, "image_mismatch", "Match each [[image:name]] to an inline image."
        )
    parts = prepare_images(images) if prepared is None else prepared

    def render(match):
        name = match[1]
        cid = parts[name]["cid"]
        return f'<img src="cid:{cid}" alt="{name}" style="max-width:100%;height:auto">'

    return {
        **message,
        "format": "rich_text",
        "inline_images": list(parts.values()),
        "text": marker.sub(lambda m: f"[Image: {m[1]}]", text),
        "html": marker.sub(render, html),
    }


def public_message(message):
    if message.get("inline_images"):
        images = [
            {k: v for k, v in image.items() if k != "data"}
            for image in message["inline_images"]
        ]
        return {**message, "inline_images": images}
    return message


def prepare_images(images):
    from base64 import b64decode
    from hashlib import sha256
    from ..errors import ApiError

    remaining = 3 * 1024 * 1024
    parts = {}
    for name, data in images.items():
        try:
            if len(data) > 4 * ((remaining + 2) // 3):
                raise ValueError
            raw = b64decode(data, validate=True)
            remaining -= len(raw)
            if remaining < 0:
                raise ValueError
            if raw.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") and raw.endswith(
                b"IEND\xaeB`\x82"
            ):
                kind = "png"
            elif raw.startswith(b"\xff\xd8\xff") and raw.endswith(b"\xff\xd9"):
                kind = "jpeg"
            else:
                raise ValueError
        except ValueError:
            raise ApiError(
                422, "invalid_image", "Use PNG or JPEG images totaling at most 3 MiB."
            ) from None
        digest = sha256(raw).hexdigest()
        parts[name] = dict(
            name=name,
            type=kind,
            size=len(raw),
            sha256=digest,
            cid=f"{name}.{digest[:16]}@fmg.inline",
            data=data,
        )

    return parts


def resolve_images(session, preview, task=None):
    """Hydrate shared bytes for transport or Sent repair, including retry previews."""
    from ..outreach import OutreachTask
    from ..errors import ApiError

    message = preview.message
    task_id = message.get("image_task_id")
    if not task_id:
        return message
    if task is None:
        task = session.get(OutreachTask, task_id)
    if task and task.id == task_id and task.token_id == preview.token_id:
        parts = prepare_images(task.template.get("_image_data", {}))
        restored = {**message, "inline_images": list(parts.values())}
        if public_message(restored) == message and parts:
            return restored
    raise ApiError(409, "image_mismatch", "Frozen task images unavailable or changed.")
