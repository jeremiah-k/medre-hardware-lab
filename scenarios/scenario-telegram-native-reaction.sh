#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): telegram-native-reaction
#
# Behavior under test (telegram adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-telegram a22245417d54, against telegram-fake):
#   * a relay-identity reaction for a native message travels as exactly one
#     setMessageReaction wire call: the allowlisted (plain) chat, the pinned
#     native message id, and the emoji in Telegram's JSON shape
#     [{"type": "emoji", "emoji": "👍"}].
#
# PASS = the above, asserted from the FAKE'S RECORDED WIRE LOG
# (GET /__control/log), never from adapter return values. The probe
# (scenarios/lib/telegram_probe.py) only drives the adapter.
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

require_fake_leg "${TELEGRAM_FAKE_SERVICE}" "${TELEGRAM_FAKE_URL}/__control/state"
athead_require_checkouts medre-adapter-telegram

SCENARIO="telegram-native-reaction"

capture reset_out fake_post "${TELEGRAM_FAKE_URL}" "/__control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the telegram fake's log/scripts/queue" \
	"${reset_out}"

# =============================================================================
# Act - drive the pinned adapter: one reaction for native message 555 in the
# plain chat (RenderingResult metadata -> setMessageReaction on the wire).
# =============================================================================
SC_LOG "act: reaction for message 555 in ${TELEGRAM_FAKE_CHAT} through the pinned adapter"
capture probe_out athead_run telegram "${SCENARIO_DIR}/lib/telegram_probe.py" reaction \
	--token "${TELEGRAM_FAKE_TOKEN}" \
	--chat="${TELEGRAM_FAKE_CHAT}" \
	--address="${TELEGRAM_FAKE_ADDRESS}" \
	--topic "${TELEGRAM_FAKE_TOPIC}"
((SC_STATUS == 0)) || SC_FAIL "the at-head telegram probe failed during the reaction drive" \
	"${probe_out}"

# =============================================================================
# Assert - exactly one setMessageReaction attempt, answered 200, carrying the
# chat, the native message id and the emoji JSON shape.
# =============================================================================
capture reaction_out fake_assert telegram tg-reaction \
	"chat=${TELEGRAM_FAKE_CHAT}" "message_id=555" "emoji=👍"
((SC_STATUS == 0)) || SC_FAIL \
	"no native reaction in the recorded wire log" \
	"${reaction_out}" $'\n'"expected exactly one setMessageReaction entry: status 200, chat_id=${TELEGRAM_FAKE_CHAT}, message_id=555, reaction=[{\"type\": \"emoji\", \"emoji\": \"👍\"}]"
SC_PASS "native reaction relayed on the wire: one setMessageReaction (👍) for message 555" \
	"${reaction_out}"

SC_PASS "telegram-native-reaction complete" \
	"all assertions read the fake's recorded wire log (GET /__control/log); the probe drove the adapter at its held head"
