"""Store-order evidence comes from insert order within the captured DB."""

import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import openhop_store_snapshot as snapshot  # noqa: E402


def test_snapshot_preserves_insertion_order_when_event_clocks_disagree(
    tmp_path, monkeypatch
):
    path = tmp_path / "medre.sqlite"
    monkeypatch.setattr(snapshot, "MEDRE_DB", path)
    with sqlite3.connect(path) as store:
        store.executescript("""
            CREATE TABLE canonical_events (
                event_id TEXT PRIMARY KEY, event_kind TEXT, source_adapter TEXT,
                source_channel_id TEXT, source_transport_id TEXT,
                source_native_adapter TEXT, source_native_channel_id TEXT,
                source_native_message_id TEXT, payload TEXT, metadata TEXT,
                created_at TEXT
            );
            CREATE TABLE native_message_refs (
                event_id TEXT, adapter TEXT, native_channel_id TEXT,
                native_message_id TEXT, direction TEXT, created_at TEXT
            );
            CREATE TABLE delivery_receipts (
                receipt_id TEXT, event_id TEXT, route_id TEXT, target_adapter TEXT,
                target_channel TEXT, status TEXT, receipt_kind TEXT,
                adapter_message_id TEXT, capability_level TEXT,
                delivery_strategy TEXT, created_at TEXT
            );
            INSERT INTO canonical_events (event_id, payload, created_at)
                VALUES ('older-arrival', 'marker', '2026-01-01T00:00:02Z'),
                       ('newer-arrival', 'marker', '2026-01-01T00:00:01Z'),
                       ('unselected', '{}', '2026-01-01T00:00:00Z');
            INSERT INTO native_message_refs (event_id) VALUES ('unselected');
            INSERT INTO delivery_receipts (event_id) VALUES ('older-arrival');
            """)
    args = SimpleNamespace(needle="marker", since="", until="")
    result = snapshot.medre_state(args)
    assert [row["event_id"] for row in result["canonical_events"]] == [
        "older-arrival",
        "newer-arrival",
    ]
    assert result["native_message_refs"] == []
    assert result["delivery_receipts"][0]["event_id"] == "older-arrival"
    args.since = "2025-12-31T18:00:02-06:00"
    result = snapshot.medre_state(args)
    assert [row["event_id"] for row in result["canonical_events"]] == ["older-arrival"]


def test_repeater_snapshot_reports_the_rowid_watermark(tmp_path, monkeypatch):
    """The AUTOINCREMENT watermark survives row deletion, unlike MAX(id)."""
    path = tmp_path / "repeater.db"
    monkeypatch.setattr(snapshot, "REPEATER_DB", path)
    with sqlite3.connect(path) as store:
        store.executescript("""
            CREATE TABLE companion_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                companion_hash TEXT, text TEXT, is_channel INTEGER,
                channel_idx INTEGER, packet_hash TEXT, created_at REAL
            );
            CREATE TABLE companion_channels (
                companion_hash TEXT, channel_idx INTEGER, name TEXT, secret TEXT
            );
            INSERT INTO companion_messages (companion_hash, text)
                VALUES ('h1', 'p4o1a-0-aa'), ('h1', 'p4o1b-0-bb');
            DELETE FROM companion_messages WHERE id = 2;
            """)
    args = SimpleNamespace(needle="", since="", until="")
    result = snapshot.repeater_state(args)
    # One row remains (MAX(id) = 1) but the watermark keeps 2: the
    # deleted insert is still visible to a later snapshot comparison.
    assert result["companion_message_count"] == 1
    assert result["companion_message_rowid_watermark"] == 2


def test_repeater_snapshot_reports_a_zero_watermark_for_an_empty_store(
    tmp_path, monkeypatch
):
    path = tmp_path / "repeater.db"
    monkeypatch.setattr(snapshot, "REPEATER_DB", path)
    with sqlite3.connect(path) as store:
        store.executescript("""
            CREATE TABLE companion_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                companion_hash TEXT, text TEXT, is_channel INTEGER,
                channel_idx INTEGER, packet_hash TEXT, created_at REAL
            );
            CREATE TABLE companion_channels (
                companion_hash TEXT, channel_idx INTEGER, name TEXT, secret TEXT
            );
            """)
    args = SimpleNamespace(needle="", since="", until="")
    result = snapshot.repeater_state(args)
    assert result["companion_message_rowid_watermark"] == 0


