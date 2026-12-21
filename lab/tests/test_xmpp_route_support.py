"""Offline contracts for the XMPP lab-route support helpers."""

import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "xmpp"))
from prosody_support import (  # noqa: E402
    ALLOWED_ATTACHMENT_HOST,
    build_bridge_config,
    preallocate_loopback_port,
    render_prosody_config,
    rewrite_upload_host,
    scan_generated_material,
    slot_url_hosts,
    xmpp_adapter_config,
)


def test_adapter_config_carries_the_route_schema_without_the_secret():
    config = xmpp_adapter_config(
        server_host="127.0.0.1",
        server_port=5222,
        jid="medre_xmpp_bridge_qual@localhost",
        rooms=("medre@conference.localhost",),
        peers=("medre_counterpart_qual@localhost",),
        nickname="medre",
    )
    assert config["jid"] == "medre_xmpp_bridge_qual@localhost"
    assert config["host"] == "127.0.0.1" and config["port"] == 5222
    assert config["rooms"] == ["medre@conference.localhost"]
    assert config["peers"] == ["medre_counterpart_qual@localhost"]
    assert config["nickname"] == "medre"
    # The sanctioned inbound-fetch knob defaults to the loopback upload host.
    assert config["allowed_attachment_hosts"] == [ALLOWED_ATTACHMENT_HOST]
    # The disposable password travels only by environment override.
    assert "password" not in config
    assert not any("secret" in key or "credential" in key for key in config)


def test_adapter_config_rejects_unprepared_identities_and_hosts():
    with pytest.raises(ValueError, match="bare"):
        xmpp_adapter_config(
            server_host="127.0.0.1",
            server_port=5222,
            jid="medre@localhost/resource",
        )
    with pytest.raises(ValueError, match="bare"):
        xmpp_adapter_config(
            server_host="127.0.0.1",
            server_port=5222,
            jid="medre@localhost",
            rooms=("Medre@conference.localhost",),
        )
    with pytest.raises(ValueError, match="lowercase"):
        xmpp_adapter_config(
            server_host="127.0.0.1",
            server_port=5222,
            jid="medre@localhost",
            allowed_attachment_hosts=("127.0.0.1", "LocalHost"),
        )


def test_preallocate_loopback_port_returns_a_rebindable_port():
    port = preallocate_loopback_port()
    assert 1 <= port <= 65535
    # The allocator closed its probe socket, so the campaign can map the
    # port: a fresh listener on the same address must bind.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))
    with socket.socket() as first, socket.socket() as second:
        first.bind(("127.0.0.1", 0))
        second.bind(("127.0.0.1", 0))
        assert first.getsockname()[1] != second.getsockname()[1]


def test_bridge_config_enables_attachments_and_the_file_policy():
    xmpp = xmpp_adapter_config(
        server_host="127.0.0.1",
        server_port=5222,
        jid="medre_xmpp_bridge_qual@localhost",
        rooms=("medre@conference.localhost",),
        peers=("medre_counterpart_qual@localhost",),
    )
    config = build_bridge_config(
        homeserver="http://127.0.0.1:8008",
        bridge_user_id="@medre_xmpp_bridge_qual:localhost",
        muc_room_id="!roommuc:localhost",
        direct_room_id="!roomdirect:localhost",
        xmpp_adapter=xmpp,
        muc_room_jid="medre@conference.localhost",
        direct_peer_jid="medre_counterpart_qual@localhost",
    )
    assert config["attachments"]["enabled"] is True
    assert config["storage"] == {"backend": "sqlite"}
    for route_id, dest in (
        ("matrix_xmpp_muc", "medre@conference.localhost"),
        ("matrix_xmpp_direct", "medre_counterpart_qual@localhost"),
    ):
        route = config["routes"][route_id]
        assert route["directionality"] == "bidirectional"
        assert route["source_adapters"] == ["matrix_bridge"]
        assert route["dest_adapters"] == ["xmpp_bridge"]
        assert route["dest_channel"] == dest
        # The route policy must admit media events, not only text.
        assert route["policy"]["allowed_event_types"] == [
            "message.created",
            "message.text",
            "message.file",
        ]
    assert config["routes"]["matrix_xmpp_muc"]["source_room"] == "!roommuc:localhost"
    assert (
        config["routes"]["matrix_xmpp_direct"]["source_room"] == "!roomdirect:localhost"
    )


