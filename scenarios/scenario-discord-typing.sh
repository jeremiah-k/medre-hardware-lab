#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): discord-typing
#
# Behavior under test (discord adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-discord cb589e94e550, against discord-fake):
#   * the UNPATCHED pinned adapter starts against the fake through the lab's
#     delivered wiring — REST via the https://discord.com redirect (extra_hosts
#     -> the TLS front, lab CA trusted) and the gateway over the fake's
#     advertised ws://discord-fake:18081;
#   * a relay-identity typing pulse travels as exactly one POST
#     /api/v10/channels/{id}/typing wire call, answered 204.
#
# PASS = the typing route recorded once with that exact decoded path and
# status on the FAKE'S RECORDED LOG (GET /control/log), never from adapter
# return values. The probe (scenarios/lib/discord_probe.py) only drives.
# =============================================================================
set -euo pipefail
SC_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
while [[ ${SC_REPO_ROOT} != / && ! -d ${SC_REPO_ROOT}/scenarios/lib ]]; do
	SC_REPO_ROOT="$(dirname "${SC_REPO_ROOT}")"
done
[[ -d ${SC_REPO_ROOT}/scenarios/lib ]] ||
	{ echo "FATAL: cannot locate scenarios/lib above ${BASH_SOURCE[0]}" >&2; exit 1; }
# shellcheck source=/dev/null
source "${SC_REPO_ROOT}/scenarios/lib/common.sh"
# shellcheck source=/dev/null
source "${SC_REPO_ROOT}/scenarios/lib/fake_legs.sh"

require_fake_leg "${DISCORD_FAKE_SERVICE}" "${DISCORD_FAKE_CONTROL_URL}/control/state"
athead_require_checkouts medre-adapter-discord

SCENARIO="discord-typing"

capture reset_out fake_post "${DISCORD_FAKE_CONTROL_URL}" "/control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the discord fake's log/faults/stores" \
	"${reset_out}"

# =============================================================================
# Act - drive the pinned adapter: one relay-identity typing pulse for the
# allowlisted channel (TypingUpdate -> POST /channels/{id}/typing).
# =============================================================================
SC_LOG "act: typing pulse for channel ${DISCORD_FAKE_CHANNEL} through the pinned adapter"
capture probe_out athead_run discord "${SCENARIO_DIR}/lib/discord_probe.py" typing \
	--token "${DISCORD_FAKE_TOKEN}" \
	--channel "${DISCORD_FAKE_CHANNEL}" \
	--human-author "${DISCORD_FAKE_HUMAN_AUTHOR}"
((SC_STATUS == 0)) || SC_FAIL "the at-head discord probe failed during the typing drive" \
	"${probe_out}"

# =============================================================================
# Assert - exactly one trigger_typing REST route recorded: POST, the decoded
# /api/v10 path for the allowlisted channel, answered 204.
# =============================================================================
capture typing_out fake_assert discord dc-rest \
	"route=trigger_typing" "method=POST" "status=204" \
	"path=/api/v10/channels/${DISCORD_FAKE_CHANNEL}/typing"
((SC_STATUS == 0)) || SC_FAIL \
	"no typing pulse in the recorded REST log" \
	"${typing_out}" $'\n'"expected exactly one POST /api/v10/channels/${DISCORD_FAKE_CHANNEL}/typing entry answered 204"
SC_PASS "typing relayed on the wire: one POST /channels/{id}/typing answered 204" \
	"${typing_out}"

SC_PASS "discord-typing complete" \
	"all assertions read the fake's recorded REST log (GET /control/log); the probe drove the unpatched adapter at its held head through the lab redirect"
