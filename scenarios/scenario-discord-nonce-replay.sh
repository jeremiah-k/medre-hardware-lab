#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): discord-nonce-replay
#
# Behavior under test (discord adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-discord cb589e94e550, against discord-fake):
#   * the pinned adapter scopes its enforce_nonce to the rendered content:
#     the SAME rendered result delivered twice sends two POST
#     /api/v10/channels/{id}/messages wire calls carrying the ONE nonce;
#   * the fake's (channel, nonce) dedupe answers the replay with the
#     ORIGINAL message id (deduped=true on the second record), so exactly
#     one stored message backs the pair;
#   * a changed body under the same event id mints a fresh nonce and a
#     fresh message (deduped=false, different id).
#
# PASS = three nonce-carrying create_message records with the dedupe
# pattern [false, true, false], replay = original id, and message_count=2
# in the fake's control state — all read from the FAKE'S records.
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

SCENARIO="discord-nonce-replay"

capture reset_out fake_post "${DISCORD_FAKE_CONTROL_URL}" "/control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the discord fake's log/faults/stores" \
	"${reset_out}"

# =============================================================================
# Act - the probe delivers the same rendered result twice (the nonce
# replay), then a changed body under the same event id.
# =============================================================================
SC_LOG "act: same result delivered twice (nonce replay), then a changed body"
capture probe_out athead_run discord "${SCENARIO_DIR}/lib/discord_probe.py" nonce-replay \
	--token "${DISCORD_FAKE_TOKEN}" \
	--channel "${DISCORD_FAKE_CHANNEL}" \
	--human-author "${DISCORD_FAKE_HUMAN_AUTHOR}"
((SC_STATUS == 0)) || SC_FAIL "the at-head discord probe failed during the nonce-replay drive" \
	"${probe_out}"

# =============================================================================
# Assert - the fake's dedupe pattern on the recorded REST log and the
# control state's stored-message count.
# =============================================================================
capture nonce_out fake_assert discord dc-nonce-replay
((SC_STATUS == 0)) || SC_FAIL \
	"the nonce replay did not dedupe in the fake's recorded REST log" \
	"${nonce_out}" $'\n'"expected three nonce-carrying create_message records with deduped=[false, true, false], records[0].message_id == records[1].message_id (replay answers the original id), records[2] a fresh id, and control-state message_count=2"
SC_PASS "nonce replay deduped on the wire: replay answered with the original id, changed body minted fresh" \
	"${nonce_out}"

SC_PASS "discord-nonce-replay complete" \
	"all assertions read the fake's recorded REST log and control state (GET /control/log, GET /control/state); the probe drove the unpatched adapter at its held head"
