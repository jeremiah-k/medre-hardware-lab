#!/usr/bin/env bash
# =============================================================================
# Scenario (wave-2 matrix qualification): native TYPING relay over the
# existing matrix leg
#
# Behavior under test (core typing supervision + matrix adapter at the pins
# in sources.lock.json: medre 31cdb5bf, medre-adapter-matrix acd3125d):
#   * Alice (human) sets a typing indicator in the SOURCE bridge room
#     (#lab-bridge ch0) through the standard client-server typing API
#     (PUT /_matrix/client/v3/rooms/{roomId}/typing/{userId}).
#   * The matrix adapter's ephemeral TypingNoticeEvent callback publishes a
#     TypingSnapshot (bot self-filtered) into the core's TypingLeasePool;
#     the pool's lease lifetime is the snapshot default = MAX_TYPING_SECONDS
#     = 30s (core contracts/typing.py: the adapter never extends it).
#   * A forward_typing route relays the activity to the DEST bridge room
#     (#lab-bridge-ch2) as the RELAY identity: the matrix adapter's
#     send_typing issues PUT /_matrix/client/v3/rooms/{roomId}/typing/{bot}
#     with timeout in ms, so Synapse's room ephemeral m.typing membership
#     lists @medre:lab.test in ch2 - the relay user, never a puppet of
#     alice (TypingUpdate "never identifies the original actors as the
#     native sending account").
#   * The pool refreshes the positive indicator on its 5s refresh cadence
#     and emits an EXPLICIT clear (TypingUpdate timeout 0 -> typing false)
#     when the 30s lease expires; Synapse's own per-PUT timeout ends the
#     indicator at the same bound. Either path is the lease ending.
#
# PASS = all of: m.typing appears for @medre:lab.test in the DEST room
# (bounded), alice's own mxid is never listed there (no puppeting), the
# SOURCE room never lists the bot (no self-echo into the source channel),
# and the DEST indicator is gone after the lease bound (bounded).
# Typing is transient: the pool stores NO durable evidence, so every
# assertion here reads only Synapse's client-server API (no medre state).
#
# RIG REQUIREMENT: this scenario needs one forward_typing route in the
# medre-normal runtime config. The committed template ships it as the
# typing_only same-adapter form (route typing-bridge, #lab-bridge ->
# #lab-bridge-ch2). If the generated runtime config lacks the route the
# scenario SKIPs with the exact wiring block; see lab/scenarios/README-wave2.md.
# Edit/delete scenarios need NO such route.
# =============================================================================
set -euo pipefail
# The suite lib lives in <repo-root>/scenarios/lib. This script may sit in
# scenarios/ (runner contract) or lab/scenarios/ (wave-2 staging); resolve
# the repo root by walking up to the directory that owns scenarios/lib.
SC_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
while [[ ${SC_REPO_ROOT} != / && ! -d ${SC_REPO_ROOT}/scenarios/lib ]]; do
	SC_REPO_ROOT="$(dirname "${SC_REPO_ROOT}")"
done
[[ -d ${SC_REPO_ROOT}/scenarios/lib ]] ||
	{ echo "FATAL: cannot locate scenarios/lib above ${BASH_SOURCE[0]}" >&2; exit 1; }
# shellcheck source=/dev/null
source "${SC_REPO_ROOT}/scenarios/lib/common.sh"
# shellcheck source=/dev/null
source "${SC_REPO_ROOT}/scenarios/lib/normal_lib.sh"
# medre_lib.sh is intentionally NOT sourced: typing is transient by design
# (no canonical rows, no native refs), so this scenario never reads medre
# state and every assertion targets the Synapse client-server API.

require_normal_rig
resolve_bridge_rooms

SCENARIO="matrix-typing"
SOURCE_ROOM="${ROOM_BRIDGE_CH0_ID}"
DEST_ROOM="${ROOM_BRIDGE_CH2_ID}"
[[ -n ${DEST_ROOM} ]] ||
	SC_SKIP "#lab-bridge-ch2 unresolved (the typing destination room)" \
		"publish ROOM_BRIDGE_CH2_ALIAS in lab/state/scenario.env (provision.py joins alice to it)"
BOT_MXID="${MEDRE_NORMAL_BOT_MXID}"

