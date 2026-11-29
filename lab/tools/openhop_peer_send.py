"""Own the one-off Compose sender while a matrix observes concurrent traffic."""

from __future__ import annotations

import json
import subprocess
import sys
import uuid
from pathlib import Path


def peer_send_command(
    profile: str, count: int, prefix: str, settle: float, host: str
) -> list[str]:
    """Build the one-shot SDK client command for a marker batch."""
    return [
        "docker",
        "compose",
        "--profile",
        profile,
        "run",
        "--rm",
        "--no-deps",
        "-v",
        f"{Path(__file__).resolve().with_name('openhop_peer_probe.py')}:/opt/openhop-peer-probe/openhop_peer_probe.py:ro",
        "openhop-bridge-probe",
        "python3",
        "/opt/openhop-peer-probe/openhop_peer_probe.py",
        "--mode",
        "send",
        "--host-b",
        host,
        "--port-b",
        "5000",
        "--count",
        str(count),
        "--prefix",
        prefix,
        "--settle",
        str(settle),
    ]


class PeerSender:
    """A detached sender with a unique name and explicit removal on exit.

    The sender is a container of its own: it must never outlive the case
    that started it, not even when the launch itself failed. The cleanup
    therefore reports what it did instead of raising: the rig restoration
    that follows a sender must not be skipped because the container could
    not be removed.
    """

    def __init__(self) -> None:
        self.name = f"medre-lab-peer-send-{uuid.uuid4().hex}"
        self.started = False

    def start(self, command: list[str]) -> None:
        # Start and wait use separate calls so terminating an attached Docker
        # client cannot leave a one-off container sending during restoration.
        command = list(command)
        position = command.index("--rm")
        command[position : position + 1] = ["--detach", "--name", self.name]
        self.started = True
        try:
            subprocess.run(
                command, check=True, capture_output=True, text=True, timeout=45
            )
        except BaseException:
            # The launch may have created the container before it timed out
            # or failed: it must not survive as a sender.
            self.remove()
            raise

    def collect(self, *, timeout: float) -> dict:
        waited = subprocess.run(
            ["docker", "wait", self.name],
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        exit_status = int(waited.stdout.strip())
        logs = subprocess.run(
            ["docker", "logs", self.name],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        try:
            result = json.loads(logs.stdout.strip())
        except ValueError as exc:
            raise ValueError("peer sender did not produce a JSON result") from exc
        if not isinstance(result, dict):
            raise ValueError("peer sender result is not a JSON object")
        if exit_status:
            result["pass"] = False
        result["exit_status"] = exit_status
        return result

    def remove(self) -> dict:
        """Remove the sender container and report what happened.

        The cleanup is independent: a removal that fails still leaves the
        sender stopped, so it cannot keep sending while the rig is
        restored. Nothing here raises: the caller restores the rig next,
        and that restoration must happen either way.
        """
        errors: list[str] = []
        if not self.started:
            return {"removed": False, "stopped": False, "errors": errors}
        result = None
        try:
            result = subprocess.run(
                ["docker", "rm", "-f", self.name],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"could not remove the owned peer sender: {exc}")
        removed = False
        if result is not None:
            if result.returncode == 0 or "No such container" in result.stderr:
                removed = True
            else:
                errors.append(
                    "could not remove the owned peer sender: "
                    f"{result.stderr.strip() or 'docker rm failed'}"
                )
        stopped = False
        if not removed:
            # Independent cleanup: a container that survived the removal
            # must not keep sending.
            try:
                stopped = subprocess.run(
                    ["docker", "stop", self.name],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                errors.append(f"could not stop the owned peer sender: {exc}")
            else:
                if stopped.returncode == 0 or "No such container" in stopped.stderr:
                    stopped = True
                else:
                    errors.append(
                        "could not stop the owned peer sender: "
                        f"{stopped.stderr.strip() or 'docker stop failed'}"
                    )
        self.started = False
        return {"removed": removed, "stopped": stopped, "errors": errors}

    def close(self) -> dict:
        """Release the sender and report the outcome on stderr."""
        outcome = self.remove()
        for error in outcome["errors"]:
            print(f"peer sender cleanup: {error}", file=sys.stderr)
        return outcome
