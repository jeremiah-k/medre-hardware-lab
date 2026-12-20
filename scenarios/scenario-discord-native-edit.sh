#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): discord-native-edit
#
# Behavior under test (discord adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-discord cb589e94e550, against discord-fake):
#   * the relay's own native edit lands as PATCH
#     /api/v10/channels/{id}/messages/{id} (200, new content in the body),
#     and Discord's echo MESSAGE_UPDATE dispatch carries that content —
#     bot-authored, exactly like real Discord, so the adapter never
#     republishes its own edit;
#   * a HUMAN edit (scripted ingress through the fake's control plane:
#     /control/messages then /control/edit with a third-party author) is the
#     ingress path: the MESSAGE_UPDATE dispatch for the human message with
#     the edited content is what the adapter consumes.
#
# PASS = the PATCH and both MESSAGE_UPDATE dispatches on the FAKE'S
# RECORDED LOG, never from adapter return values. (The probe waits for the
# human edit's admission only to time its exit; the verdict stands on the
# fake's records.)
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

SCENARIO="discord-native-edit"

capture reset_out fake_post "${DISCORD_FAKE_CONTROL_URL}" "/control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the discord fake's log/faults/stores" \
	"${reset_out}"

# =============================================================================
# Act - the probe edits its own baseline message (deliver edit), then
# scripts a human-authored edit through the control plane and waits for
# admission.
# =============================================================================
SC_LOG "act: relay's own edit, then a human edit scripted through the control plane"
capture probe_out athead_run discord "${SCENARIO_DIR}/lib/discord_probe.py" edit \
	--token "${DISCORD_FAKE_TOKEN}" \
	--channel "${DISCORD_FAKE_CHANNEL}" \
	--human-author "${DISCORD_FAKE_HUMAN_AUTHOR}"
((SC_STATUS == 0)) || SC_FAIL "the at-head discord probe failed during the edit drive" \
	"${probe_out}"
athead_facts "${probe_out}"
read -r RELAY_MESSAGE_ID HUMAN_MESSAGE_ID <<<"$(python3 -c \
	'import json, sys; facts = json.loads(sys.argv[1]); print(facts["relay_message_id"], facts["human_message_id"])' \
	"${ATHEAD_PROBE_FACTS}")"
SC_LOG "relay message ${RELAY_MESSAGE_ID} edited; human message ${HUMAN_MESSAGE_ID} edited"

# =============================================================================
# Assert - the PATCH (own edit), the bot-authored echo dispatch and the
# human edit dispatch are all in the recorded log with the pinned contents.
# =============================================================================
capture edit_out fake_assert discord dc-edit \
	"relay_message_id=${RELAY_MESSAGE_ID}" "human_message_id=${HUMAN_MESSAGE_ID}" \
	"edited_text=after edit" "human_text=human edited"
((SC_STATUS == 0)) || SC_FAIL \
	"the native edits did not reach the recorded log in Discord's wire shapes" \
	"${edit_out}" $'\n'"expected PATCH /api/v10/channels/${DISCORD_FAKE_CHANNEL}/messages/${RELAY_MESSAGE_ID} (200, content 'after edit'), the bot-authored MESSAGE_UPDATE echo for it, and a MESSAGE_UPDATE dispatch for human message ${HUMAN_MESSAGE_ID} with content 'human edited'"
SC_PASS "native edits on the wire: relay's own PATCH + echo, human edit dispatched" \
	"${edit_out}"

SC_PASS "discord-native-edit complete" \
	"all assertions read the fake's recorded REST and dispatch logs (GET /control/log); the probe drove the unpatched adapter at its held head"
