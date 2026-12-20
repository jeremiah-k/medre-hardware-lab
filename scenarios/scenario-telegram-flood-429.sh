#!/usr/bin/env bash
# =============================================================================
# Scenario (adapter-at-head fake leg): telegram-flood-429
#
# Behavior under test (telegram adapter at the pins in sources.lock.json:
# medre 31cdb5bf, medre-adapter-telegram a22245417d54, against telegram-fake):
#   * a scripted 429 (fault=flood, retry_after=3) on sendChatAction is
#     answered to the adapter, which surfaces Telegram's retry contract
#     (AdapterSendError with retry_after_seconds=3) instead of retrying;
#   * the retry stays with core: the fake records EXACTLY ONE sendChatAction
#     wire attempt, answered 429 — no second attempt, no retry storm.
#
# PASS = exactly one 429'd attempt on the FAKE'S RECORDED WIRE LOG. The
# probe additionally treats the surfaced retry_after (== 3) as its drive's
# completion condition; the verdict below stands only on the recorded log.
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

SCENARIO="telegram-flood-429"

capture reset_out fake_post "${TELEGRAM_FAKE_URL}" "/__control/reset" '{}'
((SC_STATUS == 0)) || SC_FAIL "could not reset the telegram fake's log/scripts/queue" \
	"${reset_out}"

# =============================================================================
# Act - the probe scripts the flood fault, then drives one typing pulse and
# requires the adapter to surface retry_after_seconds=3 (drive completion).
# =============================================================================
SC_LOG "act: scripted flood (retry_after=3) on sendChatAction, then one typing pulse"
capture probe_out athead_run telegram "${SCENARIO_DIR}/lib/telegram_probe.py" flood-429 \
	--token "${TELEGRAM_FAKE_TOKEN}" \
	--chat="${TELEGRAM_FAKE_CHAT}" \
	--address="${TELEGRAM_FAKE_ADDRESS}" \
	--topic "${TELEGRAM_FAKE_TOPIC}"
((SC_STATUS == 0)) || SC_FAIL "the at-head telegram probe failed during the flood drive" \
	"${probe_out}"

# =============================================================================
# Assert - exactly one sendChatAction attempt in the recorded wire log,
# answered 429: the retry stayed with core.
# =============================================================================
capture flood_out fake_assert telegram tg-flood-429
((SC_STATUS == 0)) || SC_FAIL \
	"the scripted 429 produced a retry storm on the wire" \
	"${flood_out}" $'\n'"expected exactly one sendChatAction entry, answered 429 (retry_after=3); any second attempt means the adapter retried instead of surfacing Telegram's retry contract"
SC_PASS "429 honored on the wire: exactly one attempt, answered 429, no retry storm" \
	"${flood_out}"

SC_PASS "telegram-flood-429 complete" \
	"all assertions read the fake's recorded wire log (GET /__control/log); the probe drove the adapter at its held head"
