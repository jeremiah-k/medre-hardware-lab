#!/usr/bin/env python3
"""Drive the real SimpleXChat adapter against the fake CLI, behaviour by behaviour.

The adapter runs at the six-sibling head: ``MEDRE_SIMPLEX_ADAPTER_SRC``
must point at an exported ``src/`` tree of ``medre-adapter-simplexchat``
at ``c4c78e0bad75846965d0480c6a72e1b3a9d3f2a6`` and the interpreter must
have ``medre`` core importable (the pinned ``medre==0.3.10``).  The
session's own spawn line (session.py:62-80) then resolves the fake
because this harness puts ``lab/fakes/simplex`` first on the child's
``PYTHONPATH``; every other layer — config validation, profile lease,
codec, ledgers, session framing, reader containment, ingress state
machine — is the adapter's real code.

Each behaviour is one bounded run (``BEHAVIOUR_TIMEOUT``): the harness
awaits observable state — durable ledger rows, admission callbacks,
adapter counters — never a fixed sleep, and reports a JSON verdict on
stdout plus ``<root>/verdict-<behaviour>.json``.  Exit 0 means every
check passed; exit 1 means a check failed; exit 2 means the environment
was unusable.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

FAKE_DIR = Path(__file__).resolve().parent
BEHAVIOUR_TIMEOUT = 60.0
BEHAVIOURS = (
    "pending-edit-retire",
    "unverified-defer",
    "corrupt-contained",
    "oversized-contained",
    "anchor-missing",
)
ENV_CONTROL = "MEDRE_SIMPLEX_FAKE_CONTROL"
ENV_LOG = "MEDRE_SIMPLEX_FAKE_LOG"
ADAPTER_ID = "simplexchat-fake-qual"
CHANNEL = "group:1"
FIXED_CLOCK = datetime(2026, 12, 19, tzinfo=timezone.utc)

_CORE: tuple[Any, ...] = ()
_CHECKPOINTS: dict[str, Any] = {}
_CHECKPOINT_STORE = Path("checkpoints.json")


def load_adapter(adapter_src: str) -> tuple[Any, Any]:
    """Import the real adapter modules from the given head tree."""
    src = Path(adapter_src).resolve()
    marker = src / "medre" / "adapters" / "simplexchat" / "adapter.py"
    if not marker.is_file():
        raise SystemExit(f"{adapter_src} does not hold a medre-adapter-simplexchat src tree")
    sys.path.insert(0, str(src))
    import medre.adapters.simplexchat.adapter as adapter_module

    if Path(adapter_module.__file__).resolve() != marker:
        raise SystemExit(f"adapter resolved to {adapter_module.__file__}, not the head tree {marker}")
    return adapter_module, marker


class Recorder:
    """Real durable-admission context callbacks, scripted per behaviour.

    ``admit_inbound`` is the adapter's contract boundary; the harness
    records every admission and can refuse specific shapes to pin the
    adapter's retry semantics.
    """

    def __init__(self) -> None:
        self.admissions: list[dict[str, Any]] = []
        self.refuse: set[tuple[str, int]] = set()
        self.watches: dict[tuple[str, int], asyncio.Event] = {}
        self.first_attempt = asyncio.Event()

    def watch(self, kind: str, item_id: int) -> asyncio.Event:
        self.watches[(kind, item_id)] = asyncio.Event()
        return self.watches[(kind, item_id)]

    async def admit(self, event: Any, provenance: Any, attachment: Any = None) -> Any:
        AdapterCheckpoint, AdmissionResult = _CORE[0], _CORE[1]
        native = event.metadata.native.data.get("simplexchat", {})
        kind, item_id = event.event_kind, native.get("item_id", -1)
        self.first_attempt.set()
        refused = (kind, item_id) in self.refuse
        self.admissions.append({"kind": kind, "item_id": item_id, "refused": refused})
        if refused:
            raise RuntimeError(f"scripted admission refusal for {kind} item {item_id}")
        watched = self.watches.get((kind, item_id))
        if watched is not None:
            watched.set()
        return AdmissionResult(event_id=event.event_id, created=True, provenance=provenance, work_status="ready")

    async def load_checkpoint(self, stream: str) -> Any:
        stored = _CHECKPOINTS.get(stream)
        if stored is None:
            return None
        AdapterCheckpoint = _CORE[0]
        return AdapterCheckpoint(
            adapter_id=stored["adapter_id"],
            stream=stream,
            cursor=stored["cursor"],
            metadata_json=stored["metadata_json"],
            updated_at=stored["updated_at"],
        )

    async def commit_checkpoint(self, stream: str, cursor: str, metadata_json: str) -> None:
        _CHECKPOINTS[stream] = {
            "adapter_id": ADAPTER_ID,
            "cursor": cursor,
            "metadata_json": metadata_json,
            "updated_at": "2026-12-19T00:00:00+00:00",
        }
        _CHECKPOINT_STORE.write_text(json.dumps(_CHECKPOINTS, indent=1), encoding="utf-8")


class Checks:
    def __init__(self) -> None:
        self.results: list[dict[str, Any]] = []

    def require(self, name: str, ok: Any, detail: Any = None) -> bool:
        self.results.append({"check": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    @property
    def ok(self) -> bool:
        return all(item["ok"] for item in self.results)


def fake_env() -> None:
    """Put the fake package first on the spawned child's PYTHONPATH."""
    existing = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = f"{FAKE_DIR}:{existing}" if existing else str(FAKE_DIR)


