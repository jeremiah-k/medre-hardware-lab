"""Host-side assertions over the fake legs' recorded control logs.

Every fake-leg scenario asserts HERE, never from adapter return values: the
at-head probe (in its one-shot container) only DRIVES the pinned adapter,
and the PASS verdicts stand on what the fake itself recorded.

Usage:
    python3 fake_assert.py LEG CHECK [--deadline S] [--arg K=V ...]

    LEG   telegram | discord
    CHECK one of the registered checks below
    --arg passed to the check as strings (see each check's REQUIRED/optional)

Each check polls its fake's control plane (loopback publishes) until its
condition holds or the deadline expires, then prints ONE evidence JSON line
({"ok": ..., "check": ..., ...observations}) and exits 0 (hold) or 1
(unmet). The fakes log at request arrival; the deadline only covers the
adapter's poll/attempt round-trip.

Log entry shapes (the fakes' own records):
    telegram  GET /__control/log?method=M   -> {"entries": [{seq, method,
                payload, status, responded}]}
    discord   GET /control/log?kind=K&route=R&type=T -> {"entries": [...]}
                plus GET /control/state (readiness, message_count, ...).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request

TIMEOUT = 10  # per-HTTP-call bound, not the condition deadline


def _get(base: str, path: str) -> object:
    with urllib.request.urlopen(base + path, timeout=TIMEOUT) as response:
        return json.loads(response.read().decode())


def _tg_log(base: str, method: str) -> list[dict]:
    data = _get(base, f"/__control/log?method={method}")
    return list(data.get("entries", []))


def _dc_log(base: str, **params: str) -> list[dict]:
    query = urllib.parse.urlencode(params)
    data = _get(base, f"/control/log?{query}")
    return list(data.get("entries", []))


def _dc_state(base: str) -> dict:
    return dict(_get(base, "/control/state"))


def _tg_state(base: str) -> dict:
    return dict(_get(base, "/__control/state"))


CHECKS: dict[str, object] = {}


def check(name: str):
    def register(fn):
        CHECKS[name] = fn
        return fn

    return register


# ---------------------------------------------------------------------------
# telegram checks (Bot API wire log)
# ---------------------------------------------------------------------------


def _payload_is(entry: dict, key: str, value: str) -> bool:
    return entry.get("payload", {}).get(key) == value


@check("tg-startup")
def tg_startup(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """The adapter's startup shape on the wire: getMe, getWebhookInfo,
    getUpdates — all answered 200, and the first poll is the startup short
    poll (timeout=1) carrying the adapter's exact allowed_updates."""
    allowed = ["message", "edited_message", "message_reaction"]
    while True:
        entries = _tg_log(base, "getupdates")
        head = _tg_log(base, "getme") + _tg_log(base, "getwebhookinfo")
        seq = sorted(head + entries, key=lambda entry: entry["seq"])[:3]
        # aiogram serializes allowed_updates as a JSON string without spaces;
        # compare the parsed shape, never the exact spacing
        first_poll = entries[0] if entries else None
        try:
            first_allowed = json.loads(
                first_poll["payload"]["allowed_updates"]
            ) if first_poll else None
        except (KeyError, ValueError):
            first_allowed = None
        ok = (
            [entry["method"] for entry in seq]
            == ["getme", "getwebhookinfo", "getupdates"]
            and all(entry["status"] == 200 for entry in seq)
            and first_poll is not None
            and first_poll["payload"].get("timeout") == "1"
            and first_allowed == allowed
        )
        if ok or time.monotonic() >= deadline:
            return ok, {"startup_order": [entry["method"] for entry in seq],
                        "statuses": [entry["status"] for entry in seq],
                        "first_poll": entries[0]["payload"] if entries else None}
        time.sleep(0.5)


