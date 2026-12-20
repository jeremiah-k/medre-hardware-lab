"""Fake spawn entry for ``-m medre.adapters.simplexchat.worker``.

The adapter's session spawns ``sys.executable -m
medre.adapters.simplexchat.worker`` (session.py:62-80 at the held head);
with this package first on ``PYTHONPATH`` the spawn resolves here instead
of the native worker, and the fake speaks the same wire surface over the
inherited pipes.  IO mirrors the real worker: one settings line, then
commands, each read through a thread so a blocked owner never wedges the
loop (worker.py:345, 396); every frame is flushed on write (worker.py:340).
"""

from __future__ import annotations

import asyncio
import os
import sys

from .service import ENV_CONTROL, ENV_LOG, FakeSimplexCli, parse_control


def _read_stdin_line() -> bytes:
    return sys.stdin.buffer.readline()


async def main() -> None:
    control = os.environ.get(ENV_CONTROL)
    log = os.environ.get(ENV_LOG)
    if not control or not log:
        print(f"{ENV_CONTROL} and {ENV_LOG} must point at the control and log files", file=sys.stderr)
        raise SystemExit(2)
    try:
        parse_control(control)
    except ValueError as exc:
        print(f"invalid control document: {exc}", file=sys.stderr)
        raise SystemExit(2) from None

    async def readline() -> bytes:
        line = await asyncio.to_thread(_read_stdin_line)
        return line[:-1] if line.endswith(b"\n") else line

    def emit(frame: bytes) -> None:
        sys.stdout.buffer.write(frame)
        sys.stdout.buffer.flush()

    cli = FakeSimplexCli(control, log_path=log, control_source=control)
    await cli.serve(readline, emit)


if __name__ == "__main__":
    asyncio.run(main())
