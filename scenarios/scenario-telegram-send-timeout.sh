#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): telegram-send-timeout
#
# Behavior under test (telegram adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-telegram a22245417d54, against telegram-fake):
#   * a scripted stall (fault=timeout, the fake holds the connection for 30s)
#     on sendMessage exceeds the adapter's 8s send timeout; the adapter
#     raises the permanent "acceptance is unknown" error instead of guessing;
#   * the fake recorded EXACTLY ONE sendMessage attempt and it was NEVER
#     ANSWERED (responded stays false while the hold is active) — one
#     unanswered wire attempt, body and chat exactly as delivered.
#
# PASS = that single unanswered attempt on the FAKE'S RECORDED WIRE LOG.
# Timing discipline: the scenario scripts seconds=30 against the adapter's
# SEND_TIMEOUT=8 and the assertion's own 10s deadline, so the verdict is
# read strictly inside the hold window.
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

SCENARIO="telegram-send-timeout"

capture reset_out fake_post "${TELEGRAM_FAKE_URL}" "/__control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the telegram fake's log/scripts/queue" \
	"${reset_out}"

# =============================================================================
# Act - the probe scripts the 30s stall, then drives one text delivery and
# requires the adapter's "acceptance is unknown" permanent error.
# =============================================================================
SC_LOG "act: scripted 30s sendMessage stall, then one text delivery"
capture probe_out athead_run telegram "${SCENARIO_DIR}/lib/telegram_probe.py" send-timeout \
	--token "${TELEGRAM_FAKE_TOKEN}" \
	--chat="${TELEGRAM_FAKE_CHAT}" \
	--address="${TELEGRAM_FAKE_ADDRESS}" \
	--topic "${TELEGRAM_FAKE_TOPIC}"
((SC_STATUS == 0)) || SC_FAIL "the at-head telegram probe failed during the timeout drive" \
	"${probe_out}"

# =============================================================================
# Assert - exactly one sendMessage attempt in the recorded wire log,
# unanswered (responded=false) inside the hold, with the pinned body/chat.
# =============================================================================
capture timeout_out fake_assert telegram tg-send-timeout \
	"chat=${TELEGRAM_FAKE_CHAT}" "text=held body"
((SC_STATUS == 0)) || SC_FAIL \
	"the stalled send is not exactly one unanswered wire attempt in the recorded log" \
	"${timeout_out}" $'\n'"expected exactly one sendMessage entry with responded=false while the fake holds (30s hold vs the adapter's 8s send timeout), text='held body', chat_id=${TELEGRAM_FAKE_CHAT}"
SC_PASS "stalled send left acceptance unknown: exactly one unanswered wire attempt recorded" \
	"${timeout_out}"

SC_PASS "telegram-send-timeout complete" \
	"all assertions read the fake's recorded wire log (GET /__control/log); the probe drove the adapter at its held head"