def write_control(path: Path, rules: list[dict[str, Any]], user_id: int = 1) -> None:
    """Publish one control document atomically so the fake re-reads it."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"user_id": user_id, "rules": rules}, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def read_log(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def sqlite_rows(db_path: Path, query: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return list(connection.execute(query))
    finally:
        connection.close()


async def build_adapter(adapter_module: Any, root: Path) -> tuple[Any, Any, Recorder, Path]:
    """Construct the real adapter with real ledgers and a scripted context."""
    from medre.core.contracts.adapter import AdapterContext

    database_prefix = root / "profile"
    state_dir = root / "state"
    database_prefix.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (Path(str(database_prefix) + "_chat.db").touch(mode=0o600))  # adapter.py:185-190 marker
    config = adapter_module.SimplexChatConfig(
        adapter_id=ADAPTER_ID,
        database_prefix=str(database_prefix),
        state_dir=str(state_dir),
        user_id=1,
        chats=(CHANNEL,),
        command_timeout_seconds=10.0,
        startup_timeout_seconds=30.0,
        poll_interval_seconds=0.05,
    ).validate()
    logger = logging.getLogger("simplex-fake-harness")
    logger.setLevel(logging.WARNING)
    if not logger.handlers:
        logger.addHandler(logging.StreamHandler(sys.stderr))
    recorder = Recorder()
    ctx = AdapterContext(
        adapter_id=ADAPTER_ID,
        publish_inbound=recorder.admit,
        logger=logger,
        clock=lambda: FIXED_CLOCK,
        shutdown_event=asyncio.Event(),
        admit_inbound=recorder.admit,
        load_checkpoint=recorder.load_checkpoint,
        commit_checkpoint=recorder.commit_checkpoint,
    )
    adapter = adapter_module.SimplexChatAdapter(config)
    return adapter, ctx, recorder, state_dir


def verified_rule(item_id: int, version_id: int, text: str, *, nth: int | None = None) -> dict[str, Any]:
    rule: dict[str, Any] = {
        "op": "item_versions",
        "args": {"item_id": item_id},
        "reply": {"outcome": "verified", "version": {"version_id": version_id, "text": text}},
        "repeat": True,
    }
    if nth is not None:
        rule["nth"] = nth
        rule["repeat"] = False
    return rule


async def run_pending_edit_retire(adapter_module: Any, root: Path, checks: Checks) -> None:
    """(a) A deletion-shaped row retires an unadmitted pending edit with evidence.

    Run 1 admits nothing on purpose: the resolved edit's admission is
    refused, so the durable pending edit (adapter.py:969) survives the
    restart.  Run 2's recovery walk finds a deletion-shaped row for the
    same item and retires the pending edit through the unattributable
    deletion path (adapter.py:520-565), sealing ``deleted`` while the
    stale edit never admits.
    """
    # ---- run 1: durable pending edit under refused admission
    rules = [
        {"op": "events", "nth": 1, "records": [{"row": "edited", "item_id": 7, "text": "stale body"}], "wake": True},
        verified_rule(7, 5, "stale body"),
        {"op": "history", "reply": {"rows": []}, "repeat": True},
    ]
    write_control(root / "control.json", rules)
    os.environ[ENV_CONTROL] = str(root / "control.json")
    os.environ[ENV_LOG] = str(root / "fake-run1.jsonl")
    adapter1, ctx1, recorder1, state_dir = await build_adapter(adapter_module, root)
    recorder1.refuse = {("message.edited", 7)}
    fake_env()
    await asyncio.wait_for(adapter1.start(ctx1), 30)
    await asyncio.wait_for(recorder1.first_attempt.wait(), 30)
    # The pending edit is durable before the first admission attempt (adapter.py:969).
    pending = sqlite_rows(state_dir / "inbox.sqlite", "SELECT item, version_id FROM pending_edits")
    checks.require("run1 durable pending edit before stop", pending == [(7, 5)], pending)
    first = recorder1.admissions[0] if recorder1.admissions else None
    checks.require(
        "run1 admission refused",
        bool(first) and first["refused"] and (first["kind"], first["item_id"]) == ("message.edited", 7),
        recorder1.admissions,
    )
    await asyncio.wait_for(adapter1.stop(), 30)

    # ---- run 2: recovery walks a page whose newest row is deletion-shaped
    rules = [
        {"op": "history", "reply": {"rows": [
            {"row": "deleted", "item_id": 7, "text": "stale body"},
            {"row": "edited", "item_id": 7, "text": "stale body"},
            {"row": "created", "item_id": 7, "text": "first body"},
        ]}, "repeat": True},
        {"op": "item_versions", "args": {"item_id": 7}, "reply": {"outcome": "absent"}, "repeat": True},
    ]
    write_control(root / "control.json", rules)
    os.environ[ENV_LOG] = str(root / "fake-run2.jsonl")
    adapter2, ctx2, recorder2, _ = await build_adapter(adapter_module, root)
    fake_env()
    await asyncio.wait_for(adapter2.start(ctx2), 30)
    try:
        diagnostics = adapter2.diagnostics()
        checks.require("run2 pending edit retired with evidence", diagnostics["pending_edit_drops"] == 1, diagnostics)
        checks.require("run2 unattributable deletion skip counted", diagnostics["recovery_deletion_skips"] == 1, diagnostics)
        pending_after = sqlite_rows(state_dir / "inbox.sqlite", "SELECT item FROM pending_edits")
        checks.require("run2 pending edit cleared from the ledger", pending_after == [], pending_after)
        seals = sqlite_rows(state_dir / "inbox.sqlite", "SELECT item, revision FROM mutations WHERE revision='deleted'")
        checks.require("run2 deletion revision sealed", seals == [(7, "deleted")], seals)
        kinds = [(a["kind"], a["item_id"]) for a in recorder2.admissions]
        checks.require(
            "run2 only the created row admits; the stale edit never does",
            kinds == [("message.created", 7)],
            recorder2.admissions,
        )
        checks.require("run2 absent lookup dropped the stale edit", diagnostics["absent_edit_drops"] == 1, diagnostics)
        entries = read_log(root / "fake-run2.jsonl")
        deletion_page = [e for e in entries if e.get("event") == "reply" and e.get("items") == [7, 7, 7]]
        checks.require("run2 fake served the deletion-shaped history page", bool(deletion_page), deletion_page)
    finally:
        await asyncio.wait_for(adapter2.stop(), 30)


async def run_deferral_behaviour(
    adapter_module: Any,
    root: Path,
    checks: Checks,
    *,
    name: str,
    edit_item: int,
    created_item: int,
    lookup_rules: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Shared body for (b)/(c)/(d): one lookup fails, unrelated records pass.

    The events batch carries the edited item first; its version lookup
    fails in the scripted way, so the head edit defers behind the batch
    (adapter.py:1149-1160, 1184-1216) while the created row admits.  The
    scripted catch-all then verifies, and the edit admits on retry.
    """
    rules: list[dict[str, Any]] = [
        {"op": "events", "nth": 1, "records": [
            {"row": "edited", "item_id": edit_item, "text": "stale body"},
            {"row": "created", "item_id": created_item, "text": "hello"},
        ], "wake": True},
        *lookup_rules,
        verified_rule(edit_item, 21, "edited body"),
        {"op": "history", "reply": {"rows": []}, "repeat": True},
    ]
    write_control(root / "control.json", rules)
    os.environ[ENV_CONTROL] = str(root / "control.json")
    os.environ[ENV_LOG] = str(root / "fake.jsonl")
    adapter, ctx, recorder, _ = await build_adapter(adapter_module, root)
    fake_env()
    created_seen = recorder.watch("message.created", created_item)
    edited_seen = recorder.watch("message.edited", edit_item)
    session_info: dict[str, Any] = {}
    try:
        await asyncio.wait_for(adapter.start(ctx), 30)
        await asyncio.wait_for(created_seen.wait(), 30)
        await asyncio.wait_for(edited_seen.wait(), 30)
        session = adapter.session
        session_info = {
            "process_returncode": None if session.process is None else session.process.returncode,
            "session_failed": session.failed,
            "state": adapter.state,
        }
    finally:
        await asyncio.wait_for(adapter.stop(), 30)
    diagnostics = adapter.diagnostics()
    checks.require(f"{name}: created record passed the deferred edit", created_seen.is_set(), recorder.admissions)
    checks.require(f"{name}: edit admitted only after the lookup verified", edited_seen.is_set(), recorder.admissions)
    order = [(a["kind"], a["item_id"]) for a in recorder.admissions]
    checks.require(
        f"{name}: created admitted before the deferred edit",
        order.index(("message.created", created_item)) < order.index(("message.edited", edit_item)),
        order,
    )
    checks.require(f"{name}: session alive through the fault", session_info.get("session_failed") is False, session_info)
    checks.require(f"{name}: no unverified edit dropped", diagnostics["unverified_edit_drops"] == 0, diagnostics)
    checks.require(f"{name}: lookup failure deferred at least once", diagnostics["admission_failures"] >= 1, diagnostics)
    return read_log(root / "fake.jsonl")


