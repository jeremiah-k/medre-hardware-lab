"""Scriptable fake SimpleX CLI for the hardware lab.

The medre SimpleXChat adapter drives the official native client through a
subprocess it spawns and speaks to over pipes.  This module reimplements
that subprocess surface so the lab can qualify the adapter's behaviours
without the pinned ``simplex-chat`` SDK or any native SimpleX libraries.

Every element of the surface is derived from the adapter at the held
six-sibling head ``c4c78e0bad75846965d0480c6a72e1b3a9d3f2a6`` (branch
``integration/qual-0.3.11`` of ``jeremiah-k/medre-adapter-simplexchat``):

- spawn: ``sys.executable -m medre.adapters.simplexchat.worker`` with
  stdin/stdout pipes, stderr devnull, a 4 MiB stream-reader limit,
  ``start_new_session``, an environment copy plus optional
  ``XDG_CACHE_HOME``/``SIMPLEX_LIBS_DIR``, and the profile lease guard fd
  passed through (session.py:65-85 at the held head).
- startup line: the owner writes one JSON line,
  ``{**asdict(config), "create_name": <name|null>}``, and waits for
  ``SXRPC {"kind":"ready","user_id":<id>}`` (session.py:92-99,
  worker.py:398).  A ``user_id`` that differs from the configured one
  fails the session start.
- command lines: ``{"op": <str>, "id": <uuid4 hex>, "args": {...}}`` +
  newline (session.py:233-236).
- reply lines: ``"SXRPC " + compact JSON`` (worker.py:287-288); kinds
  ``ready``/``wake``/``result`` (session.py:148-172).  A ``result``
  record carries either ``result`` (payload) or ``error`` (any value
  rejects the call); the ``close`` operation is answered with EOF, never
  a reply (worker.py:436-438).
- operations (worker.py:431-462): ``start``, ``history``, ``events``,
  ``connection_status``, ``quote_target``, ``item_versions``, ``send``,
  ``groups``, ``new_group``, ``accept_group``, ``contacts``, ``join``,
  ``create_address``, ``create_group_link``, plus ``close``.  Unknown
  operations are rejected with the worker's error reply (worker.py:462,
  worker.py:464-465).

Scripting: a control document (JSON file) lists ordered rules, each a
matcher (``op``, optional ``nth`` occurrence, optional exact ``args``
subset) plus exactly one action — a scripted ``reply``/``records``
template, or a fault injection (``oversized``, ``corrupt_line``,
``omit_payload``, ``error``, ``hang``, ``fatal``).  Row and version
templates expand into the exact native row shapes the pinned SDK 7.1.3
client emits, mirroring the adapter's own fixture vocabulary.

Every operation and reply is appended to a queryable JSONL log with
monotonic sequence numbers and no wall-clock stamps.  No ports, no
sleeps, no network: the protocol loop runs over any asyncio
reader/writer pair, so the fake runs standalone (stdio), as the spawned
child (see ``childpkg/``), and in-process (drive it with memory pipes).

Honesty boundary: this fake proves what the adapter sends and how it
branches.  It never proves the real SimpleX client accepts the same
traffic; live acceptance stays a separate, explicitly-labelled activity.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

SXRPC_PREFIX = b"SXRPC "

#: The session reader's line limit (session.py:77 at the held head).
READER_LIMIT = 4 * 1024 * 1024

#: Oversized-fault pad size: more than twice the reader limit, so the
#: session reader drains the frame across multiple overruns exactly as
#: the adapter's own oversized-result containment test does
#: (tests/test_session.py:106-148 at the held head).
OVERSIZED_PAD_BYTES = 9 * 1024 * 1024

#: Operations the real worker implements (worker.py:431-462 at the held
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

#: Fixed native stamps: the fake never reads the wall clock.  These
#: mirror the adapter fixture vocabulary (tests/conftest.py at the held
#: head) and parse through the codec's ISO-8601 gate.
FIXED_TS = "2026-10-18T00:00:00+00:00"

_ROW_KINDS = ("created", "edited", "deleted")

_ENV_CONTROL = "MEDRE_SIMPLEX_FAKE_CONTROL"
_ENV_LOG = "MEDRE_SIMPLEX_FAKE_LOG"
_ENV_ROOT = "MEDRE_SIMPLEX_FAKE_ROOT"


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
    control: dict[str, Any] = {"user_id": document.get("user_id"), "rules": []}
    if control["user_id"] is not None and (
        type(control["user_id"]) is not int or control["user_id"] <= 0
    ):
        raise ControlError("user_id must be a positive integer")
    rules = document.get("rules", [])
    if not isinstance(rules, list):
        raise ControlError("rules must be a list")
    for index, rule in enumerate(rules):
        control["rules"].append(_parse_rule(index, rule))
    unknown = set(document) - {"user_id", "rules"}
    if unknown:
        raise ControlError(f"unknown control keys: {sorted(unknown)}")
    return control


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
        raise ControlError(
            f"rule {index}: exactly one of reply, records, fault is required"
        )
    action = actions[0]
    value = rule[action]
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
        "wake_after": bool(rule.get("wake_after", False)),
    }
    unknown = set(rule) - {
        "op",
        "nth",
        "args",
        "reply",
        "records",
        "fault",
        "repeat",
        "wake_after",
    }
    if unknown:
        raise ControlError(f"rule {index}: unknown keys {sorted(unknown)}")
    return parsed


def _check_row_template(index: int, row: Any) -> None:
    if not isinstance(row, dict) or row.get("row") not in _ROW_KINDS:
        raise ControlError(f"rule {index}: row kind must be one of {list(_ROW_KINDS)}")
    item_id = row.get("item_id")
    if type(item_id) is not int or not 1 <= item_id <= 2**63 - 1:
        raise ControlError(f"rule {index}: item_id must be a positive native id")
    if row.get("row") in {"created", "edited"}:
        text = row.get("text")
        if not isinstance(text, str) or not text:
            raise ControlError(f"rule {index}: {row['row']} row needs non-empty text")
    marker = row.get("deleted_type", "deleted")
    if row.get("row") == "deleted" and marker not in {"deleted", "moderated"}:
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
        raise ControlError(
            f"rule {index}: item_versions outcome must be verified, absent or"
            " unverified"
        )
    version = reply.get("version")
    if outcome == "verified":
        if not isinstance(version, dict) or "version_id" not in version:
            raise ControlError(
                f"rule {index}: a verified outcome carries a version template"
            )
        _check_version_template(index, version)
    unknown = set(reply) - {"outcome", "version"}
    if unknown:
        raise ControlError(
            f"rule {index}: unknown item_versions reply keys {sorted(unknown)}"
        )


def _check_version_template(index: int, version: Any) -> None:
    version_id = version.get("version_id")
    if type(version_id) is not int or not 1 <= version_id <= 2**63 - 1:
        raise ControlError(f"rule {index}: version_id must be a positive native id")
    text = version.get("text")
    if not isinstance(text, str) or not text:
        raise ControlError(f"rule {index}: version text must be non-empty")
    unknown = set(version) - {"version_id", "text", "ts"}
    if unknown:
        raise ControlError(f"rule {index}: unknown version keys {sorted(unknown)}")


def expand_row(template: dict[str, Any], *, chat_kind: str = "group") -> dict[str, Any]:
    """Expand one row template into the full native history/event row.

    Field shapes mirror the pinned SDK 7.1.3 post-state rows exactly as
    the adapter's own fixtures record them (tests/conftest.py at the
    held head): ``rcvMsgContent`` text rows, ``itemEdited`` booleans,
    and ``itemDeleted`` markers with ``deletedTs``.
    """
    kind = template["row"]
    meta: dict[str, Any] = {
        "itemId": template["item_id"],
        "itemTs": template.get("ts", FIXED_TS),
        "itemEdited": False,
        "createdAt": FIXED_TS,
    }
    if kind == "created":
        content_msg = {"type": "text", "text": template["text"]}
    elif kind == "edited":
        meta["itemEdited"] = True
        meta["updatedAt"] = template.get("updated_at", FIXED_TS)
        content_msg = {"type": "text", "text": template["text"]}
    else:
        marker: dict[str, Any] = {
            "type": template.get("deleted_type", "deleted"),
            "deletedTs": template.get("deleted_ts", FIXED_TS),
        }
        meta["updatedAt"] = template.get("updated_at", FIXED_TS)
        meta["itemDeleted"] = marker
        content_msg = {"type": "text", "text": template.get("text", "original body")}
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
        "content": {"type": "rcvMsgContent", "msgContent": content_msg},
    }


def expand_version(template: dict[str, Any]) -> dict[str, Any]:
    """Expand one ``chat_item_versions`` row template (worker.py:91-169).

    The adapter resolves only the newest row's ``chatItemVersionId``,
    ``msgContent`` and ``itemVersionTs``; the fake emits the row shape
    the pinned client stores, with the fixed native stamps.
    """
    ts = template.get("ts", FIXED_TS)
    return {
        "chatItemVersionId": template["version_id"],
        "msgContent": {"type": "text", "text": template["text"]},
        "itemVersionTs": ts,
        "createdAt": ts,
    }


def chat_info_for(chat_type: str, chat_id: int) -> dict[str, Any]:
    """Build the native conversation info the adapter validates against."""
    if chat_type == "group":
        return {
            "type": "group",
            "groupInfo": {
                "groupId": chat_id,
                "membership": {
                    "memberStatus": "connected",
                    "memberId": "local-member",
                },
            },
        }
    return {
        "type": "direct",
        "contact": {"contactId": chat_id, "localDisplayName": "Alice"},
    }


class FakeSimplexWorker:
    """The fake CLI protocol loop over one asyncio reader/writer pair."""

    def __init__(
        self,
        control: dict[str, Any] | str | Path | None = None,
        *,
        log_path: str | Path | None = None,
        log_sink: Any = None,
    ) -> None:
        self.control = parse_control(control) if control is not None else {
            "user_id": None,
            "rules": [],
        }
        self.log_path = log_path
        self.log_sink = log_sink
        self.entries: list[dict[str, Any]] = []
        self._seq = 0
        self._log_file = None
        self._consumed = 0

    # ------------------------------------------------------------------ log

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

    async def serve(self, reader: asyncio.StreamReader, writer: Any) -> None:
        """Serve one session: startup handshake, then the command loop.

        The owner writes the settings line first (session.py:92-99) and
        every later line is one command (session.py:233-236); replies go
        out as ``SXRPC ``-prefixed compact JSON (worker.py:287-288).
        """
        self._log(
            "startup",
            role="child",
            control_digest=self._digest(getattr(self, "_control_source", None)),
        )
        settings = {}
        try:
            line = await reader.readuntil(b"\n")
            settings = json.loads(line)
            self._log(
                "config",
                user_id=settings.get("user_id"),
                adapter_id=settings.get("adapter_id"),
                create_name=settings.get("create_name"),
                chats=list(settings.get("chats") or ()),
            )
        except (asyncio.IncompleteReadError, ValueError):
            self._log("config", malformed=True)
        user_id = self.control.get("user_id") or settings.get("user_id") or 1
        self._emit(writer, {"kind": "ready", "user_id": user_id})
        occurrences: dict[str, int] = {}
        while True:
            try:
                line = await reader.readuntil(b"\n")
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                self._log("eof")
                break
            try:
                command = json.loads(line)
                op = command["op"]
                call_id = command["id"]
                args = command.get("args", {})
            except (ValueError, KeyError, TypeError):
                self._log("command", malformed=True)
                continue
            occurrences[op] = occurrences.get(op, 0) + 1
            self._log("command", op=op, id=call_id, args=args, nth=occurrences[op])
            if op == "close":
                # The real worker answers close with EOF, not a reply
                # (worker.py:436-438 at the held head).
                self._log("close")
                break
            await self._dispatch(writer, op, call_id, args, occurrences[op])
        self._log("exit")
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None

    async def _dispatch(
        self,
        writer: Any,
        op: str,
        call_id: str,
        args: dict[str, Any],
        occurrence: int,
    ) -> None:
        rule = self._resolve(op, occurrence, args)
        if rule is None:
            await self._send_reply(writer, call_id, self._default_reply(op, args))
            return
        if rule.get("wake_after"):
            self._emit(writer, {"kind": "wake"})
        fault = rule.get("fault")
        if fault == "oversized":
            await self._send_oversized(writer, call_id, rule)
        elif fault == "corrupt_line":
            self._log(
                "reply",
                id=call_id,
                shape="fault:corrupt_line",
                note="invalid JSON mid-frame; the session reader must contain it",
            )
            writer.write(
                SXRPC_PREFIX
                + b'{"kind":"result","id":"' + call_id.encode() + b'","res\n'
            )
            await writer.drain()
        elif fault == "omit_payload":
            self._send_raw(
                writer, {"kind": "result", "id": call_id}, shape="fault:omit_payload"
            )
        elif fault == "error":
            self._send_raw(
                writer,
                {"kind": "result", "id": call_id, "error": "native_command_failed"},
                shape="error",
            )
        elif fault == "hang":
            self._log("reply", id=call_id, shape="fault:hang")
        elif fault == "fatal":
            self._send_raw(
                writer, {"kind": "fatal", "error": "scripted_fatal"}, shape="fatal"
            )
        elif "records" in rule:
            records = [
                {
                    "chatInfo": chat_info_for(
                        "group" if args.get("chat_type", "group") == "group" else
                        "direct",
                        args.get("chat_id", 1),
                    ),
                    "chatItem": expand_row(row),
                }
                for row in rule["records"]
            ]
            self._log_reply(call_id, "records", items=[r["chatItem"]["meta"]["itemId"] for r in records])
            self._send_payload(writer, call_id, records)
        else:
            await self._send_reply(writer, call_id, self._expand_reply(rule, args))

    def _resolve(
        self, op: str, occurrence: int, args: dict[str, Any]
    ) -> dict[str, Any] | None:
        for index, rule in enumerate(self.control["rules"]):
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

    def _expand_reply(self, rule: dict[str, Any], args: dict[str, Any]) -> Any:
        reply = rule["reply"]
        if rule["op"] == "history":
            chat_type = args.get("chat_type", "group")
            chat_id = args.get("chat_id", 1)
            chat_info = reply.get("chat_info") or chat_info_for(chat_type, chat_id)
            rows = [expand_row(row, chat_kind=chat_type) for row in reply.get("rows", [])]
            payload: dict[str, Any] = {"chatInfo": chat_info, "chatItems": rows}
            if reply.get("anchor") == "missing":
                # The typed missing-anchor outcome carries the newest page
                # (worker.py:321-366 at the held head); the caller rewalks
                # from it (adapter.py:846-857).
                payload["anchor"] = "missing"
            self._log_reply(
                None,  # id is attached by caller
                "history",
                anchor=payload.get("anchor", "present"),
                items=[row["meta"]["itemId"] for row in rows],
            )
            return payload
        if rule["op"] == "item_versions":
            outcome = reply["outcome"]
            payload = {"outcome": outcome}
            if outcome == "verified":
                payload["version"] = expand_version(reply["version"])
            self._log_reply(None, "item_versions", outcome=outcome,
                            version_id=payload.get("version", {}).get("chatItemVersionId"))
            return payload
        return reply

    def _default_reply(self, op: str, args: dict[str, Any]) -> Any:
        # Unscripted defaults keep every scripted scenario explicit; the
        # shapes mirror the real worker's operation results.
        if op == "start":
            return True
        if op == "history":
            chat_info = chat_info_for(args.get("chat_type", "group"), args.get("chat_id", 1))
            self._log_reply(None, "history", anchor="present", items=[])
            return {"chatInfo": chat_info, "chatItems": []}
        if op == "events":
            self._log_reply(None, "records", items=[])
            return []
        if op == "item_versions":
            self._log_reply(None, "item_versions", outcome="unverified", version_id=None)
            return {"outcome": "unverified"}
        if op == "quote_target":
            return False
        if op == "connection_status":
            return False
        if op == "groups" or op == "contacts":
            return []
        if op == "send":
            return {"testOnly": True}
        if op == "create_address":
            return {"created": False, "link": "fake://address"}
        if op == "create_group_link":
            return {"created": False, "link": "fake://link"}
        return {}

    # -------------------------------------------------------------- wiring

    async def _send_reply(self, writer: Any, call_id: str, payload: Any) -> None:
        self._log(
            "reply",
            id=call_id,
            shape="result",
            size=len(json.dumps(payload, separators=(",", ":"))),
            sha16=self._digest_text(json.dumps(payload, separators=(",", ":"))),
        )
        self._send_payload(writer, call_id, payload)

    async def _send_oversized(
        self, writer: Any, call_id: str, rule: dict[str, Any]
    ) -> None:
        """Emit one result frame longer than the session reader's limit.

        The declared payload is a verified item-versions answer padded
        past 2x the reader limit with a trailing newline, so the owner's
        reader drains across overruns, fails the in-flight call once
        with its recoverable unreadable error, and keeps the session
        (session.py:126-146 at the held head).
        """
        version = expand_version(rule.get("version") or {"version_id": 5, "text": "body"})
        declared = {"outcome": "verified", "version": version}
        body = {"kind": "result", "id": call_id, "result": {**declared, "pad": "x" * OVERSIZED_PAD_BYTES}}
        text = "SXRPC " + json.dumps(body, separators=(",", ":")) + "\n"
        self._log(
            "reply",
            id=call_id,
            shape="fault:oversized",
            size=len(text),
            sha16=self._digest_text(text),
            declared=declared,
        )
        writer.write(text.encode())
        await writer.drain()

    def _send_payload(self, writer: Any, call_id: str, payload: Any) -> None:
        self._send_raw(writer, {"kind": "result", "id": call_id, "result": payload})

    def _send_raw(self, writer: Any, message: dict[str, Any], shape: str = "result") -> None:
        if shape == "result" and "result" in message:
            self._log_reply(
                message.get("id"),
                "result",
                payload_keys=sorted(message["result"])
                if isinstance(message["result"], dict)
                else type(message["result"]).__name__,
            )
        else:
            self._log("reply", id=message.get("id"), shape=shape)
        self._emit(writer, message)

    def _emit(self, writer: Any, message: dict[str, Any]) -> None:
        if message.get("kind") == "wake":
            self._log("wake")
        writer.write(SXRPC_PREFIX + json.dumps(message, separators=(",", ":")).encode() + b"\n")

    def _log_reply(self, call_id: Any, shape: str, **detail: Any) -> None:
        if call_id is not None:
            self._log("reply", id=call_id, shape=shape, **detail)

    # -------------------------------------------------------------- helpers

    @staticmethod
    def _digest_text(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    @staticmethod
    def _digest(source: Any) -> str | None:
        if isinstance(source, (str, Path)):
            path = Path(source)
            if path.is_file():
                return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        return None


async def run_stdio(control_path: str | Path, log_path: str | Path) -> None:
    """Run the fake standalone over stdin/stdout (spawned-child mode)."""
    worker = FakeSimplexWorker(control_path, log_path=log_path)
    worker._control_source = str(control_path)
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    await asyncio.get_running_loop().connect_read_pipe(lambda: protocol, sys.stdin)
    writer_transport, writer_protocol = await asyncio.get_running_loop().connect_write_pipe(
        asyncio.streams.FlowControlMixin, sys.stdout
    )
    writer = asyncio.StreamWriter(writer_transport, writer_protocol, None, None)
    try:
        await worker.serve(reader, writer)
    finally:
        writer.close()


async def run_stdio_from_env() -> int:
    """Entry used by the childpkg shim: paths arrive through the environment."""
    control = os.environ.get(_ENV_CONTROL)
    log = os.environ.get(_ENV_LOG)
    if not control or not log:
        print(
            f"{_ENV_CONTROL} and {_ENV_LOG} must point at the control and log files",
            file=sys.stderr,
        )
        return 2
    try:
        parse_control(control)
    except ControlError as exc:
        print(f"invalid control document: {exc}", file=sys.stderr)
        return 2
    await run_stdio(control, log)
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry: ``python -m lab.fakes.simplex --control FILE --log FILE``."""
    import argparse

    parser = argparse.ArgumentParser(description="Scriptable fake SimpleX CLI")
    parser.add_argument("--control", required=True, help="control document (JSON)")
    parser.add_argument("--log", required=True, help="JSONL operation log")
    args = parser.parse_args(argv)
    try:
        parse_control(args.control)
    except ControlError as exc:
        print(f"invalid control document: {exc}", file=sys.stderr)
        return 2
    asyncio.run(run_stdio(args.control, args.log))
    return 0


if __name__ == "__main__":  # pragma: no cover - direct-file execution
    raise SystemExit(main())
