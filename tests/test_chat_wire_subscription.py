"""Offline tests for the Telegram campaign's getUpdates request."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lab" / "chat-services"))
import telegram_contract as contract  # noqa: E402

LEGACY_VERSION = "0.3.4"
MODERN_VERSION = "0.4.0"


@pytest.mark.parametrize(
    "version,declared",
    [
        (LEGACY_VERSION, ["message"]),
        (MODERN_VERSION, ["message", "edited_message", "message_reaction"]),
        (MODERN_VERSION, ["edited_message", "message_reaction", "message"]),
        ("0.4.1", ["message_reaction", "edited_message", "message"]),
        ("0.4", ["edited_message", "message", "message_reaction"]),
    ],
)
def test_accepts_exact_declared_subscription(version, declared):
    raw = json.dumps(declared)
    assert contract.telegram_subscription(raw, version) == tuple(declared)


@pytest.mark.parametrize(
    "version,declared",
    [
        # A 0.4 wheel that regressed to the legacy subscription: masked gate.
        (MODERN_VERSION, ["message"]),
        # A pre-0.4 wheel declaring types it does not decode.
        (LEGACY_VERSION, ["message", "edited_message", "message_reaction"]),
        # Missing or extra update types.
        (MODERN_VERSION, ["message", "edited_message"]),
        (MODERN_VERSION, ["edited_message"]),
        (MODERN_VERSION, ["message", "channel_post"]),
        (
            MODERN_VERSION,
            ["message", "edited_message", "message_reaction", "channel_post"],
        ),
        # Duplicates must not collapse into an accepted set.
        (
            MODERN_VERSION,
            ["message", "edited_message", "message_reaction", "edited_message"],
        ),
        (LEGACY_VERSION, ["message", "message"]),
        (MODERN_VERSION, ["message", "message", "message_reaction"]),
        (MODERN_VERSION, []),
        # Malformed declarations.
        (MODERN_VERSION, "message"),
        (MODERN_VERSION, ["message", 3]),
    ],
)
def test_rejects_contract_violations(version, declared):
    raw = declared if isinstance(declared, str) else json.dumps(declared)
    assert contract.telegram_subscription(raw, version) is None


@pytest.mark.parametrize(
    "version,raw",
    [
        (MODERN_VERSION, "not json"),
        ("", '["message"]'),
        ("abc", '["message"]'),
        ("0.3.invalid", '["message"]'),
        ("0.5.0", '["message", "edited_message", "message_reaction"]'),
        ("0", '["message"]'),
        ("4", '["message", "edited_message", "message_reaction"]'),
        (None, '["message"]'),
    ],
)
def test_rejects_unknown_versions(version, raw):
    assert contract.telegram_subscription(raw, version) is None
