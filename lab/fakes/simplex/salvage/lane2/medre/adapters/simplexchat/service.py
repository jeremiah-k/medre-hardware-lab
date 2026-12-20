"""Scriptable fake SimpleX CLI: the subprocess the adapter spawns and drives.

Every element of the surface is derived from the adapter at the held
six-sibling head ``c4c78e0bad75846965d0480c6a72e1b3a9d3f2a6`` (branch
``integration/qual-0.3.11`` of ``jeremiah-k/medre-adapter-simplexchat``):

- spawn: ``sys.executable -m medre.adapters.simplexchat.worker`` with
  stdin/stdout pipes, stderr devnull, a 4 MiB stream-reader limit
  (``READER_LIMIT``), ``start_new_session``, an environment copy plus
  optional ``XDG_CACHE_HOME``/``SIMPLEX_LIBS_DIR``, and the profile-lease
  guard fd passed through (session.py:62-80).
- startup line: the owner writes one JSON line,
  ``{**asdict(config), "create_name": <name|null>}``, inside the startup
  timeout and waits for ``SXRPC {"kind":"ready","user_id":<id|null>}``;
  a ``user_id`` differing from the configured one fails the session
  (session.py:100-113).  The real worker emits ``ready`` only after
  native initialization (worker.py:356-370); the fake emits it first.
- command lines: ``{"op": <str>, "id": <uuid4 hex>, "args": {...}}`` +
  newline (session.py:224-229).  ``close`` is written by ``stop()`` and
  is answered with EOF, never a reply (session.py:315, worker.py:400-402).
- reply lines: ``"SXRPC " + compact JSON`` (worker.py:339-340); kinds
  ``ready``/``wake``/``result`` (session.py:155-179).  A ``result``
  carries ``result`` (payload) or ``error`` (any value rejects the call,
  session.py:162-165); a result with neither fails the call recoverably
  (session.py:168-177).
- operations (worker.py:400-500): ``start``, ``history``, ``events``,
  ``connection_status``, ``quote_target``, ``item_versions``, ``send``,
  ``groups``, ``new_group``, ``accept_group``, ``contacts``, ``join``,
  ``create_address``, ``create_group_link``; unknown operations are
  rejected (worker.py:501-502).  ``history`` answers
  ``{"chatInfo": ..., "chatItems": [...]}`` plus the typed
  ``"anchor": "missing"`` outcome that carries the newest page
  (worker.py:187-232, adapter.py:834-880); ``item_versions`` answers
  ``{"outcome": "verified"|"absent"|"unverified", "version": <row?>}``
  (worker.py:88-184, adapter.py:1049-1103).

Scripting: a control document (JSON) lists ordered rules; each matches
``op`` (optionally the nth occurrence, optionally an exact ``args``
subset) and carries exactly one action — a ``reply`` (expanded per
operation), ``records`` (event/history row templates), or a ``fault``.
The document is re-read whenever its file changes, so a driver can
script phases by rewriting it between observable state changes; one-shot
rules are consumed in document order within one ruleset generation.
Faults: ``oversized`` (one result frame past ``READER_LIMIT``, drained
across overruns while the session survives, session.py:126-140),
``corrupt_line`` (an SXRPC line with invalid JSON: one recoverably lost
call, session.py:146-154), ``omit_payload`` (session.py:168-177),
``error`` (session.py:162-165), ``hang`` (no reply: the command deadline
decides, session.py:220-248), ``fatal`` (worker death, session.py:178-179,
worker.py:520).

Every operation and reply is appended to a JSONL log with monotonic
sequence numbers and no wall-clock stamps.  No ports, no sleeps, no
network: the loop runs over any async readline/emit pair, so the fake
runs as the spawned child (``worker.py``) and in-process under test.

Honesty boundary: this fake proves what the adapter sends and how it
branches.  It never proves the real SimpleX client accepts the same
traffic; live acceptance stays a separate, explicitly-labelled activity.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

SXRPC_PREFIX = b"SXRPC "

#: The session reader's line limit (session.py:71 at the held head).
READER_LIMIT = 4 * 1024 * 1024

#: Oversized-fault pad: pushes the single frame past twice the reader
#: limit, so the owner's reader drains it across multiple overruns the
#: same way the adapter's own oversized containment test does
#: (tests/test_session.py:91-120 at the held head).
OVERSIZED_PAD_BYTES = 9 * 1024 * 1024

#: Fixed native stamps: the fake never reads the wall clock.  The stamps
#: parse through the codec's ISO-8601 gate (codec.py:33-46).
FIXED_TS = "2026-10-18T00:00:00+00:00"

#: Operations the real worker implements (worker.py:400-500 at the held
#: head).  ``close`` never produces a reply.
OPERATIONS = (
    "start",
    "history",
    "events",
    "connection_status",
    "quote_target",
    "item_versions",
    "send",
    "groups",
    "new_group",
    "accept_group",
    "contacts",
    "join",
    "create_address",
    "create_group_link",
)

FAULTS = ("oversized", "corrupt_line", "omit_payload", "error", "hang", "fatal")

ROW_KINDS = ("created", "edited", "deleted")

ENV_CONTROL = "MEDRE_SIMPLEX_FAKE_CONTROL"
ENV_LOG = "MEDRE_SIMPLEX_FAKE_LOG"


class ControlError(ValueError):
    """The control document is invalid; the fake refuses to start."""


def parse_control(document: Any) -> dict[str, Any]:
    """Validate one control document, returning it in canonical shape."""
    if isinstance(document, (str, Path)):
        text = Path(document).read_text(encoding="utf-8")
        try:
            document = json.loads(text)
        except ValueError as exc:
            raise ControlError(f"control file is not valid JSON: {exc}") from None
    if not isinstance(document, dict):
        raise ControlError("control document must be a JSON object")
    user_id = document.get("user_id")
    if user_id is not None and (type(user_id) is not int or user_id <= 0):
        raise ControlError("user_id must be a positive integer")
    rules = document.get("rules", [])
    if not isinstance(rules, list):
        raise ControlError("rules must be a list")
    canonical = {"user_id": user_id, "rules": [_parse_rule(i, r) for i, r in enumerate(rules)]}
    unknown = set(document) - {"user_id", "rules"}
    if unknown:
        raise ControlError(f"unknown control keys: {sorted(unknown)}")
    return canonical


def _parse_rule(index: int, rule: Any) -> dict[str, Any]:
    if not isinstance(rule, dict):
        raise ControlError(f"rule {index} must be an object")
    op = rule.get("op")
    if op not in OPERATIONS:
        raise ControlError(f"rule {index}: op must be one of {sorted(OPERATIONS)}")
    nth = rule.get("nth")
    if nth is not None and (type(nth) is not int or nth < 1):
        raise ControlError(f"rule {index}: nth must be a positive integer")
    args = rule.get("args", {})
    if not isinstance(args, dict):
        raise ControlError(f"rule {index}: args must be an object")
    actions = [key for key in ("reply", "records", "fault") if key in rule]
    if len(actions) != 1:
        raise ControlError(f"rule {index}: exactly one of reply, records, fault is required")
    action, value = actions[0], rule[actions[0]]
    if action == "fault":
        if value not in FAULTS:
            raise ControlError(f"rule {index}: fault must be one of {list(FAULTS)}")
    elif action == "records":
        if not isinstance(value, list) or not value:
            raise ControlError(f"rule {index}: records must be a non-empty list")
        for row in value:
            _check_row_template(index, row)
    elif op == "history":
        _check_history_reply(index, value)
    elif op == "item_versions":
        _check_item_versions_reply(index, value)
    parsed = {
        "op": op,
        "nth": nth,
        "args": args,
        action: value,
        "repeat": bool(rule.get("repeat", False)),
        "wake": bool(rule.get("wake", False)),
    }
    unknown = set(rule) - {"op", "nth", "args", "reply", "records", "fault", "repeat", "wake"}
    if unknown:
        raise ControlError(f"rule {index}: unknown keys {sorted(unknown)}")
    return parsed


def _check_row_template(index: int, row: Any) -> None:
    if not isinstance(row, dict) or row.get("row") not in ROW_KINDS:
        raise ControlError(f"rule {index}: row kind must be one of {list(ROW_KINDS)}")
    item_id = row.get("item_id")
    if type(item_id) is not int or not 1 <= item_id <= 2**63 - 1:
        raise ControlError(f"rule {index}: item_id must be a positive native id")
    if row["row"] in {"created", "edited"} and (
        not isinstance(row.get("text"), str) or not row["text"]
    ):
        raise ControlError(f"rule {index}: {row['row']} row needs non-empty text")
    if row["row"] == "deleted" and row.get("deleted_type", "deleted") not in {"deleted", "moderated"}:
        raise ControlError(f"rule {index}: deleted_type must be deleted or moderated")


def _check_history_reply(index: int, reply: Any) -> None:
    if not isinstance(reply, dict):
        raise ControlError(f"rule {index}: history reply must be an object")
    rows = reply.get("rows", [])
    if not isinstance(rows, list):
        raise ControlError(f"rule {index}: history rows must be a list")
    for row in rows:
        _check_row_template(index, row)
    if reply.get("anchor") not in (None, "missing"):
        raise ControlError(f"rule {index}: anchor must be \"missing\" when present")
    unknown = set(reply) - {"rows", "chat_info", "anchor"}
    if unknown:
        raise ControlError(f"rule {index}: unknown history reply keys {sorted(unknown)}")


def _check_item_versions_reply(index: int, reply: Any) -> None:
    if not isinstance(reply, dict):
        raise ControlError(f"rule {index}: item_versions reply must be an object")
    outcome = reply.get("outcome")
    if outcome not in {"verified", "absent", "unverified"}:
        raise ControlError(f"rule {index}: outcome must be verified, absent or unverified")
    if outcome == "verified":
        version = reply.get("version")
        if not isinstance(version, dict) or type(version.get("version_id")) is not int:
            raise ControlError(f"rule {index}: a verified outcome carries a version template")
        _check_version_template(index, version)
    unknown = set(reply) - {"outcome", "version"}
    if unknown:
        raise ControlError(f"rule {index}: unknown item_versions reply keys {sorted(unknown)}")


def _check_version_template(index: int, version: Any) -> None:
    if not 1 <= version["version_id"] <= 2**63 - 1:
        raise ControlError(f"rule {index}: version_id must fit the native int64 range")
    if not isinstance(version.get("text"), str) or not version["text"]:
        raise ControlError(f"rule {index}: version text must be non-empty")
    unknown = set(version) - {"version_id", "text", "ts"}
    if unknown:
        raise ControlError(f"rule {index}: unknown version keys {sorted(unknown)}")


def chat_info_for(chat_type: str, chat_id: int) -> dict[str, Any]:
    """Build the conversation info the adapter validates against.

    ``group`` rows need an active ordinary membership (adapter.py:803-832);
    ``direct`` rows need an active contact.  Both pass ``chat_channel``
    (codec.py:73-87) for the configured ``group:<id>``/``contact:<id>``.
    """
    if chat_type == "group":
        return {
            "type": "group",
            "groupInfo": {
                "groupId": chat_id,
                "membership": {"memberStatus": "connected", "memberId": "local-member"},
            },
            "groupChatScope": {"type": "main"},
        }
    return {
        "type": "direct",
        "contact": {"contactId": chat_id, "contactStatus": "active", "localDisplayName": "Alice"},
    }


def expand_row(template: dict[str, Any], *, chat_kind: str = "group") -> dict[str, Any]:
    """Expand one row template into the native chat item the codec reads.

    Shapes mirror the pinned SDK 7.1.3 post-state vocabulary the adapter
    decodes: ``rcvMsgContent`` text rows with ``itemEdited`` booleans and
    ``itemDeleted`` markers carrying ``deletedTs`` (codec.py:97-158,
    196-255); received directions carry the group-member gates
    (codec.py:256-283).
    """
    kind = template["row"]
    meta: dict[str, Any] = {
        "itemId": template["item_id"],
        "itemTs": template.get("ts", FIXED_TS),
        "itemEdited": False,
        "itemLive": False,
    }
    if kind == "edited":
        meta["itemEdited"] = True
        meta["updatedAt"] = template.get("updated_at", FIXED_TS)
    elif kind == "deleted":
        meta["itemDeleted"] = {
            "type": template.get("deleted_type", "deleted"),
            "deletedTs": template.get("deleted_ts", FIXED_TS),
        }
        meta["updatedAt"] = template.get("updated_at", FIXED_TS)
    text = template.get("text") if kind != "deleted" else template.get("text", "original body")
    if chat_kind == "group":
        chat_dir = {
            "type": "groupRcv",
            "groupMember": {
                "groupMemberId": 2,
                "localDisplayName": "Alice",
                "memberProfile": {"displayName": "Alice", "fullName": "Alice"},
                "memberId": "alice-member",
                "memberRole": "member",
                "blockedByAdmin": False,
                "memberSettings": {"showMessages": True},
            },
        }
    else:
        chat_dir = {"type": "directRcv"}
    return {
        "meta": meta,
        "chatDir": chat_dir,
        "content": {"type": "rcvMsgContent", "msgContent": {"type": "text", "text": text}},
    }


def expand_version(template: dict[str, Any]) -> dict[str, Any]:
    """Expand one ``chat_item_versions`` row (worker.py:164-184).

    The adapter resolves the newest row's ``chatItemVersionId``,
    ``msgContent`` and ``itemVersionTs`` and gates the body shape
    (adapter.py:1078-1102); these are the fields that matter.
    """
    ts = template.get("ts", FIXED_TS)
    return {
        "chatItemVersionId": template["version_id"],
        "msgContent": {"type": "text", "text": template["text"]},
        "itemVersionTs": ts,
    }


class FakeSimplexCli:
    """The fake CLI protocol loop over one async readline/emit pair."""

    def __init__(
        self,
        control: dict[str, Any] | str | Path | None = None,
        *,
        log_path: str | Path | None = None,
        log_sink: Any = None,
        control_source: str | Path | None = None,
    ) -> None:
        self.log_path = log_path
        self.log_sink = log_sink
        self.entries: list[dict[str, Any]] = []
        self._seq = 0
        self._log_file = None
        self._control_file: Path | None = (
            Path(control_source) if control_source is not None else None
        )
        self._control_stamp: tuple[int, int] | None = None
        self.control = self._load_control(control)
        self.occurrences: dict[str, int] = {}
        self._send_id = 0

    # ------------------------------------------------------------- control

    def _load_control(self, source: Any) -> dict[str, Any]:
        try:
            control = parse_control(source)
        except ControlError as exc:
            self._log("control_error", detail=str(exc))
            raise
        if self._control_file is not None and self._control_file.is_file():
            info = self._control_file.stat()
            self._control_stamp = (info.st_mtime_ns, info.st_size)
        return control

    def _maybe_reload(self) -> None:
        """Re-read the control document when its file changed on disk."""
        if self._control_file is None or not self._control_file.is_file():
            return
        info = self._control_file.stat()
        stamp = (info.st_mtime_ns, info.st_size)
        if stamp == self._control_stamp:
            return
        self._control_stamp = stamp
        self.control = self._load_control(self._control_file)
        self._log("control_reload", rules=len(self.control["rules"]))

    # ----------------------------------------------------------------- log

    def _log(self, event: str, **detail: Any) -> None:
        self._seq += 1
        entry = {"seq": self._seq, "event": event, **detail}
        self.entries.append(entry)
        line = json.dumps(entry, separators=(",", ":")) + "\n"
        if self.log_sink is not None:
            self.log_sink.write(line)
        if self.log_path is not None:
            if self._log_file is None:
                self._log_file = open(self.log_path, "a", encoding="utf-8")
            self._log_file.write(line)
            self._log_file.flush()

    # ------------------------------------------------------------ protocol

    async def serve(
        self,
        readline: Callable[[], Any],
        emit: Callable[[bytes], None],
    ) -> None:
        """Serve one session: startup handshake, then the command loop.

        ``readline`` returns one command line without its newline, ``b""``
        on EOF; ``emit`` writes one framed output.  The owner writes the
        settings line first and every later line is one command; replies
        go out ``SXRPC``-prefixed and compact.
        """
        self._log(
            "startup",
            control_digest=self._digest_source(),
        )
        settings: dict[str, Any] = {}
        try:
            line = await readline()
            if line:
                settings = json.loads(line)
            self._log(
                "config",
                user_id=settings.get("user_id"),
                adapter_id=settings.get("adapter_id"),
                create_name=settings.get("create_name"),
                chats=list(settings.get("chats") or ()),
            )
        except (ValueError, OSError):
            self._log("config", malformed=True)
        user_id = self.control.get("user_id")
        if user_id is None:
            user_id = settings.get("user_id") if type(settings.get("user_id")) is int else None
        self._emit_frame(emit, {"kind": "ready", "user_id": user_id})
        while True:
            try:
                raw = await readline()
            except OSError:
                raw = b""
            if not raw:
                self._log("eof")
                break
            try:
                command = json.loads(raw)
                op, call_id = command["op"], command["id"]
                args = command.get("args", {})
            except (ValueError, KeyError, TypeError):
                self._log("command", malformed=True)
                continue
            if op == "close":
                # The real worker answers close with EOF, not a reply
                # (worker.py:400-402 at the held head).
                self._log("close", id=call_id)
                break
            self.occurrences[op] = self.occurrences.get(op, 0) + 1
            self._log("command", op=op, id=call_id, args=args, nth=self.occurrences[op])
            self._maybe_reload()
            self._dispatch(emit, op, call_id, args, self.occurrences[op])
        self._log("exit")
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None

    # ------------------------------------------------------------ dispatch

    def _resolve(self, op: str, occurrence: int, args: dict[str, Any]) -> dict[str, Any] | None:
        for index, rule in enumerate(list(self.control["rules"])):
            if rule["op"] != op:
                continue
            if rule["nth"] is not None and rule["nth"] != occurrence:
                continue
            if any(args.get(key) != value for key, value in rule["args"].items()):
                continue
            if not rule["repeat"]:
                self.control["rules"].pop(index)
            self._log("rule_matched", op=op, nth=occurrence, index=index)
            return rule
        return None

    def _dispatch(
        self,
        emit: Callable[[bytes], None],
        op: str,
        call_id: str,
        args: dict[str, Any],
        occurrence: int,
    ) -> None:
        rule = self._resolve(op, occurrence, args)
        if rule is None:
            payload = self._default_reply(op, args)
            self._log("reply", id=call_id, shape="default", op=op, **self._summarize(op, payload))
            self._send_result(emit, call_id, payload)
            return
        if rule.get("wake"):
            self._emit_frame(emit, {"kind": "wake"})
        fault = rule.get("fault")
        if fault == "oversized":
            self._send_oversized(emit, call_id, rule)
        elif fault == "corrupt_line":
            self._log("reply", id=call_id, shape="fault:corrupt_line")
            emit(SXRPC_PREFIX + b'{"kind":"result","id":"' + call_id.encode() + b'","res\n')
        elif fault == "omit_payload":
            self._log("reply", id=call_id, shape="fault:omit_payload")
            self._emit_frame(emit, {"kind": "result", "id": call_id})
        elif fault == "error":
            self._log("reply", id=call_id, shape="fault:error")
            self._emit_frame(emit, {"kind": "result", "id": call_id, "error": "native_command_failed"})
        elif fault == "hang":
            self._log("reply", id=call_id, shape="fault:hang")
        elif fault == "fatal":
            self._log("reply", id=call_id, shape="fault:fatal")
            self._emit_frame(emit, {"kind": "fatal", "error": "scripted_fatal"})
        elif "records" in rule:
            chat_type = args.get("chat_type", "group")
            info = chat_info_for(chat_type, args.get("chat_id", 1))
            records = [{"chatInfo": info, "chatItem": expand_row(row, chat_kind=chat_type)} for row in rule["records"]]
            self._log(
                "reply",
                id=call_id,
                shape="records",
                items=[r["chatItem"]["meta"]["itemId"] for r in records],
            )
            self._send_result(emit, call_id, records)
        else:
            payload = self._expand_reply(rule, args)
            self._log("reply", id=call_id, shape="scripted", op=op, **self._summarize(op, payload))
            self._send_result(emit, call_id, payload)

    def _summarize(self, op: str, payload: Any) -> dict[str, Any]:
        if op == "history":
            return {"anchor": payload.get("anchor", "present") if isinstance(payload, dict) else "?",
                    "items": [row["meta"]["itemId"] for row in payload.get("chatItems", [])]}
        if op == "item_versions" and isinstance(payload, dict):
            return {"outcome": payload.get("outcome")}
        return {}

    def _expand_reply(self, rule: dict[str, Any], args: dict[str, Any]) -> Any:
        reply = rule["reply"]
        if rule["op"] == "history":
            info = reply.get("chat_info") or chat_info_for(
                args.get("chat_type", "group"), args.get("chat_id", 1)
            )
            rows = [expand_row(row, chat_kind=args.get("chat_type", "group")) for row in reply.get("rows", [])]
            payload: dict[str, Any] = {"chatInfo": info, "chatItems": rows}
            if reply.get("anchor") == "missing":
                # The typed missing-anchor outcome carries the newest page
                # (worker.py:214-232); the caller rewalks from it
                # (adapter.py:834-880, adapter.py:716-757).
                payload["anchor"] = "missing"
            return payload
        if rule["op"] == "item_versions":
            payload = {"outcome": reply["outcome"]}
            if reply["outcome"] == "verified":
                payload["version"] = expand_version(reply["version"])
            return payload
        return reply

    def _default_reply(self, op: str, args: dict[str, Any]) -> Any:
        """Unscripted defaults keep every scripted scenario explicit.

        Shapes are the ones the adapter reads: startup truthy (worker.py:403-408),
        an empty history page (adapter.py:856-878), an empty event batch
        (adapter.py:1123-1129), an ``unverified`` lookup that keeps edits
        retryable (adapter.py:1071-1077), quote targets unavailable
        (worker.py:43-85), a faithful single-record send (adapter.py:1278-1307),
        and empty link/roster surfaces.
        """
        if op == "start":
            return True
        if op == "history":
            return {"chatInfo": chat_info_for(args.get("chat_type", "group"), args.get("chat_id", 1)), "chatItems": []}
        if op == "events":
            return []
        if op == "item_versions":
            return {"outcome": "unverified"}
        if op == "quote_target":
            return False
        if op == "connection_status":
            return False
        if op in {"groups", "contacts"}:
            return []
        if op == "send":
            self._send_id += 1
            item_id = 1000 + self._send_id
            kind = args.get("chat_type", "group")
            return [
                {
                    "chatInfo": chat_info_for(kind, args.get("chat_id", 1)),
                    "chatItem": {
                        "meta": {"itemId": item_id, "itemTs": FIXED_TS},
                        "chatDir": {"type": "groupSnd" if kind == "group" else "directSnd"},
                        "content": {
                            "type": "sndMsgContent",
                            "msgContent": {"type": "text", "text": args.get("text", "")},
                        },
                    },
                }
            ]
        if op == "create_address":
            return {"created": False, "link": "https://fake.invalid/address"}
        if op == "create_group_link":
            return {"created": False, "link": "https://fake.invalid/link"}
        if op == "new_group":
            return {"groupId": 1, "localDisplayName": args.get("name", "group"), "membership": {"memberStatus": "creator"}}
        if op == "accept_group" or op == "join":
            return True
        return {}

    # -------------------------------------------------------------- frames

    def _emit_frame(self, emit: Callable[[bytes], None], message: dict[str, Any]) -> None:
        if message.get("kind") == "wake":
            self._log("wake")
        emit(SXRPC_PREFIX + json.dumps(message, separators=(",", ":")).encode() + b"\n")

    def _send_result(self, emit: Callable[[bytes], None], call_id: str, payload: Any) -> None:
        self._emit_frame(emit, {"kind": "result", "id": call_id, "result": payload})

    def _send_oversized(self, emit: Callable[[bytes], None], call_id: str, rule: dict[str, Any]) -> None:
        """Emit one result frame longer than the session reader's limit.

        The declared payload is a verified item-versions answer padded
        past twice the reader limit with a trailing newline, so the
        owner's reader drains across overruns, fails the in-flight call
        once with its recoverable unreadable error, and keeps the session
        (session.py:126-140, 191-204).
        """
        version = expand_version(rule.get("version") or {"version_id": 5, "text": "body"})
        declared = {"outcome": "verified", "version": version}
        frame = {
            "kind": "result",
            "id": call_id,
            "result": {**declared, "pad": "x" * OVERSIZED_PAD_BYTES},
        }
        text = SXRPC_PREFIX + json.dumps(frame, separators=(",", ":")).encode() + b"\n"
        self._log("reply", id=call_id, shape="fault:oversized", size=len(text), declared=declared)
        emit(text)

    @staticmethod
    def _digest_source() -> str | None:
        path = os.environ.get(ENV_CONTROL)
        if path and Path(path).is_file():
            return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]
        return None