# --- Bounded waits (stated; wait_until retries every 2s, no sleeps in acts) --
# Appearance bound: adapter sync + ephemeral callback + pool poll are all
# event-driven; 45s covers matrix leg slack seen by the suite (MATRIX_WAIT
# is 90s for content delivery; typing is strictly lighter).
TYPING_APPEAR_SECONDS="${TYPING_APPEAR_SECONDS:-45}"
# The relayed lease is the 30s snapshot lifetime (MAX_TYPING_SECONDS at the
# pinned core, never extended by the adapter). Clear bound after appearance:
# 30s lease + 5s pool refresh cadence + bounded slack. The clear is observed
# on the INCREMENTAL /sync stream (since-token long-poll): a fresh no-since
# sync on this Synapse build returns a stale typing membership after the
# clear (measured 2026-12-20: the relay's explicit clear EDU arrives at the
# 30s lease bound on the live stream while no-since syncs keep reporting the
# old membership minutes later), so the presence/puppet reads use a fresh
# sync only while the indicator is live and the clear read waits on EDUs.
TYPING_CLEAR_SECONDS="${TYPING_CLEAR_SECONDS:-45}"
# Source-room no-echo check is a single membership read; bounded retry only
# covers transport blips.
TYPING_SOURCE_ECHO_SECONDS="${TYPING_SOURCE_ECHO_SECONDS:-20}"

# --- Typing config gate -------------------------------------------------------
# The typing relay exists only when a forward_typing route is configured:
# the core binds ctx.publish_typing only then (core contracts/adapter.py),
# and the runtime builder constructs the TypingRelay only from
# forward_typing routes (core runtime/builder.py). Any LIVE forward_typing
# route must name only typing-capable adapters (builder raises otherwise),
# which in this rig means matrix-only: radio-c/lxmf0 are not TypingSender
# ports. Read the GENERATED runtime config (the one mounted into
# medre-normal); the committed template ships the route in the typing_only
# same-adapter form, and the generated copy inherits it.
GENERATED_CONFIG="${LAB_ROOT}/lab/state/config/medre-normal.yaml"
if [[ ! -f ${GENERATED_CONFIG} ]] || ! grep -q 'forward_typing: true' \
	"${GENERATED_CONFIG}" 2>/dev/null; then
	SC_SKIP "typing relay not configured in the running medre-normal runtime" \
		"REQUIREMENT FOR THE RIG: one forward_typing route in lab/config/medre-normal.yaml, then bring-up (lab/up.sh --normal). The committed template ships it (typing_only: true):" $'\n'"  typing-bridge:" $'\n'"    source_adapters: [\"medre\"]" $'\n'"    dest_adapters: [\"medre\"]" $'\n'"    directionality: source_to_dest" $'\n'"    source_room: \"__ROOM_BRIDGE__\"" $'\n'"    dest_channel: \"__ROOM_BRIDGE_CH2__\"" $'\n'"    forward_typing: true" $'\n'"    typing_only: true" $'\n'"(a same-adapter route is legal ONLY as typing_only: distinct rooms, no context_map; only typing-capable adapters may appear: radio-c/lxmf0 would fail runtime startup)"
fi
SC_LOG "typing relay configured: forward_typing route present in the generated runtime"

# --- Alice's typing act (standard client-server typing API) -------------------
# One PUT as alice in the SOURCE room; timeout 30s matches the relayed
# snapshot lease. The m.typing content itself is ephemeral (never a room
# timeline event), so observation polls /sync room-scoped ephemeral.
ALICE_TOKEN_PROBE="$(lib_py mx_user.py token "${HUMAN_ALICE_LOCALPART}" | tr -d '"')"
[[ -n ${ALICE_TOKEN_PROBE} && ${ALICE_TOKEN_PROBE} != "null" ]] ||
	SC_SKIP "no token for ${HUMAN_ALICE_LOCALPART}" "the rig must provision @alice (scenarios/README.md)"

matrix_typing_put() { # LOCALPART ROOM_ID TIMEOUT_SECONDS -> JSON on stdout
	tools_exec python3 -c '
import json, sys, urllib.parse
sys.path.insert(0, "/scenarios/lib")
from lab_env import matrix_request
from mx_user import user_token

localpart, room_id, seconds = sys.argv[1], sys.argv[2], int(sys.argv[3])
token = user_token(localpart)
who = matrix_request("GET", "/_matrix/client/v3/account/whoami", token)
sender = who.json().get("user_id")
quoted_room = urllib.parse.quote(room_id, safe="")
quoted_user = urllib.parse.quote(sender or "", safe="")
response = matrix_request(
    "PUT",
    f"/_matrix/client/v3/rooms/{quoted_room}/typing/{quoted_user}",
    token,
    {"typing": True, "timeout": seconds * 1000},
)
ok = response.status_code == 200
print(json.dumps({
    "ok": ok,
    "status": response.status_code,
    "sender": sender,
    "room": room_id,
    "timeout_seconds": seconds,
    "error": None if ok else response.text[:300],
}))
sys.exit(0 if ok else 1)
' "$1" "$2" "$3"
}