async def run_unverified_defer(adapter_module: Any, root: Path, checks: Checks) -> None:
    """(b) An unverified head edit defers instead of admitting."""
    lookup_rules = [
        verified_rule(9, 0, "", nth=nth) if False else
        {"op": "item_versions", "nth": nth, "args": {"item_id": 9}, "reply": {"outcome": "unverified"}}
        for nth in (1, 2, 3)
    ]
    entries = await run_deferral_behaviour(
        adapter_module, root, checks,
        name="unverified-defer", edit_item=9, created_item=11, lookup_rules=lookup_rules,
    )
    unverified = [e for e in entries if e.get("shape") == "scripted" and e.get("op") == "item_versions"]
    checks.require("unverified-defer: three unverified replies served", len(unverified) == 3, unverified)
    after = [e for e in entries if e.get("seq", 0) > unverified[-1]["seq"] and e.get("event") == "reply"] if unverified else []
    checks.require("unverified-defer: session served replies after the unverified outcome", bool(after), len(after))


async def run_corrupt_contained(adapter_module: Any, root: Path, checks: Checks) -> None:
    """(c) A transport failure in the middle of one reply stays contained."""
    lookup_rules = [{"op": "item_versions", "nth": 1, "args": {"item_id": 13}, "fault": "corrupt_line"}]
    entries = await run_deferral_behaviour(
        adapter_module, root, checks,
        name="corrupt-contained", edit_item=13, created_item=15, lookup_rules=lookup_rules,
    )
    corrupt = [e for e in entries if e.get("shape") == "fault:corrupt_line"]
    checks.require("corrupt-contained: corrupt reply logged", len(corrupt) == 1, corrupt)
    after = [e for e in entries if e.get("seq", 0) > corrupt[0]["seq"] and e.get("event") == "reply"] if corrupt else []
    checks.require("corrupt-contained: replies dispatched after the corruption", bool(after), len(after))


