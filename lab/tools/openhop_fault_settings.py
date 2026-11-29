"""Publish complete fault settings for the lab's live proxy.

The published file is private to the operator (mode 0600), and the proxy
process that reads it may run as a different identity: compose.yaml
passes ``${LAB_UID:-1000}`` to the fault service. The access contract of
``openhop_config_access`` therefore applies to this file as well: it is
made readable for the proxy identity with a named-reader ACL entry, and
a refusal states the identity mismatch and the remedy.
"""

import json
import os
import sys
import uuid
from pathlib import Path
from tempfile import NamedTemporaryFile

from openhop_config_access import AccessRefused, ensure_fault_settings_readable


def write_fault(path: Path, fault: dict) -> None:
    """Publish the fault settings, readable by the proxy process.

    Arming a fault refuses when the proxy cannot read the file: a case
    that cannot arm must not look like a case that ran. Clearing a fault
    never refuses: the clear must always reach the proxy.
    """
    payload = dict(fault)
    if payload.get("stall_server_to_client_on_request"):
        payload["request_stall_generation"] = uuid.uuid4().hex
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(payload, stream, sort_keys=True)
            stream.write("\n")
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    try:
        ensure_fault_settings_readable(path)
    except AccessRefused as exc:
        if payload:
            raise
        print(f"fault settings cleared without the proxy grant: {exc}", file=sys.stderr)