matrix_typing_membership() { # LOCALPART READER_ROOM EXPECT_MXID PRESENT_OR_ABSENT
	tools_exec python3 -c '
import json, sys, urllib.parse
sys.path.insert(0, "/scenarios/lib")
from lab_env import matrix_request
from mx_user import user_token

localpart, room_id, expect, want = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
token = user_token(localpart)
who = matrix_request("GET", "/_matrix/client/v3/account/whoami", token)
reader = who.json().get("user_id")
room_filter = json.dumps({
    "room": {
        "rooms": [room_id],
        "ephemeral": {"limit": 1},
        "timeline": {"limit": 1},
    },
})
response = matrix_request(
    "GET",
    "/_matrix/client/v3/sync",
    token,
    params={"filter": room_filter, "timeout": "0", "set_presence": "offline"},
)
if response.status_code != 200:
    print(json.dumps({"ok": False, "error": f"sync failed: {response.status_code} {response.text[:200]}"}))
    sys.exit(1)
join = response.json().get("rooms", {}).get("join", {}).get(room_id, {})
events = [e for e in join.get("ephemeral", {}).get("events", []) if e.get("type") == "m.typing"]
users = events[-1].get("content", {}).get("user_ids", []) if events else []
present = expect in users
ok = present if want == "present" else not present
print(json.dumps({
    "ok": ok,
    "reader": reader,
    "room": room_id,
    "user_ids": users,
    "expect": expect,
    "want": want,
}))
	sys.exit(0 if ok else 1)
' "$1" "$2" "$3" "$4"
}

matrix_typing_clear_watch() { # LOCALPART READER_ROOM EXPECT_MXID BOUND_SECONDS
	# Wait out the lease on the INCREMENTAL /sync stream: initial sync for a
	# since token, then long-poll until a DEST m.typing EDU no longer lists
	# expect. A fresh no-since sync per poll would report the STALE pinned
	# membership on this Synapse build, so the clear must be read from the
	# EDU stream itself. Same assertion, same bound, correct instrument.
	tools_exec python3 -c '
import json, sys, time
sys.path.insert(0, "/scenarios/lib")
from lab_env import matrix_request
from mx_user import user_token

localpart, room_id, expect, bound = sys.argv[1], sys.argv[2], sys.argv[3], float(sys.argv[4])
token = user_token(localpart)
who = matrix_request("GET", "/_matrix/client/v3/account/whoami", token)
reader = who.json().get("user_id")
room_filter = json.dumps({
    "room": {
        "rooms": [room_id],
        "ephemeral": {"limit": 1},
        "timeline": {"limit": 1},
    },
})
response = matrix_request(
    "GET",
    "/_matrix/client/v3/sync",
    token,
    params={"filter": room_filter, "timeout": "0", "set_presence": "offline"},
)
if response.status_code != 200:
    print(json.dumps({"ok": False, "error": f"sync failed: {response.status_code} {response.text[:200]}"}))
    sys.exit(1)
since = response.json().get("next_batch")
start = time.monotonic()
observed = []
last = None
cleared_at = None
while time.monotonic() - start < bound:
    remaining = bound - (time.monotonic() - start)
    poll_ms = max(1000, min(30000, int(remaining * 1000)))
    response = matrix_request(
        "GET",
        "/_matrix/client/v3/sync",
        token,
        params={
            "filter": room_filter,
            "since": since,
            "timeout": str(poll_ms),
            "set_presence": "offline",
        },
    )
    if response.status_code != 200:
        print(json.dumps({"ok": False, "error": f"sync failed: {response.status_code} {response.text[:200]}"}))
        sys.exit(1)
    body = response.json()
    since = body.get("next_batch", since)
    join = body.get("rooms", {}).get("join", {}).get(room_id, {})
    for event in join.get("ephemeral", {}).get("events", []):
        if event.get("type") != "m.typing":
            continue
        users = event.get("content", {}).get("user_ids", [])
        stamp = round(time.monotonic() - start, 1)
        if users != last:
            observed.append({"t_seconds": stamp, "user_ids": users})
            last = users
        if expect not in users:
            cleared_at = stamp
            break
    if cleared_at is not None:
        break
ok = cleared_at is not None
print(json.dumps({
    "ok": ok,
    "reader": reader,
    "room": room_id,
    "expect": expect,
    "want": "absent",
    "observed_on": "incremental /sync stream (since-token long-poll)",
    "cleared_at_seconds": cleared_at,
    "bound_seconds": bound,
    "observed": observed,
}))
sys.exit(0 if ok else 1)
' "$1" "$2" "$3" "$4"
}