def test_render_prosody_config_pins_the_external_upload_url():
    text = render_prosody_config(external_url="http://127.0.0.1:5281/")
    assert 'http_external_url = "http://127.0.0.1:5281/"' in text
    assert 'VirtualHost "localhost"' in text
    assert 'Component "conference.localhost" "muc"' in text
    # Rooms are instant: the adapter creates the room by joining, and a
    # locked room would refuse the counterpart's join until a config form
    # nobody submits.
    assert "muc_room_locking = false" in text
    # Registration is closed; the disposable accounts are provisioned by
    # the campaign through prosodyctl before the server starts.
    assert "allow_registration = false" in text
    # The route process must never negotiate a plaintext c2s stream.
    assert "c2s_require_encryption = true" in text
    # The upload ceiling matches the attachment policy's default budget.
    assert "http_file_share_size_limit = 10485760" in text
    # Prosody binds its HTTP service to its own loopback by default,
    # which a docker publish can never reach; the host-side exposure is
    # pinned to 127.0.0.1 by the publish mapping instead.
    assert 'http_interface = { "*"' in text
    # Slot URLs name 127.0.0.1, so uploads arrive with a Host header no
    # virtual host owns; the default host routes them to the uploads.
    assert 'http_default_host = "localhost"' in text


def test_render_prosody_config_rejects_a_non_loopback_external_url():
    for url in ("http://example.com/", "https://127.0.0.1:5281/", "not-a-url"):
        with pytest.raises(ValueError, match="loopback"):
            render_prosody_config(external_url=url)


def test_slot_url_hosts_read_the_preallocated_mapping():
    get = "http://127.0.0.1:5281/file_share/8Kj3/proof.bin"
    put = "http://127.0.0.1:5281/file_share/upload/8Kj3/proof.bin"
    assert slot_url_hosts(get, put) == (("127.0.0.1", 5281), ("127.0.0.1", 5281))
    with pytest.raises(ValueError, match="upload host"):
        slot_url_hosts("http://localhost:5281/x", put)


def test_rewrite_upload_host_swaps_only_the_hostname():
    rewritten = rewrite_upload_host(
        "http://127.0.0.1:5281/file_share/8Kj3/proof.bin?token=a-b", "localhost"
    )
    assert rewritten == "http://localhost:5281/file_share/8Kj3/proof.bin?token=a-b"
    assert rewrite_upload_host(rewritten, "127.0.0.1").startswith("http://127.0.0.1:")