def test_an_alternate_database_reports_no_default_identity(tmp_path, monkeypatch):
    """An alternate store must not be stamped with the default identity.

    The identity fingerprint answers "WHICH repeater am I reading?". A
    snapshot of an alternate database carries that database's rows, so
    reporting the DEFAULT repeater's fingerprint beside them would
    attribute another repeater's traffic to this read.
    """
    default_dir = tmp_path / "default"
    default_dir.mkdir()
    default_db = default_dir / "repeater.db"
    identity = default_dir / "identity.key"
    identity.write_bytes(b"default-identity")
    monkeypatch.setattr(snapshot, "REPEATER_DB", default_db)
    monkeypatch.setattr(snapshot, "REPEATER_IDENTITY", identity)
    alternate = tmp_path / "alternate.db"
    with sqlite3.connect(alternate) as store:
        store.executescript("""
            CREATE TABLE companion_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                companion_hash TEXT, text TEXT, is_channel INTEGER,
                channel_idx INTEGER, packet_hash TEXT, created_at REAL
            );
            CREATE TABLE companion_channels (
                companion_hash TEXT, channel_idx INTEGER, name TEXT, secret TEXT
            );
            """)
    args = SimpleNamespace(needle="", since="", until="", db=str(alternate))
    result = snapshot.repeater_state(args)
    assert result["identity_key_sha256"] is None
    # The default database still reports its own fingerprint.
    default_args = SimpleNamespace(needle="", since="", until="", db="")
    with sqlite3.connect(default_db) as store:
        store.executescript("""
            CREATE TABLE companion_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                companion_hash TEXT, text TEXT, is_channel INTEGER,
                channel_idx INTEGER, packet_hash TEXT, created_at REAL
            );
            CREATE TABLE companion_channels (
                companion_hash TEXT, channel_idx INTEGER, name TEXT, secret TEXT
            );
            """)
    assert snapshot.repeater_state(default_args)["identity_key_sha256"] is not None


def test_db_override_reads_wal_committed_rows_from_a_copy(tmp_path, monkeypatch):
    """A frozen store can carry a hot WAL: read the COPY, not the mount.

    The live failure: a client killed mid-write leaves the store with a
    shared-memory state a read-only connection cannot recover through
    the :ro mount, so the frozen-store reader copies the store's bytes
    (main file, WAL and shared-memory file) to a writable location and
    points --db at the copy. This test commits rows into a hot WAL,
    copies the byte triple the way the reader does, and asserts the
    --db copy recovers every committed row.
    """
    frozen = tmp_path / "frozen"
    frozen.mkdir()
    path = frozen / "medre.sqlite"
    store = sqlite3.connect(path)
    store.execute("PRAGMA journal_mode=WAL")
    store.execute(
        "CREATE TABLE canonical_events (event_id TEXT PRIMARY KEY, event_kind TEXT,"
        " source_adapter TEXT, source_channel_id TEXT, source_transport_id TEXT,"
        " source_native_adapter TEXT, source_native_channel_id TEXT,"
        " source_native_message_id TEXT, payload TEXT, metadata TEXT, created_at TEXT)"
    )
    store.executescript(
        "CREATE TABLE native_message_refs ("
        "event_id TEXT, adapter TEXT, native_channel_id TEXT,"
        " native_message_id TEXT, direction TEXT, created_at TEXT);"
        "CREATE TABLE delivery_receipts ("
        "receipt_id TEXT, event_id TEXT, route_id TEXT, target_adapter TEXT,"
        " target_channel TEXT, status TEXT, receipt_kind TEXT,"
        " adapter_message_id TEXT, capability_level TEXT,"
        " delivery_strategy TEXT, created_at TEXT);"
        "INSERT INTO canonical_events (event_id) VALUES ('first');"
    )
    store.commit()
    store.execute("PRAGMA wal_checkpoint(FULL)")
    store.close()
    writer = sqlite3.connect(path)
    writer.execute("INSERT INTO canonical_events (event_id) VALUES ('second')")
    writer.commit()
    assert (frozen / "medre.sqlite-wal").exists()
    # The copy-out path: the byte triple in a writable location recovers
    # the hot WAL and every committed row, whatever state the kill left
    # the shared-memory file in.
    copy_dir = tmp_path / "copy"
    copy_dir.mkdir()
    import shutil

    for suffix in ("", "-wal", "-shm"):
        source = Path(f"{path}{suffix}")
        if source.exists():
            copied = copy_dir / source.name
            shutil.copy(source, copied)
            copied.chmod(0o644)
    writer.close()
    # The default database must be a DIFFERENT file from the --db copy:
    # with the same path, a reader that ignored --db would still pass
    # this test and the override would be unproven.
    default_dir = tmp_path / "default"
    default_dir.mkdir()
    monkeypatch.setattr(snapshot, "MEDRE_DB", default_dir / "medre.sqlite")
    args = SimpleNamespace(
        needle="", since="", until="", db=str(copy_dir / "medre.sqlite")
    )
    result = snapshot.medre_state(args)
    ids = [row["event_id"] for row in result["canonical_events"]]
    assert "first" in ids
    assert "second" in ids
    # The override, not the default: the default path holds no store at
    # all, so a reader that ignored --db would report an error.
    assert "error" not in result
