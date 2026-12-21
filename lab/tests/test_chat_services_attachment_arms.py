"""Offline contracts for the chat-services attachment fixture arms.

The Discord and Telegram fixtures model the provider media wire for the
attachment qualification: a gateway message create carrying attachments
plus a CDN-mock download for Discord, a getUpdates document payload plus
``getFile`` and the file-download route plus the ``sendDocument`` form for
Telegram. The pure wire shapes live in ``media_contract`` (importable
here, no SDKs needed); the arms themselves are pinned by source contracts
because the lab environment has no hikari, aiogram or pydle.
"""

import ast
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "chat-services"))
import media_contract as contract  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
CHAT_SERVICES = ROOT / "lab" / "chat-services"


class FilePart:
    """One decoded multipart file part, shaped like aiohttp's FileField."""

    def __init__(self, filename, data, content_type):
        self.filename = filename
        self.content_type = content_type
        self.file = data


def hikari_form(payload, filename, data, content_type):
    """The exact multipart form hikari builds for one uploaded file."""
    import json

    return {
        "payload_json": json.dumps(payload),
        "files[0]": FilePart(filename, data, content_type),
    }


def hikari_payload(filename, content=""):
    """The payload_json body hikari assembles around one attachment."""
    return {
        "content": content,
        "nonce": "fixture-nonce",
        "allowed_mentions": {"parse": []},
        "enforce_nonce": True,
        "attachments": [{"id": 0, "filename": filename}],
    }


# ---------------------------------------------------------------------------
# media_contract: the pure wire shapes


def test_discord_attachment_payload_matches_the_sdk_shape():
    payload = contract.discord_attachment_payload(
        attachment_id=77,
        filename="hello.txt",
        content_type="text/plain",
        size=5,
        url="http://127.0.0.1:1/cdn/77/hello.txt",
    )
    # Every field the hikari entity factory reads, with the exact types:
    # a snowflake string and an int size.
    assert payload == {
        "id": "77",
        "filename": "hello.txt",
        "title": None,
        "description": None,
        "content_type": "text/plain",
        "size": 5,
        "url": "http://127.0.0.1:1/cdn/77/hello.txt",
        "proxy_url": "http://127.0.0.1:1/cdn/77/hello.txt",
        "height": None,
        "width": None,
        "ephemeral": False,
    }


def test_discord_multipart_upload_decodes_the_hikari_form():
    upload = contract.discord_multipart_upload(
        hikari_form(
            hikari_payload("hello.txt", "a caption"),
            "hello.txt",
            b"hello",
            "text/plain",
        )
    )
    assert upload.content == "a caption"
    assert upload.nonce == "fixture-nonce"
    assert upload.filename == "hello.txt"
    assert upload.content_type == "text/plain"
    assert upload.data == b"hello"


@pytest.mark.parametrize(
    "form",
    [
        # No JSON payload field alongside the file part.
        {"files[0]": FilePart("hello.txt", b"hello", "text/plain")},
        # No file part alongside the payload.
        {"payload_json": "{}"},
        # The file part must be named exactly like hikari names it.
        {
            "payload_json": '{"attachments": [{"id": 0, "filename": "a.txt"}]}',
            "files[1]": FilePart("a.txt", b"x", "text/plain"),
        },
    ],
)
def test_discord_multipart_upload_refuses_a_missing_field(form):
    with pytest.raises(ValueError):
        contract.discord_multipart_upload(form)


@pytest.mark.parametrize(
    "payload",
    [
        # The mention policy must stay the SDK's exact shape.
        {**hikari_payload("a.txt"), "allowed_mentions": {"parse": ["users"]}},
        # The nonce controls must stay present and enforced.
        {**hikari_payload("a.txt"), "enforce_nonce": False},
        {**hikari_payload("a.txt"), "nonce": ""},
        # The attachment list must name the one uploaded file.
        {**hikari_payload("a.txt"), "attachments": []},
        {**hikari_payload("a.txt"), "attachments": [{"id": 1, "filename": "a.txt"}]},
        {**hikari_payload("a.txt"), "attachments": [{"id": 0, "filename": "b.txt"}]},
    ],
)
def test_discord_multipart_upload_refuses_payload_drift(payload):
    form = hikari_form(payload, "a.txt", b"x", "text/plain")
    with pytest.raises(ValueError):
        contract.discord_multipart_upload(form)


def test_discord_multipart_upload_refuses_unreadable_file_part():
    part = SimpleNamespace(filename="a.txt", content_type="text/plain", file=None)
    form = hikari_form(hikari_payload("a.txt"), "a.txt", b"x", "text/plain")
    form["files[0]"] = part
    with pytest.raises(ValueError):
        contract.discord_multipart_upload(form)


