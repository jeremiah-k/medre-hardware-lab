#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): telegram-native-edit
#
# Behavior under test (telegram adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-telegram a22245417d54, against telegram-fake):
#   * a native edit arrives as a queued edited_message update (the fake's
#     builder emits exactly the fields the admission gates read: chat type,
#     nonempty text, non-bot sender, edit_date, the topic thread);
#   * the pinned adapter consumes it and the CONFIRMING POLL is the wire
#     proof: under Telegram's offset contract a getUpdates with
#     offset = update_id + 1 only advances after the adapter's edit
#     admission returned, so that poll proves the edit completed;
#   * the confirming poll is the session's long-poll shape (timeout=20,
#     allowed_updates ["message","edited_message","message_reaction"]).
#
# PASS = the confirming offset poll recorded AND no update left queued
# (control state), asserted from the FAKE'S recorded log + control state.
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

SCENARIO="telegram-native-edit"

capture reset_out fake_post "${TELEGRAM_FAKE_URL}" "/__control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the telegram fake's log/scripts/queue" \
	"${reset_out}"

# =============================================================================
# Act - the probe starts the adapter, queues one edited_message update
# through the fake's control plane (builder fields the admission gates read)
# and waits for the durable admission boundary.
# =============================================================================
SC_LOG "act: queueing an edited_message update for the pinned adapter to consume"
capture probe_out athead_run telegram "${SCENARIO_DIR}/lib/telegram_probe.py" edit \
	--token "${TELEGRAM_FAKE_TOKEN}" \
	--chat="${TELEGRAM_FAKE_CHAT}" \
	--address="${TELEGRAM_FAKE_ADDRESS}" \
	--topic "${TELEGRAM_FAKE_TOPIC}"
((SC_STATUS == 0)) || SC_FAIL "the at-head telegram probe failed during the edit drive" \
	"${probe_out}"
athead_facts "${probe_out}"
UPDATE_ID="$(python3 -c 'import json, sys; print(json.loads(sys.argv[1])["update_id"])' \
	"${ATHEAD_PROBE_FACTS}")"
SC_LOG "the fake assigned update_id ${UPDATE_ID} to the queued edit"

# =============================================================================
# Assert - the confirming poll (offset = update_id + 1) is in the recorded
# wire log with the long-poll shape, and the queued update is consumed.
# =============================================================================
capture confirm_out fake_assert telegram tg-edit-confirm "update_id=${UPDATE_ID}"
((SC_STATUS == 0)) || SC_FAIL \
	"the consumed edit has no confirming getUpdates offset in the recorded wire log" \
	"${confirm_out}" $'\n'"expected a getUpdates entry with offset=$((UPDATE_ID + 1)) (only advances after admission returned), timeout=20, allowed_updates=[message, edited_message, message_reaction], and queued_updates=0 in the control state"
SC_PASS "native edit consumed: confirming poll offset=$((UPDATE_ID + 1)) recorded, queue drained" \
	"${confirm_out}"

SC_PASS "telegram-native-edit complete" \
	"all assertions read the fake's recorded wire log and control state; the probe drove the adapter at its held head"
