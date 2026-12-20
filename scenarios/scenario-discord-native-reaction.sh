#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): discord-native-reaction
#
# Behavior under test (discord adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-discord cb589e94e550, against discord-fake):
#   * a reaction on a native message travels as PUT
#     /api/v10/channels/{id}/messages/{id}/reactions/{emoji}/@me;
#   * a CUSTOM emoji travels in Discord's REST name:id form
#     (medrelab:900000000000000301 — never the raw <:name:id> mention the
#     renderer carries);
#   * a unicode emoji (🚀) rides the same route unchanged;
#   * the fake echoes the actor's own add as a MESSAGE_REACTION_ADD dispatch
#     with the split emoji payload {id, name, animated: false}.
#
# PASS = all of the above on the FAKE'S RECORDED LOG (REST + dispatch
# kinds), never from adapter return values.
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

SCENARIO="discord-native-reaction"

capture reset_out fake_post "${DISCORD_FAKE_CONTROL_URL}" "/control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the discord fake's log/faults/stores" \
	"${reset_out}"

# =============================================================================
# Act - the probe sends one baseline text (its stored message is the reaction
# target), then delivers the custom-emoji mention reaction and the unicode
# reaction for that native message.
# =============================================================================
SC_LOG "act: baseline send + custom-emoji name:id and unicode reactions"
capture probe_out athead_run discord "${SCENARIO_DIR}/lib/discord_probe.py" reaction \
	--token "${DISCORD_FAKE_TOKEN}" \
	--channel "${DISCORD_FAKE_CHANNEL}" \
	--human-author "${DISCORD_FAKE_HUMAN_AUTHOR}"
((SC_STATUS == 0)) || SC_FAIL "the at-head discord probe failed during the reaction drive" \
	"${probe_out}"
athead_facts "${probe_out}"
MESSAGE_ID="$(python3 -c 'import json, sys; print(json.loads(sys.argv[1])["message_id"])' \
	"${ATHEAD_PROBE_FACTS}")"
SC_LOG "the baseline send stored native message ${MESSAGE_ID}"

# =============================================================================
# Assert - the custom emoji hit the wire as name:id on the pinned message,
# the unicode emoji rode the same route, and the echo dispatch carries the
# split emoji payload.
# =============================================================================
capture reaction_out fake_assert discord dc-reaction \
	"channel=${DISCORD_FAKE_CHANNEL}" "message_id=${MESSAGE_ID}" \
	"custom_rest=medrelab:900000000000000301" "unicode=🚀"
((SC_STATUS == 0)) || SC_FAIL \
	"the reactions did not reach the recorded log in Discord's wire shapes" \
	"${reaction_out}" $'\n'"expected PUT /api/v10/channels/${DISCORD_FAKE_CHANNEL}/messages/${MESSAGE_ID}/reactions/medrelab:900000000000000301/@me (204), the 🚀 form on the same route (204), and a MESSAGE_REACTION_ADD echo with emoji {id: 900000000000000301, name: medrelab, animated: false}"
SC_PASS "native reactions relayed on the wire: custom emoji as name:id REST form + unicode form + MESSAGE_REACTION_ADD echo" \
	"${reaction_out}"

SC_PASS "discord-native-reaction complete" \
	"all assertions read the fake's recorded REST and dispatch logs (GET /control/log); the probe drove the unpatched adapter at its held head"
