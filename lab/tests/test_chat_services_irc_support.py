"""Offline contracts for the IRC campaign support helpers."""

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "chat-services"))
from irc_support import (  # noqa: E402
    ERGO_TLS_CERT,
    ERGO_TLS_KEY,
    SCAN_INPUT_FILE,
    image_reference,
    irc_adapter_config,
    render_ergo_config,
    route_environment,
    scan_credential_forms,
)

ROOT = Path(__file__).resolve().parents[2]
CHAT_SERVICES = ROOT / "lab" / "chat-services"

DIGEST_PIN = re.compile(r"^[^@:\s]+@sha256:[0-9a-f]{64}$")


def test_render_ergo_config_drops_plaintext_and_fixes_paths(tmp_path):
    source = tmp_path / "default.yaml"
    target = tmp_path / "ircd.yaml"
    source.write_text(
        "server:\n"
        "    listeners:\n"
        '        ":6667":\n'
        "\n"
        '        ":6697":\n'
        "            tls:\n"
        f"                cert: {ERGO_TLS_CERT}\n"
        f"                key: {ERGO_TLS_KEY}\n"
        "languages:\n"
        "    path: languages\n",
        encoding="utf-8",
    )
    render_ergo_config(source, target)
    text = target.read_text(encoding="utf-8")
    assert '\n        ":6667":' not in text
    assert f"cert: {ERGO_TLS_CERT}" in text and f"key: {ERGO_TLS_KEY}" in text
    assert "path: /ircd-bin/languages" in text


def test_render_ergo_config_keeps_the_neighbor_of_a_dropped_listener(tmp_path):
    source = tmp_path / "default.yaml"
    target = tmp_path / "ircd.yaml"
    source.write_text(
        '        ":6667":\n'
        '        ":6697":\n'
        "            tls:\n"
        f"                cert: {ERGO_TLS_CERT}\n",
        encoding="utf-8",
    )
    render_ergo_config(source, target)
    text = target.read_text(encoding="utf-8")
    assert '":6667":' not in text
    assert '":6697":' in text and f"cert: {ERGO_TLS_CERT}" in text


def test_adapter_config_matches_the_published_schema():
    config = irc_adapter_config(
        server_host="127.0.0.1",
        server_port=6697,
        channels=["#medre"],
        nickname="medre",
        sasl_username="medre",
    )
    assert config["server"] == "127.0.0.1" and config["port"] == 6697
    assert config["channels"] == ["#medre"]
    assert config["nickname"] == "medre" and config["sasl_username"] == "medre"
    # TLS is unconditional and the secret travels by environment override.
    assert config["sasl_mechanism"] == "PLAIN"
    assert "sasl_password" not in config
    assert not any("plaintext" in key or "tls" in key for key in config)
    # Relay fidelity is measured at the adapter's hard ceiling.
    assert config["max_text_bytes"] == 440


def test_adapter_config_rejects_bad_channel_shapes():
    for channel in ("medre", "#med re", "#med,re", "#med:re"):
        with pytest.raises(ValueError, match="channel shape"):
            irc_adapter_config(
                server_host="127.0.0.1",
                server_port=6697,
                channels=[channel],
                nickname="medre",
                sasl_username="medre",
            )


def test_route_environment_makes_the_route_trust_the_lab_ca():
    assert route_environment("/run/ca.pem") == {"SSL_CERT_FILE": "/run/ca.pem"}


def test_image_reference_requires_a_digest_pin():
    pinned = "ergochat/ergo@sha256:" + "a" * 64
    assert image_reference(pinned) == pinned
    for bad in ("ergochat/ergo:latest", "ergochat/ergo", "sha256:zz"):
        with pytest.raises(ValueError, match="digest-pinned"):
            image_reference(bad)


def test_scan_credential_forms_counts_every_wire_form(tmp_path):
    import base64
    import zipfile

    secret = "s3cret-value"
    username = "medre_bridge_qual_long"
    (tmp_path / "qualification.log").write_text(
        f"nothing here, and the {SCAN_INPUT_FILE} is skipped\n", encoding="utf-8"
    )
    (tmp_path / SCAN_INPUT_FILE).write_text(f"irc\n{username}\n{secret}\n")
    support = tmp_path / "state"
    support.mkdir()
    with zipfile.ZipFile(support / "support.zip", "w") as archive:
        archive.writestr("config.yaml", "sasl_password: <redacted>")
        archive.writestr("diagnostics.json", "clean")
    (tmp_path / "leak.txt").write_text(f"oops {secret}", encoding="utf-8")
    forms = scan_credential_forms(tmp_path, username, secret)
    assert forms["raw"]["occurrences"] == 1
    assert forms["raw"]["files"] == ["leak.txt"]
    for form in ("base64", "base64_nul_prefixed", "base64_sasl_plain"):
        assert forms[form]["occurrences"] == 0, form
        assert forms[form]["files"] == []
    assert (
        base64.b64encode(secret.encode()).decode()
        not in (tmp_path / "qualification.log").read_text()
    )


def test_scan_credential_forms_finds_the_sasl_payload_form(tmp_path):
    import base64

    secret = "pw"
    username = "medre"
    payload = base64.b64encode(f"\x00{username}\x00{secret}".encode()).decode()
    (tmp_path / "wire.log").write_text(f">> AUTHENTICATE {payload}\n", encoding="utf-8")
    forms = scan_credential_forms(tmp_path, username, secret)
    assert forms["base64_sasl_plain"]["occurrences"] == 1
    assert forms["raw"]["occurrences"] == 0