def test_telegram_document_payload_matches_the_bot_api_shape():
    document = contract.telegram_document_payload(
        file_id="loop-file-1",
        file_unique_id="loop-unique-1",
        file_size=5,
        filename="hello.txt",
        content_type="text/plain",
    )
    assert document == {
        "file_name": "hello.txt",
        "mime_type": "text/plain",
        "file_id": "loop-file-1",
        "file_unique_id": "loop-unique-1",
        "file_size": 5,
    }


def test_telegram_get_file_result_matches_the_bot_api_shape():
    result = contract.telegram_get_file_result(
        file_id="loop-file-1",
        file_unique_id="loop-unique-1",
        file_size=5,
        file_path="documents/1/hello.txt",
    )
    # file_path is the short-lived download path the adapter resolves
    # through the server's file_url template: <base>/file/bot<token>/<path>.
    assert result == {
        "file_id": "loop-file-1",
        "file_unique_id": "loop-unique-1",
        "file_size": 5,
        "file_path": "documents/1/hello.txt",
    }


def test_telegram_send_document_upload_decodes_the_aiogram_form():
    form = {
        "chat_id": "-1001234567890",
        "message_thread_id": "42",
        "caption": "a caption",
        "document": FilePart("hello.txt", b"hello", "text/plain"),
    }
    upload = contract.telegram_send_document_upload(form)
    assert upload.chat_id == "-1001234567890"
    assert upload.thread_id == "42"
    assert upload.caption == "a caption"
    assert upload.filename == "hello.txt"
    assert upload.content_type == "text/plain"
    assert upload.data == b"hello"


def test_telegram_send_document_upload_refuses_a_missing_document_part():
    with pytest.raises(ValueError):
        contract.telegram_send_document_upload({"chat_id": "-1001234567890"})


def test_media_contract_stays_importable_without_the_sdks():
    # The module must stay stdlib-only: the lab's offline suite imports it
    # where aiohttp, hikari and aiogram do not exist.
    import subprocess

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; sys.path.insert(0, r'%s'); import media_contract; "
            "assert 'aiohttp' not in sys.modules" % CHAT_SERVICES,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# wire_boundaries: the fixture arms


@pytest.fixture(scope="module")
def boundaries_source():
    return (CHAT_SERVICES / "wire_boundaries.py").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def boundaries_tree(boundaries_source):
    return ast.parse(boundaries_source)


