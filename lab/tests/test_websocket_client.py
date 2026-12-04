"""Unit tests for `scenarios/lib/ws_client.py`."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import threading
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_ws_client():
    path = ROOT / "scenarios/lib/ws_client.py"
    spec = importlib.util.spec_from_file_location("scenarios_lib_ws_client", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ws_client = _load_ws_client()


def _endpoint_args(
    *,
    host: str = "ws-tls-front",
    port: int = 8443,
    tls: bool = True,
    ca: str | None = "/certs/ca.pem",
    server_name: str | None = "ws-tls-front",
    **extra,
) -> argparse.Namespace:
    return argparse.Namespace(
        host=host,
        port=port,
        tls=tls,
        ca=ca,
        server_name=server_name,
        **extra,
    )


def test_cmd_evict_subscribes_and_connects_peer_before_sending_recovery(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Recovery marker must be sent only after PacketCollector and peer connect."""
    events: list[str] = []

    class _FakePacket:
        id = 77

    class _FakeWS:
        def __init__(self) -> None:
            self.isConnected = threading.Event()
            self.isConnected.set()
            self.failure = None

        def sendText(self, text: str):
            events.append(f"sendText:{text}")
            return _FakePacket()

        def close(self) -> None:
            events.append("ws_close")

    class _FakeCollector:
        def __init__(self) -> None:
            events.append("collector_init")

        def close(self) -> None:
            events.append("collector_close")

    class _FakePeer:
        def close(self) -> None:
            events.append("peer_close")

    fake_ws = _FakeWS()
    fake_peer = _FakePeer()

    monkeypatch.setattr(ws_client, "transport_import_error", lambda: None)
    monkeypatch.setattr(ws_client, "open_ws_interface", lambda _args: fake_ws)

    async def _fake_eviction_cycle(_args, _timeout, _wait):
        events.append("eviction_cycle")
        return f"WebSocketError: {ws_client.REPLACED_FAILURE_SIGNATURE}"

    monkeypatch.setattr(ws_client, "_eviction_cycle", _fake_eviction_cycle)
    monkeypatch.setattr(
        ws_client, "_reconnect", lambda _iface: events.append("reconnect")
    )
    monkeypatch.setattr(ws_client, "PacketCollector", _FakeCollector)
    monkeypatch.setattr(
        ws_client.radio,
        "connect",
        lambda host, port: (events.append(f"peer_connect:{host}:{port}"), fake_peer)[1],
    )

    def _fake_wait_peer(collector, peer, text, timeout):
        assert isinstance(collector, _FakeCollector)
        assert peer is fake_peer
        events.append(f"wait_peer:{text}")
        return {"packet_id": 77, "text": text}, 1

    monkeypatch.setattr(ws_client, "wait_peer_text", _fake_wait_peer)

    args = _endpoint_args(
        peer_host="meshtasticd-ws-peer",
        peer_port=4403,
        stage_timeout=5.0,
    )
    rc = ws_client.cmd_evict(args)
    assert rc == 0, capsys.readouterr().out
    payload = json.loads(capsys.readouterr().out)
    assert payload["observed_close_code"] == 4001
    assert payload["recovery_packet_id"] == 77

    collector_idx = events.index("collector_init")
    peer_idx = next(i for i, e in enumerate(events) if e.startswith("peer_connect:"))
    send_idx = next(i for i, e in enumerate(events) if e.startswith("sendText:"))
    wait_idx = next(i for i, e in enumerate(events) if e.startswith("wait_peer:"))

    assert collector_idx < peer_idx < send_idx < wait_idx, events


def test_open_ws_interface_rejects_mismatched_or_plaintext_server_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--server-name cannot be silently ignored by open_ws_interface."""
    captured: list[tuple[str, dict]] = []

    class _FakeWSInterface:
        def __init__(self, url: str, **kwargs) -> None:
            captured.append((url, kwargs))

    fake_pkg = types.ModuleType("meshtastic")
    fake_mod = types.ModuleType("meshtastic.websocket_interface")
    fake_mod.WebSocketInterface = _FakeWSInterface
    fake_pkg.websocket_interface = fake_mod
    monkeypatch.setitem(sys.modules, "meshtastic", fake_pkg)
    monkeypatch.setitem(sys.modules, "meshtastic.websocket_interface", fake_mod)
    monkeypatch.setattr(ws_client, "tls_context_or_none", lambda _args: "ctx")

    # Matching host and server_name under TLS is honored via the URL host.
    ws_client.open_ws_interface(
        _endpoint_args(host="ws-tls-front", tls=True, server_name="ws-tls-front")
    )
    assert len(captured) == 1
    assert captured[0][0] == "wss://ws-tls-front:8443"

    # Mismatched server_name under TLS must be rejected rather than ignored.
    with pytest.raises(ValueError, match="server-name"):
        ws_client.open_ws_interface(
            _endpoint_args(host="127.0.0.1", tls=True, server_name="ws-tls-front")
        )

    # server_name without TLS must also be rejected.
    with pytest.raises(ValueError, match="server-name"):
        ws_client.open_ws_interface(
            _endpoint_args(host="ws-tls-front", tls=False, server_name="ws-tls-front")
        )


@pytest.mark.asyncio
async def test_open_evictor_honors_server_name_and_rejects_plaintext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_open_evictor passes server_hostname under TLS and rejects plaintext server_name."""
    calls: list[tuple[str, dict]] = []

    async def _fake_connect(url: str, **kwargs):
        calls.append((url, kwargs))
        return "fake-evictor"

    fake_ws_mod = types.ModuleType("websockets")
    fake_ws_mod.connect = _fake_connect
    monkeypatch.setitem(sys.modules, "websockets", fake_ws_mod)
    monkeypatch.setattr(
        ws_client, "tls_context_or_none", lambda args: "ctx" if args.tls else None
    )

    res = await ws_client._open_evictor(
        _endpoint_args(
            host="127.0.0.1", port=8443, tls=True, server_name="ws-tls-front"
        ),
        stage_timeout=5.0,
    )
    assert res == "fake-evictor"
    assert calls[0][0] == "wss://127.0.0.1:8443/api/v1/ws"
    assert calls[0][1]["server_hostname"] == "ws-tls-front"

    with pytest.raises(ValueError, match="server-name"):
        await ws_client._open_evictor(
            _endpoint_args(
                host="127.0.0.1", port=4404, tls=False, server_name="ws-tls-front"
            ),
            stage_timeout=5.0,
        )


