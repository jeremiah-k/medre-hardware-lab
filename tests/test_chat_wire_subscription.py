"""Telegram loopback fixture subscription contract.

The fixture serves only update types the installed selected wheel actually
declares at ``getUpdates``. Pre-0.4 wheels subscribe to exactly
``{"message"}``; the 0.4 line additionally decodes edits and reactions
(``{"message", "edited_message", "message_reaction"}``). The gate binds to
the installed adapter version, and duplicates, missing or extra types, and
unknown versions all fail: a collapsed duplicate or a permissive fallback
would mask a wheel that stopped declaring the types it must decode.

This module stays dependency-free so the contract tests run under the
locked dev CI without the campaign's optional clients.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHAT_SERVICES = ROOT / "lab" / "chat-services"

LEGACY_VERSION = "0.3.5"
MODERN_VERSION = "0.4.0"


def load_contract():
    spec = importlib.util.spec_from_file_location(
        "telegram_contract", CHAT_SERVICES / "telegram_contract.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(CHAT_SERVICES))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(CHAT_SERVICES))
    return module


@pytest.fixture(scope="module")
def contract():
    return load_contract()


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
def test_accepts_exact_declared_subscription(contract, version, declared):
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
        (MODERN_VERSION, []),
        # Malformed declarations.
        (MODERN_VERSION, "message"),
        (MODERN_VERSION, ["message", 3]),
    ],
)
def test_rejects_contract_violations(contract, version, declared):
    raw = declared if isinstance(declared, str) else json.dumps(declared)
    assert contract.telegram_subscription(raw, version) is None


@pytest.mark.parametrize(
    "version,raw",
    [
        (MODERN_VERSION, "not json"),
        ("", '["message"]'),
        ("abc", '["message"]'),
        ("0", '["message"]'),
        ("4", '["message", "edited_message", "message_reaction"]'),
        (None, '["message"]'),
    ],
)
def test_rejects_unknown_versions(contract, version, raw):
    assert contract.telegram_subscription(raw, version) is None