@check("tg-typing")
def tg_typing(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """Exactly one sendChatAction attempt: answered 200, the right action,
    the right chat, the right topic thread."""
    while True:
        entries = _tg_log(base, "sendchataction")
        entry = entries[0] if entries else None
        ok = (
            len(entries) == 1
            and entry["status"] == 200
            and _payload_is(entry, "action", "typing")
            and _payload_is(entry, "chat_id", args["chat"])
            and _payload_is(entry, "message_thread_id", args["topic"])
        )
        if ok or time.monotonic() >= deadline:
            return ok, {"entries": entries}
        time.sleep(0.5)


@check("tg-reaction")
def tg_reaction(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """Exactly one setMessageReaction attempt: answered 200, the right chat
    and native message, the emoji travelling as Telegram's JSON shape."""
    wanted = json.dumps([{"type": "emoji", "emoji": args["emoji"]}])
    while True:
        entries = _tg_log(base, "setmessagereaction")
        entry = entries[0] if entries else None
        ok = (
            len(entries) == 1
            and entry["status"] == 200
            and _payload_is(entry, "chat_id", args["chat"])
            and _payload_is(entry, "message_id", args["message_id"])
            and entry.get("payload", {}).get("reaction") == wanted
        )
        if ok or time.monotonic() >= deadline:
            return ok, {"entries": entries}
        time.sleep(0.5)


@check("tg-edit-confirm")
def tg_edit_confirm(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """The queued edited_message update was consumed: a getUpdates poll
    carries offset = update_id + 1 — under Telegram's confirm contract that
    poll is the wire proof the edit completed (the offset only advances
    after admission returned) — and the queued update is gone."""
    confirm = str(int(args["update_id"]) + 1)
    while True:
        entries = _tg_log(base, "getupdates")
        confirming = [
            entry
            for entry in entries
            if entry.get("payload", {}).get("offset") == confirm
        ]
        queued = int(_tg_state(base).get("queued_updates", -1))
        ok = bool(confirming) and queued == 0
        if ok or time.monotonic() >= deadline:
            if confirming:
                entry = confirming[0]
                ok = ok and (
                    entry["payload"].get("timeout") == "20"
                    and json.loads(entry["payload"]["allowed_updates"])
                    == ["message", "edited_message", "message_reaction"]
                )
            return (
                ok,
                {"confirming_offset": confirm,
                 "confirming_entries": confirming,
                 "queued_updates": queued},
            )
        time.sleep(0.5)


@check("tg-degraded-reply")
def tg_degraded_reply(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """The deleted reply target: attempt one pins the native reply target
    (reply_parameters with chat + message id) and is refused 400; attempt
    two re-sends without reply parameters, carrying the budgeted fallback
    inline in the text, and is answered 200."""
    reply_parameters = {
        "chat_id": int(args["chat"]),
        "message_id": int(args["target"]),
    }
    degraded_text = f"[replying to: {args['fallback']}] {args['text']}"

    def _sent_reply_parameters(entry: dict):
        # The wire carries reply_parameters as a JSON string whose key order
        # is the adapter's serialization choice, not part of the contract:
        # compare parsed objects.
        raw = entry.get("payload", {}).get("reply_parameters")
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except ValueError:
                return raw
        return raw

    while True:
        entries = _tg_log(base, "sendmessage")
        native, degraded = (entries + [None, None])[:2]
        ok = (
            len(entries) == 2
            and native is not None
            and _sent_reply_parameters(native) == reply_parameters
            and native["status"] == 400
            and native.get("payload", {}).get("message_thread_id") == args["topic"]
            and degraded is not None
            and "reply_parameters" not in degraded.get("payload", {})
            and degraded["status"] == 200
            and degraded.get("payload", {}).get("text") == degraded_text
            and degraded.get("payload", {}).get("message_thread_id") == args["topic"]
        )
        if ok or time.monotonic() >= deadline:
            return ok, {"entries": entries, "expected_degraded_text": degraded_text}
        time.sleep(0.5)


@check("tg-flood-429")
def tg_flood(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """The 429 hit the wire exactly once: one sendChatAction attempt
    answered 429 — the retry stays with core, so no second wire attempt."""
    while True:
        entries = _tg_log(base, "sendchataction")
        ok = len(entries) == 1 and entries[0]["status"] == 429
        if ok or time.monotonic() >= deadline:
            return ok, {"entries": entries}
        time.sleep(0.5)


@check("tg-send-timeout")
def tg_send_timeout(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """The stalled send left exactly ONE attempt on the wire and it was
    never answered (responded stays false while the fake holds the
    connection): acceptance is unknown, the body and chat are the pinned
    ones. The hold must outlast this check (the scenario scripts seconds=30
    against the adapter's 8s send timeout and this 10s deadline)."""
    deadline = min(deadline, time.monotonic() + 10)
    while True:
        entries = _tg_log(base, "sendmessage")
        entry = entries[0] if entries else None
        ok = (
            len(entries) == 1
            and entry is not None
            and entry.get("responded") is False
            and entry.get("payload", {}).get("text") == args["text"]
            and entry.get("payload", {}).get("chat_id") == args["chat"]
        )
        if ok or time.monotonic() >= deadline:
            return ok, {"entries": entries}
        time.sleep(0.5)


# ---------------------------------------------------------------------------
# discord checks (REST + dispatch + state)
# ---------------------------------------------------------------------------


@check("dc-rest")
def dc_rest(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """One recorded REST route answered exactly as pinned: method, decoded
    path (the fake records the full /api/v10 path) and status."""
    params = {"kind": "rest", "route": args["route"]}
    while True:
        entries = _dc_log(base, **params)
        matched = [
            entry
            for entry in entries
            if entry.get("method") == args["method"]
            and entry.get("status") == int(args["status"])
            and entry.get("path") == args["path"]
        ]
        ok = len(matched) == 1
        if ok or time.monotonic() >= deadline:
            return ok, {"matched": matched, "route_entries": entries}
        time.sleep(0.5)


@check("dc-reaction")
def dc_reaction(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """The reactions on the wire: the custom emoji travels as Discord's
    name:id REST form (never the raw <:name:id> mention) on the pinned
    message, the unicode form rides the same route, and the fake echoes
    MESSAGE_REACTION_ADD with the split emoji payload."""
    custom = args["custom_rest"]  # "name:id"
    path = (
        f"/api/v10/channels/{args['channel']}/messages/{args['message_id']}"
        f"/reactions/{custom}/@me"
    )
    name, emoji_id = custom.split(":")
    while True:
        adds = _dc_log(base, kind="rest", route="add_reaction")
        custom_entry = next(
            (entry for entry in adds if entry.get("emoji") == custom), None
        )
        unicode_entry = next(
            (entry for entry in adds if entry.get("emoji") == args["unicode"]), None
        )
        echoes = _dc_log(base, kind="dispatch", type="MESSAGE_REACTION_ADD")
        echo = next(
            (
                entry
                for entry in echoes
                if entry.get("d", {}).get("emoji", {}).get("name") == name
            ),
            None,
        )
        ok = (
            custom_entry is not None
            and custom_entry["status"] == 204
            and custom_entry["path"] == path
            and unicode_entry is not None
            and unicode_entry["status"] == 204
            and echo is not None
            and echo["d"].get("emoji")
            == {"id": emoji_id, "name": name, "animated": False}
            and echo["d"].get("message_id") == args["message_id"]
        )
        if ok or time.monotonic() >= deadline:
            return (
                ok,
                {"custom": custom_entry, "unicode": unicode_entry, "echo": echo,
                 "expected_path": path},
            )
        time.sleep(0.5)


@check("dc-edit")
def dc_edit(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """Native edit, both halves: the relay's own edit lands as a PATCH on
    the pinned message (200, new content in the body) and Discord's echo
    MESSAGE_UPDATE carries that content; the human's edit arrives as a
    MESSAGE_UPDATE dispatch for the human message with the edited content."""
    while True:
        patches = _dc_log(base, kind="rest", route="edit_message")
        patch = next(
            (
                entry
                for entry in patches
                if entry.get("body", {}).get("content") == args["edited_text"]
                and entry.get("status") == 200
            ),
            None,
        )
        updates = _dc_log(base, kind="dispatch", type="MESSAGE_UPDATE")
        own_echo = next(
            (
                entry
                for entry in updates
                if entry.get("d", {}).get("id") == args["relay_message_id"]
                and entry.get("d", {}).get("content") == args["edited_text"]
            ),
            None,
        )
        human_echo = next(
            (
                entry
                for entry in updates
                if entry.get("d", {}).get("id") == args["human_message_id"]
                and entry.get("d", {}).get("content") == args["human_text"]
            ),
            None,
        )
        ok = patch is not None and own_echo is not None and human_echo is not None
        if ok or time.monotonic() >= deadline:
            return (
                ok,
                {"patch": patch, "own_echo": own_echo, "human_echo": human_echo},
            )
        time.sleep(0.5)


@check("dc-delete")
def dc_delete(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """Native delete, both halves: the relay's own delete lands as DELETE on
    the pinned message (204) and Discord's echo MESSAGE_DELETE names it; the
    foreign delete arrives as a MESSAGE_DELETE dispatch for the foreign
    message."""
    path = f"/api/v10/channels/{args['channel']}/messages/{args['relay_message_id']}"
    while True:
        deletes = _dc_log(base, kind="rest", route="delete_message")
        rest_delete = next(
            (
                entry
                for entry in deletes
                if entry.get("status") == 204 and entry.get("path") == path
            ),
            None,
        )
        dispatches = _dc_log(base, kind="dispatch", type="MESSAGE_DELETE")
        own_echo = next(
            (
                entry
                for entry in dispatches
                if entry.get("d", {}).get("id") == args["relay_message_id"]
            ),
            None,
        )
        foreign_echo = next(
            (
                entry
                for entry in dispatches
                if entry.get("d", {}).get("id") == args["foreign_message_id"]
            ),
            None,
        )
        ok = (
            rest_delete is not None
            and own_echo is not None
            and foreign_echo is not None
        )
        if ok or time.monotonic() >= deadline:
            return (
                ok,
                {"rest_delete": rest_delete, "own_echo": own_echo,
                 "foreign_echo": foreign_echo, "expected_path": path},
            )
        time.sleep(0.5)


@check("dc-nonce-replay")
def dc_nonce_replay(base: str, deadline: float, args: dict) -> tuple[bool, dict]:
    """The nonce replay through the fake's enforce_nonce dedupe: two sends
    under one nonce — the first stored, the second deduped onto the SAME
    native id — while a changed body under the same event mints a fresh
    message. Three nonce-carrying attempts, two stored messages."""
    while True:
        entries = [
            entry
            for entry in _dc_log(base, kind="rest", route="create_message")
            if entry.get("body", {}).get("nonce")
        ]
        state = _dc_state(base)
        ok = (
            len(entries) == 3
            and entries[0].get("deduped") is False
            and entries[1].get("deduped") is True
            and entries[2].get("deduped") is False
            and entries[0].get("message_id")
            and entries[0].get("message_id") == entries[1].get("message_id")
            and entries[2].get("message_id")
            and entries[2].get("message_id") != entries[0].get("message_id")
            and state.get("message_count") == 2
        )
        if ok or time.monotonic() >= deadline:
            return ok, {"nonce_entries": entries, "message_count": state.get("message_count")}
        time.sleep(0.5)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("leg", choices=("telegram", "discord"))
    parser.add_argument("check", choices=sorted(CHECKS))
    parser.add_argument("--deadline", type=float, default=20.0)
    parser.add_argument(
        "--arg",
        action="append",
        default=[],
        metavar="K=V",
        help="check argument (repeatable)",
    )
    ns = parser.parse_args()
    base = (
        # telegram-fake publishes host 18085; discord-fake owns host 18080.
        "http://127.0.0.1:18085"
        if ns.leg == "telegram"
        else "http://127.0.0.1:18082"
    )
    # The caller (scenarios/lib/fake_legs.sh fake_assert) exports the leg's
    # base URL contract; honor the environment override if set.
    base = os.environ.get(
        "TELEGRAM_FAKE_URL" if ns.leg == "telegram" else "DISCORD_FAKE_CONTROL_URL",
        base,
    ).rstrip("/")
    args = {}
    for pair in ns.arg:
        key, _, value = pair.partition("=")
        args[key] = value
    fn = CHECKS[ns.check]
    ok, evidence = fn(base, time.monotonic() + ns.deadline, args)
    print(json.dumps({"ok": ok, "check": ns.check, "leg": ns.leg, **evidence}, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