# =============================================================================
# Act 1 - alice types in the SOURCE room.
# =============================================================================
SC_LOG "act 1: ${HUMAN_ALICE_LOCALPART} sets typing in the source room"
capture put_out matrix_typing_put "${HUMAN_ALICE_LOCALPART}" "${SOURCE_ROOM}" 30
((SC_STATUS == 0)) || SC_FAIL "alice typing PUT failed" "${put_out}"
SC_PASS "alice typing PUT accepted (standard client-server typing API)" \
	"${put_out}"

# =============================================================================
# Assert 1 - the relay user is typing in the DEST room (right room, right
# user, no puppeting of the human).
# =============================================================================
if wait_until "${TYPING_APPEAR_SECONDS}" \
	matrix_typing_membership "${HUMAN_ALICE_LOCALPART}" "${DEST_ROOM}" \
	"${BOT_MXID}" "present"; then
	capture present_out matrix_typing_membership \
		"${HUMAN_ALICE_LOCALPART}" "${DEST_ROOM}" "${BOT_MXID}" "present"
	SC_PASS "m.typing reaches Synapse: relay identity ${BOT_MXID} listed in the DEST room" \
		"${present_out}"
else
	capture present_out matrix_typing_membership \
		"${HUMAN_ALICE_LOCALPART}" "${DEST_ROOM}" "${BOT_MXID}" "present"
	SC_FAIL "no m.typing for the relay identity in the DEST room within ${TYPING_APPEAR_SECONDS}s" \
		"expected ${BOT_MXID} in ${DEST_ROOM} ephemeral membership (route grants typing from the SOURCE room)" $'\n'"last observation: ${present_out}"
fi

# =============================================================================
# Assert 2 - no puppeting: alice's own mxid must never ride the relayed
# indicator, and the SOURCE room must never list the bot (no self-echo into
# the source channel; the pool excludes the self-destination by design).
# =============================================================================
capture puppet_out matrix_typing_membership \
	"${HUMAN_ALICE_LOCALPART}" "${DEST_ROOM}" \
	"@${HUMAN_ALICE_LOCALPART}:${LAB_SERVER_NAME}" "absent"
((SC_STATUS == 0)) ||
	SC_FAIL "alice's own mxid is listed in the DEST room typing membership (puppeting)" \
		"${puppet_out}"
SC_PASS "no puppeting: only the relay identity rides the DEST indicator" \
	"${puppet_out}"

if wait_until "${TYPING_SOURCE_ECHO_SECONDS}" \
	matrix_typing_membership "${HUMAN_ALICE_LOCALPART}" "${SOURCE_ROOM}" \
	"${BOT_MXID}" "absent"; then
	capture source_out matrix_typing_membership \
		"${HUMAN_ALICE_LOCALPART}" "${SOURCE_ROOM}" "${BOT_MXID}" "absent"
	SC_PASS "right room: the SOURCE room never lists the relay identity (no self-echo)" \
		"${source_out}"
else
	capture source_out matrix_typing_membership \
		"${HUMAN_ALICE_LOCALPART}" "${SOURCE_ROOM}" "${BOT_MXID}" "absent"
	SC_FAIL "the relay echoed typing back into the SOURCE room (self-destination exclusion violated)" \
		"${source_out}"
fi

# =============================================================================
# Assert 3 - the indicator stops when the lease ends (30s snapshot lifetime;
# the pool emits an explicit clear and Synapse's per-PUT timeout ends the
# indicator at the same bound - either path is the lease ending). The clear
# is read from the incremental /sync EDU stream: a fresh no-since sync pins
# the stale membership on this Synapse build long after the clear EDU fired.
# =============================================================================
capture clear_out matrix_typing_clear_watch \
	"${HUMAN_ALICE_LOCALPART}" "${DEST_ROOM}" "${BOT_MXID}" "${TYPING_CLEAR_SECONDS}"
if ((SC_STATUS == 0)); then
	SC_PASS "lease ended: DEST indicator stopped within the stated ${TYPING_CLEAR_SECONDS}s bound (30s snapshot lease + refresh cadence)" \
		"${clear_out}"
else
	SC_FAIL "the DEST indicator did not stop within ${TYPING_CLEAR_SECONDS}s of appearance (30s lease + 5s refresh)" \
		"expected ${BOT_MXID} gone from ${DEST_ROOM} membership after the lease bound" $'\n'"observations: ${clear_out}"
fi

SC_PASS "matrix-typing complete" \
	"transient by design: no durable evidence written (pool stores nothing), all reads were Synapse client-server API"
