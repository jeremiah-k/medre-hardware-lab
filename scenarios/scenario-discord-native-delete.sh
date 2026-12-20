#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): discord-native-delete
#
# Behavior under test (discord adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-discord cb589e94e550, against discord-fake):
#   * the relay's own native delete lands as DELETE
#     /api/v10/channels/{id}/messages/{id} (204), and Discord's echo
#     MESSAGE_DELETE dispatch names the relay's own message (authorless,
#     exactly like real Discord, so it is held against the outstanding
#     claim and never republished);
#   * a FOREIGN delete (scripted ingress through the fake's control plane:
#     /control/messages then /control/delete) is the ingress path: the
#     MESSAGE_DELETE dispatch for the foreign message is what the adapter
#     consumes.
#
# PASS = the DELETE and both MESSAGE_DELETE dispatches on the FAKE'S
# RECORDED LOG, never from adapter return values.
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

SCENARIO="discord-native-delete"

capture reset_out fake_post "${DISCORD_FAKE_CONTROL_URL}" "/control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the discord fake's log/faults/stores" \
	"${reset_out}"

# =============================================================================
# Act - the probe deletes its own baseline message (deliver delete), then
# scripts a foreign-authored delete through the control plane and waits for
# admission.
# =============================================================================
SC_LOG "act: relay's own delete, then a foreign delete scripted through the control plane"
capture probe_out athead_run discord "${SCENARIO_DIR}/lib/discord_probe.py" delete \
	--token "${DISCORD_FAKE_TOKEN}" \
	--channel "${DISCORD_FAKE_CHANNEL}" \
	--human-author "${DISCORD_FAKE_HUMAN_AUTHOR}"
((SC_STATUS == 0)) || SC_FAIL "the at-head discord probe failed during the delete drive" \
	"${probe_out}"
athead_facts "${probe_out}"
read -r RELAY_MESSAGE_ID FOREIGN_MESSAGE_ID <<<"$(python3 -c \
	'import json, sys; facts = json.loads(sys.argv[1]); print(facts["relay_message_id"], facts["foreign_message_id"])' \
	"${ATHEAD_PROBE_FACTS}")"
SC_LOG "relay message ${RELAY_MESSAGE_ID} deleted; foreign message ${FOREIGN_MESSAGE_ID} deleted"

# =============================================================================
# Assert - the DELETE (own), the authorless echo dispatch and the foreign
# delete dispatch are all in the recorded log.
# =============================================================================
capture delete_out fake_assert discord dc-delete \
	"channel=${DISCORD_FAKE_CHANNEL}" \
	"relay_message_id=${RELAY_MESSAGE_ID}" "foreign_message_id=${FOREIGN_MESSAGE_ID}"
((SC_STATUS == 0)) || SC_FAIL \
	"the native deletes did not reach the recorded log in Discord's wire shapes" \
	"${delete_out}" $'\n'"expected DELETE /api/v10/channels/${DISCORD_FAKE_CHANNEL}/messages/${RELAY_MESSAGE_ID} (204), a MESSAGE_DELETE echo naming it, and a MESSAGE_DELETE dispatch for foreign message ${FOREIGN_MESSAGE_ID}"
SC_PASS "native deletes on the wire: relay's own DELETE + echo, foreign delete dispatched" \
	"${delete_out}"

SC_PASS "discord-native-delete complete" \
	"all assertions read the fake's recorded REST and dispatch logs (GET /control/log); the probe drove the unpatched adapter at its held head"
