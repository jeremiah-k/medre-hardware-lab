#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): telegram-degraded-reply
#
# Behavior under test (telegram adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-telegram a22245417d54, against telegram-fake):
#   * a reply whose native target is gone hits the wire with the target
#     pinned explicitly (reply_parameters = {chat_id, message_id}) and is
#     refused 400 ("message to be replied not found" — scripted through the
#     fake's control plane);
#   * the one definitive reply-target-missing refusal degrades INLINE: a
#     single re-send WITHOUT reply_parameters whose text carries the
#     budgeted fallback ("[replying to: orig quote] relay body"), same
#     topic thread. Any other refusal stays terminal.
#
# PASS = both attempts on the FAKE'S RECORDED WIRE LOG in that exact shape.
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

SCENARIO="telegram-degraded-reply"

capture reset_out fake_post "${TELEGRAM_FAKE_URL}" "/__control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the telegram fake's log/scripts/queue" \
	"${reset_out}"

# =============================================================================
# Act - the probe scripts the deleted-target 400 through the control plane,
# then drives one reply delivery (reply_native_ref 444, budgeted fallback).
# =============================================================================
SC_LOG "act: scripted deleted-target refusal, then one reply delivery (target 444)"
capture probe_out athead_run telegram "${SCENARIO_DIR}/lib/telegram_probe.py" degraded-reply \
	--token "${TELEGRAM_FAKE_TOKEN}" \
	--chat="${TELEGRAM_FAKE_CHAT}" \
	--address="${TELEGRAM_FAKE_ADDRESS}" \
	--topic "${TELEGRAM_FAKE_TOPIC}"
((SC_STATUS == 0)) || SC_FAIL "the at-head telegram probe failed during the degraded-reply drive" \
	"${probe_out}"

# =============================================================================
# Assert - two sendMessage attempts in the recorded wire log: the pinned
# reply target refused 400, the inline degraded re-send answered 200 with
# the fallback carried in the text.
# =============================================================================
capture degraded_out fake_assert telegram tg-degraded-reply \
	"chat=${TELEGRAM_FAKE_CHAT}" "topic=${TELEGRAM_FAKE_TOPIC}" \
	"target=444" "fallback=orig quote" "text=relay body"
((SC_STATUS == 0)) || SC_FAIL \
	"the deleted reply target did not refuse-then-degrade inline in the recorded wire log" \
	"${degraded_out}" $'\n'"expected exactly two sendMessage entries: [0] reply_parameters={chat_id: ${TELEGRAM_FAKE_CHAT}, message_id: 444} answered 400; [1] no reply_parameters, answered 200, text='[replying to: orig quote] relay body', message_thread_id=${TELEGRAM_FAKE_TOPIC}"
SC_PASS "deleted reply target refused then degraded inline: pinned 400 refusal, standalone re-send keeps the reply context" \
	"${degraded_out}"

SC_PASS "telegram-degraded-reply complete" \
	"all assertions read the fake's recorded wire log (GET /__control/log); the probe drove the adapter at its held head"
