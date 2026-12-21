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

import json

LEGACY_SUBSCRIPTION = ("message",)
MODERN_SUBSCRIPTION = ("message", "edited_message", "message_reaction")


def expected_subscription(version):
    """The exact subscription tuple for an installed adapter version."""
    if not isinstance(version, str):
        return None
    parts = version.split(".")
    if len(parts) < 2 or not all(part.isdigit() for part in parts[:2]):
        return None
    # The 0.4 train carries edit and reaction decode; any later train keeps it.
    modern = (int(parts[0]), int(parts[1])) >= (0, 4)
    return MODERN_SUBSCRIPTION if modern else LEGACY_SUBSCRIPTION


def telegram_subscription(raw, version):
    """The declared subscription for this wheel, or None off-contract."""
    expected = expected_subscription(version)
    if expected is None:
        return None
    try:
        declared = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(declared, list) or not all(
        isinstance(update, str) for update in declared
    ):
        return None
    if len(set(declared)) != len(declared):
        return None
    return tuple(declared) if set(declared) == set(expected) else None
