"""Exact Bot API subscriptions for the Telegram wheels qualified by this lab."""

import json
import re

_SUBSCRIPTIONS = {
    "0.3": frozenset({"message"}),
    "0.4": frozenset({"message", "edited_message", "message_reaction"}),
}


def telegram_subscription(raw, version):
    """Return the declared types only for a known, exact, duplicate-free set."""
    if not isinstance(version, str):
        return None
    match = re.fullmatch(r"([0-9]+\.[0-9]+)(?:\.[0-9]+)?", version)
    expected = _SUBSCRIPTIONS.get(match[1]) if match else None
    if not expected:
        return None
    try:
        declared = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(declared, list) or len(declared) != len(expected):
        return None
    if (
        not all(isinstance(update, str) for update in declared)
        or set(declared) != expected
    ):
        return None
    return tuple(declared)
