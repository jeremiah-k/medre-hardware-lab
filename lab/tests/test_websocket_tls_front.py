"""Tests for the WebSocket TLS-terminating TCP splice (`lab/websocket/tls_front.py`)."""

from __future__ import annotations

import asyncio
import importlib.util
import ssl
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load_tls_front():
    path = ROOT / "lab/websocket/tls_front.py"
    spec = importlib.util.spec_from_file_location("lab_websocket_tls_front", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tls_front = _load_tls_front()


def _generate_localhost_certs(cert_dir: Path) -> tuple[Path, Path, Path]:
    """Issue a temporary CA and localhost server cert/key pair with openssl."""
    ca_key = cert_dir / "ca.key"
    ca_pem = cert_dir / "ca.pem"
    server_key = cert_dir / "server.key"
    server_csr = cert_dir / "server.csr"
    server_pem = cert_dir / "server.pem"
    extfile = cert_dir / "ext.cnf"
    extfile.write_text(
        "subjectAltName=DNS:localhost,IP:127.0.0.1\n"
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(ca_key),
            "-out",
            str(ca_pem),
            "-days",
            "1",
            "-sha256",
            "-subj",
            "/CN=test-ws-ca",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-addext",
            "keyUsage=critical,keyCertSign,cRLSign",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(server_key),
            "-out",
            str(server_csr),
            "-subj",
            "/CN=localhost",
        ],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(server_csr),
            "-CA",
            str(ca_pem),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(server_pem),
            "-days",
            "1",
            "-sha256",
            "-extfile",
            str(extfile),
        ],
        check=True,
        capture_output=True,
    )
    return ca_pem, server_pem, server_key


@pytest.fixture(scope="module")
def localhost_certs(
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Path, Path, Path]:
    return _generate_localhost_certs(tmp_path_factory.mktemp("tls_front_certs"))


def test_build_ssl_context_fails_closed_on_missing_or_mismatched_pair(
    tmp_path: Path, localhost_certs: tuple[Path, Path, Path]
) -> None:
    ca_pem, server_pem, _server_key = localhost_certs

    with pytest.raises(FileNotFoundError):
        tls_front.build_ssl_context(
            str(tmp_path / "missing.pem"), str(tmp_path / "missing.key")
        )

    other_key = tmp_path / "other.key"
    subprocess.run(
        ["openssl", "genrsa", "-out", str(other_key), "2048"],
        check=True,
        capture_output=True,
    )
    with pytest.raises(ssl.SSLError):
        tls_front.build_ssl_context(str(server_pem), str(other_key))

    # Mismatched cert/key using CA cert with another key also fails closed.
    with pytest.raises(ssl.SSLError):
        tls_front.build_ssl_context(str(ca_pem), str(other_key))


@pytest.mark.asyncio
async def test_live_client_close_reaches_upstream_promptly(
    localhost_certs: tuple[Path, Path, Path],
) -> None:
    """Abrupt TLS client FIN reaches upstream immediately without waiting for idle_timeout."""
    ca_pem, server_pem, server_key = localhost_certs
    upstream_saw_data = asyncio.Event()
    upstream_eof_time: list[float] = []
    upstream_saw_eof = asyncio.Event()

    async def upstream_handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            first = await asyncio.wait_for(reader.read(64), timeout=5.0)
            assert first == b"hello"
            upstream_saw_data.set()
            # Upstream intentionally stays silent and does NOT close first.
            rest = await asyncio.wait_for(reader.read(64), timeout=5.0)
            assert rest == b""
            upstream_eof_time.append(time.monotonic())
            upstream_saw_eof.set()
        finally:
            writer.close()
            await writer.wait_closed()

    upstream_server = await asyncio.start_server(upstream_handler, "127.0.0.1", 0)
    upstream_port = upstream_server.sockets[0].getsockname()[1]

    splice_done = asyncio.Event()

    async def front_handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await tls_front.handle_client(
                reader,
                writer,
                "127.0.0.1",
                upstream_port,
                tls_front.DEFAULT_IDLE_TIMEOUT,
            )
        finally:
            splice_done.set()

    server_ctx = tls_front.build_ssl_context(str(server_pem), str(server_key))
    front_server = await asyncio.start_server(
        front_handler, "127.0.0.1", 0, ssl=server_ctx
    )
    front_port = front_server.sockets[0].getsockname()[1]

    client_ctx = ssl.create_default_context(cafile=str(ca_pem))
    try:
        client_reader, client_writer = await asyncio.wait_for(
            asyncio.open_connection(
                "127.0.0.1", front_port, ssl=client_ctx, server_hostname="localhost"
            ),
            timeout=5.0,
        )
        client_writer.write(b"hello")
        await client_writer.drain()
        await asyncio.wait_for(upstream_saw_data.wait(), timeout=5.0)

        closed_at = time.monotonic()
        client_writer.close()
        await asyncio.wait_for(client_writer.wait_closed(), timeout=5.0)

        await asyncio.wait_for(upstream_saw_eof.wait(), timeout=2.0)
        await asyncio.wait_for(splice_done.wait(), timeout=2.0)
        elapsed = upstream_eof_time[0] - closed_at
        assert elapsed < 2.0, f"client EOF took {elapsed:.3f}s to reach upstream"
    finally:
        front_server.close()
        upstream_server.close()
        await front_server.wait_closed()
        await upstream_server.wait_closed()