@pytest.mark.parametrize("cmd_name", ["roundtrip", "evict", "soak"])
def test_commands_reject_mismatched_server_name_before_connecting_peer(
    cmd_name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(ws_client, "transport_import_error", lambda: None)
    peer_called = False

    def _fail_peer(*_a, **_kw):
        nonlocal peer_called
        peer_called = True
        raise AssertionError(
            "radio.connect should not run when --server-name is invalid"
        )

    monkeypatch.setattr(ws_client.radio, "connect", _fail_peer)
    args = _endpoint_args(
        host="127.0.0.1",
        port=8443,
        tls=True,
        server_name="ws-tls-front",
        peer_host="meshtasticd-ws-peer",
        peer_port=4403,
        marker="M",
        phase_timeout=5.0,
        stage_timeout=5.0,
        rounds=2,
        interval=1.0,
        evict_every=1,
        deadline=10.0,
    )
    cmd = getattr(ws_client, f"cmd_{cmd_name}")
    rc = cmd(args)
    assert rc == 1
    assert peer_called is False
    payload = json.loads(capsys.readouterr().out)
    assert "server-name" in payload["error"]


def test_cmd_soak_skips_sleep_after_final_round_and_enforces_deadline(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Soak does not sleep after the last round and respects deadline mid-round."""
    sleeps: list[float] = []
    now = [100.0]

    class _FakeWS:
        def __init__(self) -> None:
            self.isConnected = threading.Event()
            self.isConnected.set()
            self.failure = None

        def sendText(self, _text: str):
            return types.SimpleNamespace(id=1)

        def close(self) -> None:
            return

    class _FakeCollector:
        def close(self) -> None:
            return

    class _FakePeer:
        def close(self) -> None:
            return

    monkeypatch.setattr(ws_client, "transport_import_error", lambda: None)
    monkeypatch.setattr(ws_client, "PacketCollector", _FakeCollector)
    monkeypatch.setattr(ws_client, "open_ws_interface", lambda _a: _FakeWS())
    monkeypatch.setattr(ws_client.radio, "connect", lambda _h, _p: _FakePeer())
    monkeypatch.setattr(
        ws_client.radio, "send_text", lambda _p, _t, _c, _r: {"packet_id": 2}
    )
    monkeypatch.setattr(
        ws_client, "wait_peer_text", lambda _c, _p, text, _t: ({"text": text}, 1)
    )
    monkeypatch.setattr(
        ws_client, "wait_ws_text", lambda _c, _w, text, _t: ({"text": text}, 1)
    )
    monkeypatch.setattr(ws_client.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        ws_client.time,
        "sleep",
        lambda secs: (sleeps.append(secs), now.__setitem__(0, now[0] + secs)),
    )

    # Case 1: 3 rounds, plenty of deadline -> only 2 sleeps (none after round 3).
    args = _endpoint_args(
        peer_host="meshtasticd-ws-peer",
        peer_port=4403,
        rounds=3,
        interval=10.0,
        evict_every=0,
        deadline=100.0,
        phase_timeout=15.0,
        stage_timeout=15.0,
    )
    rc = ws_client.cmd_soak(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rounds_ok"] == 3
    assert sleeps == [10.0, 10.0]

    # Case 2: deadline expires mid-round before inbound receive -> stops cleanly.
    sleeps.clear()
    now[0] = 200.0

    def _slow_outbound(_c, _p, text, timeout):
        assert timeout <= 5.0
        now[0] += 6.0  # pushes past deadline (200 + 5 = 205)
        return {"text": text}, 1

    ws_receive_called = False

    def _fail_inbound(*_a, **_kw):
        nonlocal ws_receive_called
        ws_receive_called = True
        return None, 0

    monkeypatch.setattr(ws_client, "wait_peer_text", _slow_outbound)
    monkeypatch.setattr(ws_client, "wait_ws_text", _fail_inbound)

    args_tight = _endpoint_args(
        peer_host="meshtasticd-ws-peer",
        peer_port=4403,
        rounds=3,
        interval=10.0,
        evict_every=0,
        deadline=5.0,
        phase_timeout=45.0,
        stage_timeout=30.0,
    )
    rc = ws_client.cmd_soak(args_tight)
    assert rc == 1
    assert ws_receive_called is False
    payload = json.loads(capsys.readouterr().out)
    assert any("deadline" in item for item in payload["failures"])
    assert sleeps == []

    # A final receive that returns after its budget cannot qualify the round.
    now[0] = 300.0
    monkeypatch.setattr(
        ws_client, "wait_peer_text", lambda _c, _p, text, _t: ({"text": text}, 1)
    )

    def slow_receive(_collector, _interface, text, timeout):
        assert timeout == 5.0
        now[0] += 6.0
        return {"text": text}, 1

    monkeypatch.setattr(ws_client, "wait_ws_text", slow_receive)
    args_tight.rounds = 1
    assert ws_client.cmd_soak(args_tight) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["rounds_ok"] == 0
    assert payload["failures"] == ["round 1: soak deadline hit"]
