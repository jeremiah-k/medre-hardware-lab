#!/usr/bin/env python3
"""One-shot proof of the lab-only discord.com REST redirect.

Run inside the ``discord-redirect-probe`` compose one-shot (profile
``discord-redirect``), which carries the exact consumer-side wiring a
discord adapter container needs:

  * ``extra_hosts: discord.com -> 10.230.0.10`` (the discord-tls-front's
    pinned address), and
  * the lab CA mounted into the system trust store
    (``/usr/local/share/ca-certificates`` + ``update-ca-certificates``).

The adapter never configures a REST base: hikari pins it to
``https://discord.com/api/v10`` (impl/urls.py) and the adapter never
passes ``rest_url`` (session.py). This probe dials that same pinned URL
with the system trust store (no certifi bundle) exactly like the
adapter's aiohttp, and asserts the response came from the lab's fake
rather than the real API or a TLS failure.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

# Unauthenticated gateway-bootstrap GET: the fake answers its own 401
# shape; the real API would answer {"message": "401: Unauthorized"} and a
# broken redirect would surface as a TLS or connection error.
PROBE_URL = "https://discord.com/api/v10/gateway/bot"
EXPECTED_STATUS = 401
EXPECTED_MESSAGE = "Unauthorized"  # the fake's exact body, set by fake_discord.py


def main() -> int:
    request = urllib.request.Request(PROBE_URL, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            body = response.read().decode()
            status = response.status
    except urllib.error.HTTPError as error:
        body = error.read().decode()
        status = error.code
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        print(f"FAIL: the redirect path failed before an HTTP answer: {error!r}")
        print("  (hosts mapping, TLS front or fake not up, or CA not trusted)")
        return 1
    detail = {}
    try:
        detail = json.loads(body)
    except json.JSONDecodeError:
        pass
    if status != EXPECTED_STATUS or detail.get("message") != EXPECTED_MESSAGE:
        print(f"FAIL: unexpected answer from https://discord.com: {status} {body!r}")
        print("  (a real API answer or a non-fake endpoint is behind the name)")
        return 1
    print("PROBE OK: https://discord.com/api/v10 served by the lab discord fake")
    print(f"  status {status} message {detail.get('message')!r} over the lab CA")
    return 0


if __name__ == "__main__":
    sys.exit(main())
