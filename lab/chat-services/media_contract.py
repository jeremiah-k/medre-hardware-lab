"""Exact provider wire shapes for the chat fixtures' attachment arms.

The adapters decode provider attachment traffic through their pinned SDKs,
so a fixture arm that drifts from the SDK's own expectations either crashes
a case or silently passes the wrong shape. The pure wire shapes — the
gateway attachment object the Discord entity factory deserializes, the
multipart form hikari builds for one uploaded file, the Bot API document
and getFile results, and the sendDocument form aiogram assembles — live
here so the offline suite pins them without those SDKs installed.
"""

import json
from typing import NamedTuple

#: The multipart field name hikari uses for the first uploaded file.
DISCORD_MULTIPART_FILE_FIELD = "files[0]"

#: The form field name aiogram uses for one sendDocument upload.
TELEGRAM_DOCUMENT_FIELD = "document"


def _part_bytes(part):
    # aiohttp 3.14 hands each uploaded part's body over as a spooled
    # temporary file; the raw in-memory shapes cover the offline stubs and
    # older parsers.
    data = getattr(part, "file", None)
    if isinstance(data, (bytes, bytearray, memoryview)):
        return bytes(data)
    if data is None:
        raise ValueError("the upload part carries no file payload")
    read = getattr(data, "read", None)
    if callable(read):
        return bytes(read())
    raise ValueError(
        f"the upload part carries no readable payload: {type(data).__name__}"
    )


def discord_attachment_payload(*, attachment_id, filename, content_type, size, url):
    """One gateway attachment object exactly as hikari deserializes it.

    The entity factory reads ``id``, ``filename``, ``content_type``,
    ``size`` and both URLs from the message payload; every other field is
    optional on the wire but always present on a real Discord attachment,
    so the fixture carries them explicitly.
    """
    return {
        "id": str(attachment_id),
        "filename": filename,
        "title": None,
        "description": None,
        "content_type": content_type,
        "size": int(size),
        "url": url,
        "proxy_url": url,
        "height": None,
        "width": None,
        "ephemeral": False,
    }


class DiscordUpload(NamedTuple):
    """The wire facts of one multipart message upload."""

    content: str | None
    nonce: str
    filename: str
    content_type: str | None
    data: bytes


def discord_multipart_upload(form):
    """Decode one hikari multipart message POST into its exact wire facts.

    *form* maps field names to decoded string fields and file parts, as
    aiohttp's ``request.post()`` yields them. Every drift from the shape
    hikari builds — the JSON payload field, its mention and nonce
    controls, the attachment list naming the file part, the file part
    itself — raises ValueError, so a drifting SDK turns into a loud
    fixture refusal instead of a silently passed case.
    """
    if DISCORD_MULTIPART_FILE_FIELD not in form:
        raise ValueError("the multipart upload carries no files[0] part")
    # aiohttp yields the charset-less JSON payload field as a bytearray on
    # the real hikari wire; accept the decoded form too.
    raw = form.get("payload_json")
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8")
    if not isinstance(raw, str):
        raise ValueError("the multipart upload carries no payload_json field")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"payload_json is not JSON: {exc}") from None
    if payload.get("allowed_mentions") != {"parse": []}:
        raise ValueError("payload_json allowed_mentions drifted from hikari's form")
    if payload.get("enforce_nonce") is not True or not payload.get("nonce"):
        raise ValueError("payload_json carries no enforce_nonce/nonce pair")
    part = form[DISCORD_MULTIPART_FILE_FIELD]
    declared = payload.get("attachments")
    expected = [{"id": 0, "filename": part.filename}]
    if declared != expected:
        raise ValueError(
            f"payload_json attachments drifted from the file part: {declared!r}"
        )
    return DiscordUpload(
        content=payload.get("content"),
        nonce=payload["nonce"],
        filename=part.filename,
        content_type=part.content_type,
        data=_part_bytes(part),
    )


def telegram_document_payload(
    *, file_id, file_unique_id, file_size, filename, content_type
):
    """One Bot API document object exactly as aiogram deserializes it."""
    return {
        "file_name": filename,
        "mime_type": content_type,
        "file_id": file_id,
        "file_unique_id": file_unique_id,
        "file_size": int(file_size),
    }


def telegram_get_file_result(*, file_id, file_unique_id, file_size, file_path):
    """One getFile result exactly as aiogram deserializes it.

    ``file_path`` is the short-lived download path the adapter resolves
    through the server's ``file_url`` template into
    ``<base>/file/bot<token>/<file_path>`` — the loopback fixture serves
    exactly that route.
    """
    return {
        "file_id": file_id,
        "file_unique_id": file_unique_id,
        "file_size": int(file_size),
        "file_path": file_path,
    }


class TelegramDocumentUpload(NamedTuple):
    """The wire facts of one sendDocument upload."""

    chat_id: str | None
    thread_id: str | None
    caption: str | None
    filename: str | None
    content_type: str | None
    data: bytes


def telegram_send_document_upload(form):
    """Decode one sendDocument form post into its exact wire facts.

    aiogram follows the Bot API's multipart convention: the media field
    references the attached file part through ``attach://<name>`` and the
    bytes ride a field named exactly *name*.
    """
    document = form.get(TELEGRAM_DOCUMENT_FIELD)
    if isinstance(document, str):
        if not document.startswith("attach://"):
            raise ValueError("the sendDocument form carries no attach reference")
        part = form.get(document.removeprefix("attach://"))
    else:
        part = document
    if part is None or isinstance(part, str):
        raise ValueError("the sendDocument form carries no document part")
    return TelegramDocumentUpload(
        chat_id=form.get("chat_id"),
        thread_id=form.get("message_thread_id"),
        caption=form.get("caption"),
        filename=part.filename,
        content_type=part.content_type,
        data=_part_bytes(part),
    )