@pytest.mark.asyncio
async def test_live_upstream_close_reaches_client_promptly(
    localhost_certs: tuple[Path, Path, Path],
) -> None:
    """Abrupt upstream TCP FIN reaches the TLS client immediately (and flushes final bytes)."""
    ca_pem, server_pem, server_key = localhost_certs
    close_upstream = asyncio.Event()
    upstream_closed_at: list[float] = []

    async def upstream_handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            first = await asyncio.wait_for(reader.read(64), timeout=5.0)
            assert first == b"ping"
            writer.write(b"pong")
            await writer.drain()
            await asyncio.wait_for(close_upstream.wait(), timeout=5.0)
            writer.write(b"bye")
            await writer.drain()
            upstream_closed_at.append(time.monotonic())
        finally:
            writer.close()
            await writer.wait_closed()

    upstream_server = await asyncio.start_server(upstream_handler, "127.0.0.1", 0)
    upstream_port = upstream_server.sockets[0].getsockname()[1]

    splice_done = asyncio.Event()

    async def front_handler(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await tls_front.handle_client(
                reader,
                writer,
                "127.0.0.1",
                upstream_port,
                tls_front.DEFAULT_IDLE_TIMEOUT,
            )
        finally:
            splice_done.set()

    server_ctx = tls_front.build_ssl_context(str(server_pem), str(server_key))
    front_server = await asyncio.start_server(
        front_handler, "127.0.0.1", 0, ssl=server_ctx
    )
    front_port = front_server.sockets[0].getsockname()[1]

    client_ctx = ssl.create_default_context(cafile=str(ca_pem))
    client_writer = None
    try:
        client_reader, client_writer = await asyncio.wait_for(
            asyncio.open_connection(
                "127.0.0.1", front_port, ssl=client_ctx, server_hostname="localhost"
            ),
            timeout=5.0,
        )
        client_writer.write(b"ping")
        await client_writer.drain()
        assert await asyncio.wait_for(client_reader.read(64), timeout=5.0) == b"pong"

        # Client stays silent and waits for upstream close.
        close_upstream.set()
        trailing = await asyncio.wait_for(client_reader.read(), timeout=2.0)
        elapsed = time.monotonic() - upstream_closed_at[0]
        assert trailing == b"bye"
        assert elapsed < 2.0, f"upstream EOF took {elapsed:.3f}s to reach client"
        await asyncio.wait_for(splice_done.wait(), timeout=2.0)
    finally:
        if client_writer is not None:
            client_writer.close()
            await client_writer.wait_closed()
        front_server.close()
        upstream_server.close()
        await front_server.wait_closed()
        await upstream_server.wait_closed()


class _FakeReader:
    def __init__(self, script: list[bytes | BaseException | asyncio.Future[bytes]]):
        self._script = list(script)

    async def read(self, _n: int) -> bytes:
        if not self._script:
            await asyncio.Future()
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, asyncio.Future):
            return await item
        return item


class _FakeWriter:
    def __init__(
        self,
        *,
        can_eof: bool = True,
        stall_drain: bool = False,
        peer: tuple[str, int] = ("127.0.0.1", 12345),
    ) -> None:
        self._can_eof = can_eof
        self._stall_drain = stall_drain
        self._peer = peer
        self.written: list[bytes] = []
        self.eof_written = False
        self.closed = False

    def get_extra_info(self, key: str):
        if key == "peername":
            return self._peer
        return None

    def write(self, data: bytes) -> None:
        self.written.append(data)

    async def drain(self) -> None:
        if self._stall_drain:
            await asyncio.Future()

    def can_write_eof(self) -> bool:
        return self._can_eof

    def write_eof(self) -> None:
        if not self._can_eof:
            raise RuntimeError("write_eof called when can_write_eof is False")
        self.eof_written = True

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return


@pytest.mark.asyncio
async def test_splice_bounds_stalled_drain_and_cancels_sibling() -> None:
    client_reader = _FakeReader([b"payload"])
    upstream_reader = _FakeReader([])  # blocks forever until cancelled
    client_writer = _FakeWriter(can_eof=False)
    upstream_writer = _FakeWriter(can_eof=True, stall_drain=True)

    started = time.monotonic()
    await asyncio.wait_for(
        tls_front.splice(
            client_reader,
            client_writer,
            upstream_reader,
            upstream_writer,
            idle_timeout=900.0,
            drain_timeout=0.1,
        ),
        timeout=2.0,
    )
    elapsed = time.monotonic() - started
    assert elapsed < 1.0
    assert upstream_writer.closed is True
    assert client_writer.closed is True


@pytest.mark.asyncio
async def test_splice_handles_ssl_error_and_tears_down_both_sides() -> None:
    client_reader = _FakeReader([ssl.SSLError("unexpected eof while reading")])
    upstream_reader = _FakeReader([])  # blocks forever until cancelled
    client_writer = _FakeWriter(can_eof=False)
    upstream_writer = _FakeWriter(can_eof=True)

    await asyncio.wait_for(
        tls_front.splice(
            client_reader,
            client_writer,
            upstream_reader,
            upstream_writer,
            idle_timeout=900.0,
        ),
        timeout=2.0,
    )
    assert upstream_writer.closed is True
    assert client_writer.closed is True


@pytest.mark.asyncio
async def test_splice_propagates_half_close_when_supported() -> None:
    client_reader = _FakeReader([b""])
    upstream_reader = _FakeReader([])  # blocks forever until cancelled
    client_writer = _FakeWriter(can_eof=False)
    upstream_writer = _FakeWriter(can_eof=True)

    await asyncio.wait_for(
        tls_front.splice(
            client_reader,
            client_writer,
            upstream_reader,
            upstream_writer,
            idle_timeout=900.0,
        ),
        timeout=2.0,
    )
    assert upstream_writer.eof_written is True
    assert upstream_writer.closed is True
    assert client_writer.closed is True