def test_scan_generated_material_counts_every_credential_form(tmp_path):
    import base64

    bridge_password = "bridge-pw-value"
    counterpart_password = "counterpart-pw-value"
    ca_body = "MIIC Key-Body+abc123=="
    wrapped_body = "MIICFirstWrappedLine\nMIICSecondWrappedLine\n"
    (tmp_path / "qualification.log").write_text("clean run\n", encoding="utf-8")
    (tmp_path / "leak.txt").write_text(f"oops {bridge_password}\n", encoding="utf-8")
    (tmp_path / "leak2.txt").write_text(
        base64.b64encode(counterpart_password.encode()).decode() + "\n",
        encoding="utf-8",
    )
    (tmp_path / "leak3.txt").write_text(f"key body {ca_body}\n", encoding="utf-8")
    # A PEM transcription keeps the body's line breaks, so the wrapped
    # representation is its own needle; the generated key file itself is
    # the intentional holder and never reads as a leak of itself.
    pem_copy = f"-----BEGIN PRIVATE KEY-----\n{wrapped_body}-----END PRIVATE KEY-----\n"
    (tmp_path / "leak4.txt").write_text(pem_copy, encoding="utf-8")
    (tmp_path / "ca.key").write_text(pem_copy, encoding="utf-8")
    # The campaign's own scan-input file is the one intentional holder:
    # both disposable passwords live there, and the scan must skip it.
    (tmp_path / ".xmpp-scan-secret").write_text(
        f"bridge\nbridge-user\n{bridge_password}\n"
        f"counterpart\ncounterpart-user\n{counterpart_password}\n",
        encoding="utf-8",
    )
    result = scan_generated_material(
        tmp_path,
        {
            "bridge": ("medre_xmpp_bridge_qual", bridge_password),
            "counterpart": ("medre_counterpart_qual", counterpart_password),
            "lab_ca_key": ("lab-ca", ca_body),
            "lab_ca_key_pem": ("lab-ca-pem", wrapped_body),
        },
    )
    assert result["bridge"]["raw"]["occurrences"] == 1
    assert result["bridge"]["raw"]["files"] == ["leak.txt"]
    assert ".xmpp-scan-secret" not in result["bridge"]["raw"]["files"]
    assert ".xmpp-scan-secret" not in result["counterpart"]["raw"]["files"]
    assert result["counterpart"]["base64"]["occurrences"] == 1
    assert result["counterpart"]["base64"]["files"] == ["leak2.txt"]
    assert result["lab_ca_key"]["raw"]["occurrences"] == 1
    # Neither SASL PLAIN transcription exists in this tree.
    assert result["bridge"]["base64_sasl_plain"] == {"occurrences": 0, "files": []}
    assert result["bridge"]["base64_sasl_plain_xmpp_authzid"] == {
        "occurrences": 0,
        "files": [],
    }
    # The CA key body is itself base64; the scanner's base64 form of it is
    # a double-encoded needle no written file can carry by accident.
    assert result["lab_ca_key"]["base64"] == {"occurrences": 0, "files": []}
    assert result["lab_ca_key_pem"]["raw"] == {
        "occurrences": 1,
        "files": ["leak4.txt"],
    }
    assert "ca.key" not in result["lab_ca_key_pem"]["raw"]["files"]
    assert "ca.key" not in result["lab_ca_key"]["raw"]["files"]
    # A credential that never leaked reports zero everywhere.
    assert result["bridge"]["base64"] == {"occurrences": 0, "files": []}


def test_scan_catches_both_sasl_plain_transcriptions(tmp_path):
    """The shared and XMPP-shaped SASL needles each catch their exchange."""
    import base64

    bridge_password = "bridge-pw-value"
    # Both SASL PLAIN transcriptions are needles: the shared IRC shape and
    # the XMPP form whose RFC 4616 message names the account's bare JID as
    # its authorization identifier.
    (tmp_path / "leak5.txt").write_text(
        base64.b64encode(
            f"\x00medre_xmpp_bridge_qual\x00{bridge_password}".encode()
        ).decode()
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "leak6.txt").write_text(
        base64.b64encode(
            f"\x00medre_xmpp_bridge_qual@localhost\x00medre_xmpp_bridge_qual\x00{bridge_password}".encode()
        ).decode()
        + "\n",
        encoding="utf-8",
    )
    result = scan_generated_material(
        tmp_path,
        {"bridge": ("medre_xmpp_bridge_qual", bridge_password)},
    )
    # The JID-authzid transcription contains the shorter exchange's tail,
    # so the shared needle matches both transcriptions.
    assert result["bridge"]["base64_sasl_plain"] == {
        "occurrences": 2,
        "files": ["leak5.txt", "leak6.txt"],
    }
    assert result["bridge"]["base64_sasl_plain_xmpp_authzid"] == {
        "occurrences": 1,
        "files": ["leak6.txt"],
    }