def test_fixture_imports_stay_off_the_runner_path(boundaries_tree):
    """hikari, aiogram and pydle stay lazy imports; media_contract is pure."""
    imported = set()
    for node in ast.iter_child_nodes(boundaries_tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert "media_contract" in imported
    for sdk in ("hikari", "aiogram", "pydle", "aiohttp"):
        if sdk == "aiohttp":
            continue  # the fixture server itself runs on aiohttp
        assert sdk not in imported


def test_discord_fixture_registers_the_cdn_download_route(boundaries_source):
    assert 'server.router.add_get("/cdn/{path:.+}", cdn_media)' in boundaries_source
    assert "async def cdn_media(request):" in boundaries_source
    # The route serves exactly the registered bytes and records the fetch.
    assert "cdn_served[path] = data" in boundaries_source
    assert "cdn_fetches.append(path)" in boundaries_source


def test_discord_fixture_send_message_grows_a_multipart_arm(boundaries_source):
    # The JSON arm keeps its contract...
    assert 'if request.content_type.startswith("multipart/"):' in boundaries_source
    assert "return await send_attachment(request)" in boundaries_source
    assert "attempts.append(body)" in boundaries_source
    assert "attempts[0] == body" in boundaries_source
    # ...and the multipart arm decodes through the shared contract, retries
    # once with identical bytes, and records the upload for byte identity.
    assert "async def send_attachment(request):" in boundaries_source
    assert "discord_multipart_upload(form)" in boundaries_source
    assert "upload_attempts.append(upload)" in boundaries_source
    assert "upload_attempts[0] == upload" in boundaries_source
    assert "uploads.append(upload)" in boundaries_source


def test_discord_fixture_ingress_file_dispatches_gateway_attachments(
    boundaries_source,
):
    assert "async def ingress_file(" in boundaries_source
    assert "await dispatch(" in boundaries_source
    assert '"MESSAGE_CREATE"' in boundaries_source
    assert "discord_attachment_payload(" in boundaries_source
    # A declared size may exceed the served body without lying twice: the
    # gateway object carries the declared size, the CDN serves the real bytes.
    assert (
        "size=declared_size if declared_size is not None else len(data)"
        in boundaries_source
    )


def test_discord_fixture_exposes_the_media_observations(boundaries_source):
    assert "uploads=uploads," in boundaries_source
    assert "cdn_fetches=cdn_fetches," in boundaries_source
    assert "ingress_file=ingress_file," in boundaries_source


def test_telegram_fixture_404s_unknown_methods_still(boundaries_source):
    # The 404 arm stays the terminal branch: getFile and sendDocument join
    # the modeled methods, everything else keeps refusing.
    assert "else:\n            raise web.HTTPNotFound()" in boundaries_source


def test_telegram_fixture_adds_getfile_and_senddocument(boundaries_source):
    assert 'elif method == "getfile":' in boundaries_source
    assert "get_file_calls.append(file_id)" in boundaries_source
    assert "telegram_get_file_result(**meta)" in boundaries_source
    assert 'elif method == "senddocument":' in boundaries_source
    assert "telegram_send_document_upload(form)" in boundaries_source
    assert "documents.append(upload)" in boundaries_source
    # The destination topic rides the document upload like the text send.
    assert 'f"{upload.chat_id}/{upload.thread_id}" == address' in boundaries_source


def test_telegram_fixture_registers_the_file_download_route(boundaries_source):
    assert (
        'server.router.add_get("/file/bot{token}/{path:.+}", file_endpoint)'
        in boundaries_source
    )
    assert "async def file_endpoint(request):" in boundaries_source
    assert "file_fetches.append(path)" in boundaries_source


def test_telegram_fixture_ingress_file_queues_a_document_update(boundaries_source):
    assert "async def ingress_file(" in boundaries_source
    assert "telegram_document_payload(" in boundaries_source
    assert 'payload["document"] = document' in boundaries_source
    assert "files[file_path] = data" in boundaries_source
    assert "get_file_calls=get_file_calls," in boundaries_source
    assert "file_fetches=file_fetches," in boundaries_source
    assert "documents=documents," in boundaries_source
    assert "ingress_file=ingress_file," in boundaries_source


# ---------------------------------------------------------------------------
# qualify.py: the runner's attachment qualification


@pytest.fixture(scope="module")
def qualify_source():
    return (CHAT_SERVICES / "qualify.py").read_text(encoding="utf-8")


def test_qualify_route_config_enables_attachments_and_message_file(
    qualify_source,
):
    # The loader defaults the section off and the route policy filtered the
    # media kind away; the qualification enables both explicitly.
    assert (
        '"attachments": {"enabled": True, "max_attachment_bytes": ATTACHMENT_CEILING}'
        in qualify_source
    )
    assert "ATTACHMENT_CEILING = 65_536" in qualify_source
    assert '"message.file"' in qualify_source


def test_qualify_media_wire_helpers(qualify_source):
    assert "def attachment_source_bytes():" in qualify_source
    assert "def attachment_oversize_bytes():" in qualify_source
    assert "def file_event_payloads(database):" in qualify_source
    assert "async def download_media(session, base, token, mxc):" in qualify_source
    assert "async def upload_media(" in qualify_source
    # The upload rides the same POST endpoint the released Matrix adapter's
    # SDK posts to, and the download rides the authenticated media endpoint
    # the pinned Synapse serves (the legacy download routes answer 404).
    assert '/_matrix/media/v3/upload"' in qualify_source
    assert '"/_matrix/client/v1/media/download/' in qualify_source
    assert "async with session.post(" in qualify_source


def test_qualify_media_roundtrip_assertions(qualify_source):
    assert "async def qualify_media():" in qualify_source
    # Only the fixtures that model the provider media arm run the leg.
    assert 'if getattr(fixture, "ingress_file", None) is not None:' in qualify_source
    # The provider → Matrix media event is observed exactly once.
    assert "if len(matching) == 1 else None" in qualify_source
    # Byte identity: the Synapse upload and the admitted content ref both
    # carry the source digest.
    assert "assert hashlib.sha256(served).hexdigest() == digest" in qualify_source
    assert 'assert descriptor["content_ref"] == f"sha256:{digest}"' in qualify_source
    # The oversize declaration admits descriptor-only with the stable
    # reason and never reaches the provider's media source.
    assert 'assert refused["unavailable_reason"] == "oversized"' in qualify_source
    assert 'assert "content_ref" not in refused' in qualify_source
    # The session baseline sits before the first ingress and the verdict
    # records the session's total fetch count; the oversize phase keeps
    # its own baseline because the documented contract pins it fetch-free.
    assert "fetches_before = len(fetches)" in qualify_source
    assert "oversize_fetches_before = len(fetches)" in qualify_source
    assert "assert len(fetches) == oversize_fetches_before" in qualify_source
    assert '"source_fetches": len(fetches) - fetches_before' in qualify_source


def test_qualify_media_session_pins_exactly_once_counts(qualify_source):
    # A duplicate landing after its leg's observation must fail the case:
    # the session rechecks the admitted event, the accepted upload count,
    # and the admitted event identity after every leg settled.
    assert "assert len(admitted) == 1" in qualify_source
    assert 'assert admitted[0]["event_id"] == event["event_id"]' in qualify_source
    assert "assert len(outbound_uploads()) == 1" in qualify_source
    # The outbound count reads only accepted uploads: the failed 503
    # attempt is recorded beside the accepted list, never in it.
    assert "def outbound_uploads():" in qualify_source
    assert "async def outbound_seen():" in qualify_source
    assert "delivered = outbound_uploads()" in qualify_source


def test_qualify_outbound_upload_byte_identity(qualify_source):
    assert "async def outbound_seen():" in qualify_source
    assert "assert hashlib.sha256(upload.data).hexdigest() == digest" in qualify_source
    # The event carries the source filename beside its caption, so the
    # provider's upload names the file exactly like the descriptor.
    assert '"filename": ATTACHMENT_OUTBOUND_FILENAME,' in qualify_source


def test_qualify_verdict_records_media_checks(qualify_source):
    assert '"attachment_ingress_bytes"' in qualify_source
    assert '"attachment_oversize_refusal"' in qualify_source
    assert '"attachment_outbound_bytes"' in qualify_source
    assert 'result["attachment_media"] = media_facts' in qualify_source


def test_qualify_hashes_the_media_contract_runner_file(qualify_source):
    assert '"media_contract.py"' in qualify_source


def test_qualify_media_events_match_on_the_descriptor_filename(qualify_source):
    # The room's media event carries the descriptor filename beside its
    # attribution-prefixed caption body, so the observation keys on the
    # filename, never on the composed body text.
    assert 'event["content"].get("filename") == ATTACHMENT_FILENAME' in qualify_source
    assert (
        'event["content"].get("filename") != ATTACHMENT_OVERSIZE_FILENAME'
        in qualify_source
    )


def test_qualify_descriptor_lookup_polls_until_admitted(qualify_source):
    # The persisted descriptor may lag its admission warning by a beat, so
    # the lookup returns None until the row lands and the wait can poll.
    assert (
        "Return the one persisted descriptor for *filename*, or None." in qualify_source
    )
    assert "assert descriptor is not None" in qualify_source
    assert 'raise AssertionError(f"no admitted message.file event' not in qualify_source


def test_discord_multipart_upload_decodes_the_real_wire_bytes():
    # aiohttp yields hikari's charset-less JSON payload field as a
    # bytearray on the real wire, and the file part as a FileField.
    form = {
        "payload_json": bytearray(
            json.dumps(hikari_payload("hello.txt", "a caption")).encode()
        ),
        "files[0]": FilePart("hello.txt", b"hello", "text/plain"),
    }
    upload = contract.discord_multipart_upload(form)
    assert upload.content == "a caption"
    assert upload.filename == "hello.txt"
    assert upload.data == b"hello"


def test_upload_parts_read_the_spooled_temp_file_shape():
    # aiohttp 3.14 hands each uploaded part's body over as a spooled
    # temporary file; both upload arms read it to exact bytes.
    import tempfile

    spooled = tempfile.SpooledTemporaryFile()
    spooled.write(b"hello")
    spooled.seek(0)
    form = {
        "payload_json": bytearray(
            json.dumps(hikari_payload("hello.txt", "a caption")).encode()
        ),
        "files[0]": SimpleNamespace(
            filename="hello.txt", content_type="text/plain", file=spooled
        ),
    }
    assert contract.discord_multipart_upload(form).data == b"hello"
    spooled.seek(0)
    document_form = {
        "chat_id": "-1001234567890",
        "document": SimpleNamespace(
            filename="hello.txt", content_type="text/plain", file=spooled
        ),
    }
    assert contract.telegram_send_document_upload(document_form).data == b"hello"


def test_telegram_send_document_resolves_the_attach_reference():
    # aiogram follows the Bot API multipart convention: the document field
    # references the attached file part through attach://<name>, and the
    # bytes ride a field named exactly that.
    form = {
        "chat_id": "-1001234567890",
        "message_thread_id": "42",
        "document": "attach://rB5u6CQY1MDSuw",
        "rB5u6CQY1MDSuw": FilePart("hello.txt", b"hello", "text/plain"),
    }
    upload = contract.telegram_send_document_upload(form)
    assert upload.chat_id == "-1001234567890"
    assert upload.thread_id == "42"
    assert upload.filename == "hello.txt"
    assert upload.data == b"hello"


def test_telegram_send_document_refuses_a_bare_reference():
    with pytest.raises(ValueError):
        contract.telegram_send_document_upload({"document": "not-attach://x"})
