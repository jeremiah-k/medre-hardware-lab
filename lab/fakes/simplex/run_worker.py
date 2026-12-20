#!/usr/bin/env python3
"""Bounded verification runs of the real SimpleXChat worker against the fake.

Each behaviour is one subprocess run of the adapter's real worker
(`python -m medre.adapters.simplexchat.worker`, spawned exactly as
session.py:63-77 does, with `SIMPLEX_LIBS_DIR` pointing at the fake lib)
under an internal 50 s watchdog — the caller wraps this script in
`timeout 60` per the lab rule.  Assertions come from the fake's recorded
exchange log (JSONL) and the worker's captured SXRPC stream, never from
an adapter return value.  Exit 0 = every check passed, 1 = a check
failed, 2 = the environment was unusable.

The spawn contract this fake satisfies is the C ABI, not a CLI process:
the worker at adapter commit c4c78e0 dlopens `libsimplex.so` from
`SIMPLEX_LIBS_DIR` via the pinned simplex_chat SDK (ChatApi.init →
_native.lib_for) and exchanges JSON strings over eight chat_* functions.
See fake_native.c for the derivation.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent
DEFAULT_PY = "/home/jeremiah/dev/medre-adapter-simplexchat/.venv/bin/python"
READ_TIMEOUT = 20.0
WATCHDOG = 50.0

SETTINGS = {
    "adapter_id": "simplexchat-fake-qual",
    "database_prefix": "__WORK__/db",
    "database_key": "lab-key",
    "user_id": 1,
    "chats": ["group:1"],
    "create_name": None,
}

REPLY_EVENT = {
    "type": "newChatItems",
    "user": {"userId": 1},
    "chatItems": [
        {
            "chatInfo": {"type": "group", "groupInfo": {"groupId": 1}},
            "chatItem": {
                "itemId": 11,
                "meta": {"itemId": 11},
                "content": {
                    "type": "rcvMsgContent",
                    "msgContent": {"type": "text", "text": "native reply from fake peer"},
                },
            },
        }
    ],
}

CONNECTED_EVENT = {"type": "contactConnected", "user": {"userId": 1}}

# A verified item row with no usable itemVersions field: the pinned contract
# serializes itemVersions as a list for every verified item, so its absence
# is a malformed reply — the edit stays retryable (unverified), never absent.
ITEM_INFO_NO_VERSIONS = {
    "result": {
        "type": "chatItemInfo",
        "user": {"userId": 1},
        "chatItem": {
            "chatInfo": {"type": "group", "groupInfo": {"groupId": 1}},
            "chatItem": {
                "itemId": 7,
                "meta": {"itemId": 7},
                "content": {
                    "type": "sndMsgContent",
                    "msgContent": {"type": "text", "text": "original body"},
                },
            },
        },
        "chatItemInfo": {},
    }
}

# A verified row whose meta.itemId does not match the requested quote target:
# quote_target_available must reject it so the adapter selects the sealed
# text fallback.
ITEM_INFO_MISMATCH = {
    "result": {
        "type": "chatItemInfo",
        "user": {"userId": 1},
        "chatItem": {
            "chatInfo": {"type": "group", "groupInfo": {"groupId": 1}},
            "chatItem": {
                "itemId": 9,
                "meta": {"itemId": 9},
                "content": {
                    "type": "sndMsgContent",
                    "msgContent": {"type": "text", "text": "someone else's item"},
                },
            },
        },
        "chatItemInfo": {"itemVersions": [{"chatItemVersionId": 3}]},
    }
}


def script_for(behaviour: str) -> list[str]:
    lines = ["user 1"]
    if behaviour == "reply":
        lines.append("event " + json.dumps(REPLY_EVENT, separators=(",", ":")))
    elif behaviour == "connected":
        lines.append("event " + json.dumps(CONNECTED_EVENT, separators=(",", ":")))
    elif behaviour == "edit-fallback":
        lines.append(
            "respond /_get item info #1 7 :: "
            + json.dumps(ITEM_INFO_NO_VERSIONS, separators=(",", ":"))
        )
    elif behaviour == "quote-fallback":
        lines.append(
            "respond /_get item info #1 7 :: "
            + json.dumps(ITEM_INFO_MISMATCH, separators=(",", ":"))
        )
    return lines


class Checks:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.results.append((name, bool(ok), detail))

    @property
    def ok(self) -> bool:
        return all(ok for _, ok, _ in self.results)

    def verdict(self, behaviour: str, exit_code: int | None, log: str) -> dict:
        return {
            "behaviour": behaviour,
            "pass": self.ok and exit_code == 0,
            "worker_exit": exit_code,
            "fake_log": log,
            "checks": [{"name": n, "pass": ok, "detail": d} for n, ok, d in self.results],
        }


def log_records(log_path: str) -> list[dict]:
    records: list[dict] = []
    try:
        for line in pathlib.Path(log_path).read_text().splitlines():
            if line.strip():
                records.append(json.loads(line))
    except FileNotFoundError:
        pass
    return records


async def run(behaviour: str, worker_py: str, script_path: str | None = None) -> Checks:
    checks = Checks()
    work = pathlib.Path(tempfile.mkdtemp(prefix=f"sxfake-{behaviour}-"))
    if script_path:
        # Replay from the committed control-surface fixture verbatim.
        script = work / "script.txt"
        script.write_text(pathlib.Path(script_path).read_text())
    else:
        script = work / "script.txt"
        script.write_text("\n".join(script_for(behaviour)) + "\n")
    fake_log = work / "fake.log"
    env = dict(
        os.environ,
        SIMPLEX_LIBS_DIR=str(ROOT / "libs"),
        MEDRE_SIMPLEX_FAKE_SCRIPT=str(script),
        MEDRE_SIMPLEX_FAKE_LOG=str(fake_log),
    )
    settings = dict(SETTINGS, database_prefix=str(work / "db"))

    proc = await asyncio.create_subprocess_exec(
        worker_py, "-m", "medre.adapters.simplexchat.worker",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env, cwd=str(work), start_new_session=True,
    )
    stdout_lines: list[dict] = []
    stderr_tail = b""

    async def read_stream() -> None:
        nonlocal stderr_tail
        while raw := await proc.stdout.readline():
            text = raw.decode(errors="replace").strip()
            if text.startswith("SXRPC "):
                try:
                    stdout_lines.append(json.loads(text[6:]))
                except json.JSONDecodeError:
                    stdout_lines.append({"kind": "unparsed", "raw": text})

    async def watch_stderr() -> None:
        nonlocal stderr_tail
        stderr_tail = await proc.stderr.read()

    reader = asyncio.ensure_future(read_stream())
    errer = asyncio.ensure_future(watch_stderr())

    async def wait_for(kind: str, *, id: str | None = None, name: str) -> dict:
        async def poll() -> dict | None:
            for record in stdout_lines:
                if record.get("kind") != kind:
                    continue
                if id is None or record.get("id") == id:
                    return record
            return None

        async def loop() -> dict:
            while True:
                found = await poll()
                if found is not None:
                    return found
                await asyncio.sleep(0.05)

        return await asyncio.wait_for(loop(), timeout=READ_TIMEOUT)

    try:
        proc.stdin.write((json.dumps(settings) + "\n").encode())
        await proc.stdin.drain()
        ready = await wait_for("ready", name="ready")
        checks.check("worker ready emitted", ready.get("user_id") == 1, repr(ready))

        if behaviour == "handshake":
            proc.stdin.write(b'{"op":"close","id":"c0"}\n')
            await proc.stdin.drain()
        elif behaviour == "reply":
            wake = await wait_for("wake", name="wake")
            checks.check("wake after scripted reply", wake.get("kind") == "wake", repr(wake))
            proc.stdin.write(
                json.dumps({"op": "events", "id": "e1"}).encode() + b"\n"
                + json.dumps(
                    {"op": "send", "id": "s1",
                     "args": {"chat_type": "group", "chat_id": 1,
                              "text": "ping from core over the fake"}}
                ).encode() + b"\n"
            )
            await proc.stdin.drain()
            rows = await wait_for("result", id="e1", name="events")
            text = (rows.get("result") or [{}])[0].get("chatItem", {}).get(
                "content", {}).get("msgContent", {}).get("text")
            checks.check("ingested reply row text", text == "native reply from fake peer", repr(text))
            sent = await wait_for("result", id="s1", name="send")
            sent_text = ((sent.get("result") or [{}])[0].get("chatItem", {})
                         .get("content", {}).get("msgContent", {}).get("text"))
            checks.check("sent text echoed natively", sent_text == "ping from core over the fake", repr(sent_text))
            proc.stdin.write(b'{"op":"close","id":"c0"}\n')
            await proc.stdin.drain()
        elif behaviour == "connected":
            wake = await wait_for("wake", name="wake")
            checks.check("wake on contactConnected", wake.get("kind") == "wake", repr(wake))
            proc.stdin.write(json.dumps({"op": "connection_status", "id": "cs1"}).encode() + b"\n")
            await proc.stdin.drain()
            status = await wait_for("result", id="cs1", name="connection_status")
            checks.check("connection_status flipped true", status.get("result") is True, repr(status))
            proc.stdin.write(b'{"op":"close","id":"c0"}\n')
            await proc.stdin.drain()
        elif behaviour == "edit-fallback":
            proc.stdin.write(
                json.dumps({"op": "item_versions", "id": "iv7",
                            "args": {"chat_type": "group", "chat_id": 1, "item_id": 7}}).encode() + b"\n"
                + json.dumps({"op": "item_versions", "id": "iv8",
                              "args": {"chat_type": "group", "chat_id": 1, "item_id": 8}}).encode() + b"\n"
            )
            await proc.stdin.drain()
            unverified = await wait_for("result", id="iv7", name="item_versions7")
            checks.check("malformed versions row stays unverified",
                         unverified.get("result", {}).get("outcome") == "unverified",
                         repr(unverified))
            absent = await wait_for("result", id="iv8", name="item_versions8")
            checks.check("typed absence surfaces absent",
                         absent.get("result", {}).get("outcome") == "absent", repr(absent))
            proc.stdin.write(b'{"op":"close","id":"c0"}\n')
            await proc.stdin.drain()
        elif behaviour == "quote-fallback":
            proc.stdin.write(
                json.dumps({"op": "quote_target", "id": "qt1",
                            "args": {"chat_type": "group", "chat_id": 1, "item_id": 7}}).encode() + b"\n"
                + json.dumps({"op": "quote_target", "id": "qt2",
                              "args": {"chat_type": "group", "chat_id": 1, "item_id": 8}}).encode() + b"\n"
            )
            await proc.stdin.drain()
            mismatched = await wait_for("result", id="qt1", name="quote_target7")
            checks.check("mismatched quote target selects the fallback",
                         mismatched.get("result") is False, repr(mismatched))
            absent_q = await wait_for("result", id="qt2", name="quote_target8")
            checks.check("absent quote target selects the fallback",
                         absent_q.get("result") is False, repr(absent_q))
            proc.stdin.write(b'{"op":"close","id":"c0"}\n')
            await proc.stdin.drain()

        try:
            exit_code = await asyncio.wait_for(proc.wait(), timeout=WATCHDOG / 2)
        except asyncio.TimeoutError:
            proc.kill()
            exit_code = await proc.wait()
            checks.check("worker finished inside bound", False, "killed at watchdog")
        reader.cancel()
        errer.cancel()

        records = log_records(str(fake_log))
        dirs = [r.get("dir") for r in records]
        cmds = [r.get("cmd", "") for r in records if r.get("dir") == "exchange"]

        checks.check("worker exit 0", exit_code == 0, f"exit={exit_code} stderr={stderr_tail[:300]!r}")
        checks.check("fake recorded migrate init", "init" in dirs, str(dirs))
        checks.check("fake recorded /user exchange", any(c == "/user" for c in cmds), str(cmds))
        checks.check("fake recorded /_start exchange",
                     any(c.startswith("/_start") for c in cmds), str(cmds))
        checks.check("fake recorded clean close", "close" in dirs, str(dirs))

        if behaviour == "reply":
            events = [r for r in records if r.get("dir") == "event"]
            checks.check("fake recorded scripted event delivery", len(events) == 1, str(events))
            checks.check("recorded event is the scripted reply",
                         any("native reply from fake peer" in json.dumps(e.get("event", ""))
                             for e in events), "")
            checks.check("fake recorded /_send exchange",
                         any(c.startswith("/_send #1") and "ping from core over the fake" in c
                             for c in cmds), str(cmds))
        elif behaviour == "connected":
            events = [r for r in records if r.get("dir") == "event"]
            checks.check("fake recorded contactConnected delivery",
                         any("contactConnected" in json.dumps(e.get("event", ""))
                             for e in events), str(events))
        elif behaviour == "edit-fallback":
            checks.check("fake recorded item-info lookup for edited item",
                         any(c == "/_get item info #1 7" for c in cmds), str(cmds))
            checks.check("fake recorded absence lookup for unknown item",
                         any(c == "/_get item info #1 8" for c in cmds), str(cmds))
        elif behaviour == "quote-fallback":
            checks.check("fake recorded quote-target lookup for item 7",
                         any(c == "/_get item info #1 7" for c in cmds), str(cmds))
            checks.check("fake recorded quote-target lookup for item 8",
                         any(c == "/_get item info #1 8" for c in cmds), str(cmds))

        verdict = checks.verdict(behaviour, exit_code, str(fake_log))
        verdict["commands"] = cmds
        verdict["workdir"] = str(work)
        print(json.dumps(verdict, indent=2))
    except (asyncio.TimeoutError, Exception) as exc:  # noqa: BLE001 — report, never hang
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        reader.cancel()
        errer.cancel()
        checks.check("run completed", False, f"{type(exc).__name__}: {exc}")
        print(json.dumps(checks.verdict(behaviour, None, str(fake_log)), indent=2))
    return checks


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--behaviour", default="handshake",
                    choices=["handshake", "reply", "connected", "edit-fallback", "quote-fallback"])
    ap.add_argument("--worker-python", default=os.environ.get("MEDRE_WORKER_PYTHON", DEFAULT_PY))
    ap.add_argument("--script", default=None,
                    help="use a committed control-surface fixture instead of the generated script")
    args = ap.parse_args()

    if not (ROOT / "libs" / "libsimplex.so").exists():
        subprocess.run(["sh", str(ROOT / "build.sh")], check=True)
    if not pathlib.Path(args.worker_python).exists():
        print(f"worker interpreter missing: {args.worker_python}", file=sys.stderr)
        return 2
    if subprocess.run([args.worker_python, "-c", "import medre.adapters.simplexchat.worker, simplex_chat"],
                      capture_output=True).returncode != 0:
        print("worker or SDK not importable under the pinned interpreter", file=sys.stderr)
        return 2

    checks = asyncio.run(run(args.behaviour, args.worker_python, args.script))
    return 0 if checks.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