async def run_oversized_contained(adapter_module: Any, root: Path, checks: Checks) -> None:
    """(d) An oversized version reply is contained as retryable."""
    from medre.adapters.simplexchat import session as session_module

    lookup_rules = [{"op": "item_versions", "nth": 1, "args": {"item_id": 17}, "fault": "oversized"}]
    entries = await run_deferral_behaviour(
        adapter_module, root, checks,
        name="oversized-contained", edit_item=17, created_item=19, lookup_rules=lookup_rules,
    )
    oversized = [e for e in entries if e.get("shape") == "fault:oversized"]
    checks.require(
        "oversized-contained: one reply past the reader limit",
        len(oversized) == 1 and oversized[0].get("size", 0) > session_module.READER_LIMIT,
        oversized,
    )
    after = [e for e in entries if e.get("seq", 0) > oversized[0]["seq"] and e.get("event") == "reply"] if oversized else []
    checks.require("oversized-contained: session served replies after the overrun", bool(after), len(after))


async def run_anchor_missing(adapter_module: Any, root: Path, checks: Checks) -> None:
    """A missing history anchor: the discovery walk survives one anchor loss.

    Page one carries 64 rows so pagination continues; the anchored page
    answers ``anchor: "missing"`` with the newest page (worker.py:214-232);
    the rewalk re-reads five rows and establishes the baseline.
    """
    rules = [
        {"op": "history", "nth": 1, "reply": {"rows": [
            {"row": "created", "item_id": item_id, "text": f"message {item_id}"}
            for item_id in range(64, 0, -1)
        ]}},
        {"op": "history", "nth": 2, "args": {"before": 64}, "reply": {"anchor": "missing", "rows": [
            {"row": "created", "item_id": item_id, "text": f"message {item_id}"}
            for item_id in range(5, 0, -1)
        ]}},
        {"op": "history", "nth": 3, "reply": {"rows": [
            {"row": "created", "item_id": item_id, "text": f"message {item_id}"}
            for item_id in range(5, 0, -1)
        ]}},
        {"op": "history", "reply": {"rows": []}, "repeat": True},
    ]
    write_control(root / "control.json", rules)
    os.environ[ENV_CONTROL] = str(root / "control.json")
    os.environ[ENV_LOG] = str(root / "fake.jsonl")
    adapter, ctx, recorder, state_dir = await build_adapter(adapter_module, root)
    fake_env()
    await asyncio.wait_for(adapter.start(ctx), 30)
    try:
        checks.require("anchor-missing: startup completed healthy", adapter.state == "healthy", adapter.state)
        stored = _CHECKPOINTS.get(f"{ADAPTER_ID}:{CHANNEL}")
        metadata = json.loads(stored["metadata_json"]) if stored else None
        checks.require("anchor-missing: retained-ids checkpoint committed", bool(metadata) and metadata.get("mode") == "retained_ids_v1", metadata)
        baselines = sqlite_rows(state_dir / "inbox.sqlite", "SELECT channel FROM baselines")
        checks.require("anchor-missing: inbox initialized", baselines == [(CHANNEL,)], baselines)
        entries = read_log(root / "fake.jsonl")
        missing = [e for e in entries if e.get("event") == "reply" and e.get("anchor") == "missing"]
        checks.require("anchor-missing: missing-anchor reply served", bool(missing), missing)
        pages = [e for e in entries if e.get("event") == "command" and e.get("op") == "history"]
        checks.require(
            "anchor-missing: walk paginated, then rewalked from the newest page",
            len(pages) >= 3 and pages[1]["args"].get("before") == 64 and pages[2]["args"].get("before") is None,
            [(e["nth"], e["args"].get("before")) for e in pages],
        )
    finally:
        await asyncio.wait_for(adapter.stop(), 30)


