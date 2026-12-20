#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): telegram-typing
#
# Behavior under test (telegram adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-telegram a22245417d54, against telegram-fake):
#   * the pinned adapter's startup shape: getMe, getWebhookInfo, getUpdates —
#     all answered 200, the first poll the startup short poll (timeout=1)
#     carrying allowed_updates ["message","edited_message","message_reaction"];
#   * a relay-identity typing pulse for the topic address travels as exactly
#     one sendChatAction wire call: action=typing, the allowlisted chat, the
#     topic thread (message_thread_id).
#
# PASS = all of the above, asserted from the FAKE'S RECORDED WIRE LOG
# (GET /__control/log), never from adapter return values. The probe (one-shot
# container, scenarios/lib/telegram_probe.py) only drives the adapter through
# the instance contract's recorded launch-time wiring.
#
# RIG REQUIREMENT: the fakes come up with every base bring-up (lab/up.sh);
# an absent leg FAILS loudly here — it is a mis-delivered rig, not an
# optional feature.
# =============================================================================
set -euo pipefail
# The suite lib lives in <repo-root>/scenarios/lib. Resolve the repo root by
# walking up to the directory that owns scenarios/lib.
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

SCENARIO="telegram-typing"

# --- Reset: the verdicts stand only on this scenario's own recorded wire log
capture reset_out fake_post "${TELEGRAM_FAKE_URL}" "/__control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the telegram fake's log/scripts/queue" \
	"${reset_out}"

# =============================================================================
# Act - drive the pinned adapter: one relay-identity typing pulse for the
# topic address (TypingUpdate -> sendChatAction on the wire).
# =============================================================================
SC_LOG "act: typing pulse for ${TELEGRAM_FAKE_ADDRESS} through the pinned adapter"
capture probe_out athead_run telegram "${SCENARIO_DIR}/lib/telegram_probe.py" typing \
	--token "${TELEGRAM_FAKE_TOKEN}" \
	--chat="${TELEGRAM_FAKE_CHAT}" \
	--address="${TELEGRAM_FAKE_ADDRESS}" \
	--topic "${TELEGRAM_FAKE_TOPIC}"
((SC_STATUS == 0)) || SC_FAIL "the at-head telegram probe failed during the typing drive" \
	"${probe_out}"

# =============================================================================
# Assert 1 - startup surface, from the recorded wire log.
# =============================================================================
capture startup_out fake_assert telegram tg-startup
((SC_STATUS == 0)) || SC_FAIL "the adapter's startup surface is wrong in the recorded wire log" \
	"${startup_out}" $'\n'"expected getMe -> getWebhookInfo -> getUpdates(timeout=1, allowed_updates=[message, edited_message, message_reaction]), all 200"
SC_PASS "startup surface recorded: getMe, getWebhookInfo, getUpdates(timeout=1) all answered 200" \
	"${startup_out}"

# =============================================================================
# Assert 2 - exactly one sendChatAction attempt, answered 200, carrying
# action=typing, the allowlisted chat id and the topic thread.
# =============================================================================
capture typing_out fake_assert telegram tg-typing \
	"chat=${TELEGRAM_FAKE_CHAT}" "topic=${TELEGRAM_FAKE_TOPIC}"
((SC_STATUS == 0)) || SC_FAIL \
	"no typed sendChatAction for the topic address in the recorded wire log" \
	"${typing_out}" $'\n'"expected exactly one sendChatAction entry: status 200, action=typing, chat_id=${TELEGRAM_FAKE_CHAT}, message_thread_id=${TELEGRAM_FAKE_TOPIC}"
SC_PASS "typing relayed on the wire: one sendChatAction (typing) for ${TELEGRAM_FAKE_ADDRESS}" \
	"${typing_out}"

SC_PASS "telegram-typing complete" \
	"all assertions read the fake's recorded wire log (GET /__control/log); the probe drove the adapter at its held head"