BEHAVIOUR_RUNNERS = {
    "pending-edit-retire": run_pending_edit_retire,
    "unverified-defer": run_unverified_defer,
    "corrupt-contained": run_corrupt_contained,
    "oversized-contained": run_oversized_contained,
    "anchor-missing": run_anchor_missing,
}


async def main_async(args: argparse.Namespace) -> int:
    global _CORE, _CHECKPOINTS, _CHECKPOINT_STORE
    adapter_module, marker = load_adapter(args.adapter_src)
    from medre.core.ingress import AdapterCheckpoint, AdmissionResult

    _CORE = (AdapterCheckpoint, AdmissionResult)
    root = Path(args.root).resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _CHECKPOINT_STORE = root / "checkpoints.json"
    if _CHECKPOINT_STORE.exists():
        _CHECKPOINTS = json.loads(_CHECKPOINT_STORE.read_text(encoding="utf-8"))
    checks = Checks()
    runner = BEHAVIOUR_RUNNERS[args.behaviour]
    try:
        await asyncio.wait_for(runner(adapter_module, root, checks), BEHAVIOUR_TIMEOUT)
    except (TimeoutError, asyncio.TimeoutError) as exc:
        checks.require("behaviour completed inside its bound", False, f"timeout after {BEHAVIOUR_TIMEOUT}s: {exc!r}")
    except Exception as exc:  # noqa: BLE001 - the verdict must carry the failure
        checks.require("behaviour completed without an unexpected error", False, repr(exc))
    verdict = {
        "behaviour": args.behaviour,
        "ok": checks.ok,
        "checks": checks.results,
        "adapter_head": {
            "adapter.py": str(marker),
            "requested_src": str(Path(args.adapter_src).resolve()),
        },
    }
    (root / f"verdict-{args.behaviour}.json").write_text(json.dumps(verdict, indent=1), encoding="utf-8")
    print(json.dumps(verdict))
    return 0 if checks.ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Adapter-at-head qualification harness (fake SimpleX CLI)")
    parser.add_argument("--behaviour", required=True, choices=BEHAVIOURS)
    parser.add_argument("--adapter-src", required=True, help="src tree of medre-adapter-simplexchat at the six-sibling head")
    parser.add_argument("--root", required=True, help="scratch root for control documents, logs and ledgers")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
