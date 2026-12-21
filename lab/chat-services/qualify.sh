#!/usr/bin/env bash
set -euo pipefail
umask 077

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python="${MEDRE_CHAT_QUALIFICATION_PYTHON:-python3}"
image="${MEDRE_CHAT_SYNAPSE_IMAGE:-matrixdotorg/synapse@sha256:673b4223c81a7634fd07d832b939a58f97081cfdaae7cdd2d1664cdcf7611b62}"
ergo_image="${MEDRE_CHAT_ERGO_IMAGE:-ergochat/ergo@sha256:cf50544214cf196d25913553a451b766101edce114b5e005a7c063da578851a7}"
if (($# == 0)) || [[ $1 == --help || $1 == -h ]]; then
	echo "Usage: $0 [--discord-wheel WHEEL] [--telegram-wheel WHEEL] [--irc-wheel WHEEL]"
	exit 0
fi

# Check the candidate arguments before allocating the isolated server.
# The flag name rides in a variable: a literal dash subscript in the gate
# below gets reformatted with spaces and silently never matches.
args=()
declare -A selected=()
irc_flag="--irc-wheel"
while (($#)); do
	case "$1" in
	--discord-wheel | --telegram-wheel | --irc-wheel)
		if (($# < 2)) || [[ ! -f $2 ]]; then
			echo "$1 requires a wheel path" >&2
			exit 2
		fi
		if [[ -n ${selected[$1]-} ]]; then
			echo "$1 was supplied more than once" >&2
			exit 2
		fi
		selected[$1]=1
		args+=("$1" "$2")
		shift 2
		;;
	*)
		echo "Unknown argument: $1" >&2
		exit 2
		;;
	esac
done

image_id="$(docker image inspect --format '{{.Id}}' "$image")"
run_root="$root/.local/campaigns/chat-services"
mkdir -p "$run_root"
evidence="$(mktemp -d "$run_root/run.XXXXXXXX")"
mkdir "$evidence/data"
printf 'Evidence: %s\n' "$evidence"

cleanup() {
	local status=$? container_id scan_username scan_secret
	if [[ -s $evidence/container.cid ]]; then
		container_id="$(cat "$evidence/container.cid")"
		docker logs "$container_id" >"$evidence/synapse.log" 2>&1 || true
		if docker rm -f "$container_id" >/dev/null; then
			printf '%s\n' '{"verdict":"pass"}' >"$evidence/teardown.json"
		else
			printf '%s\n' '{"verdict":"failed"}' >"$evidence/teardown.json"
			status=1
		fi
	fi
	if [[ -s $evidence/ergo.cid ]]; then
		container_id="$(cat "$evidence/ergo.cid")"
		docker logs "$container_id" >"$evidence/ergo.log" 2>&1 || true
		docker rm -f "$container_id" >/dev/null || status=1
	fi
	# The scan runs only after the container logs above are on disk, so
	# every file the campaign wrote is inside the contract — on the
	# failure paths too, since this is the EXIT path.
	if [[ -s $evidence/.irc-scan-secret ]]; then
		{
			read -r _
			read -r scan_username
			read -r scan_secret
		} <"$evidence/.irc-scan-secret"
		"$python" "$root/lab/chat-services/irc_support.py" scan-credentials \
			"$evidence" "$scan_username" "$scan_secret" \
			"$evidence/credential-scan.json" ||
			echo "the credential scan failed" >&2
		if [[ -s $evidence/credential-scan.json ]]; then
			cat "$evidence/credential-scan.json"
		fi
	fi
	exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

uid_gid="$(id -u):$(id -g)"
docker run --pull=never --rm --user "$uid_gid" \
	-e SYNAPSE_SERVER_NAME=localhost -e SYNAPSE_REPORT_STATS=no \
	-v "$evidence/data:/data" "$image_id" generate >"$evidence/generate.log" 2>&1
secret="$("$python" -c 'import secrets; print(secrets.token_hex(32))')"
printf '\nregistration_shared_secret: %s\n' "$secret" >>"$evidence/data/homeserver.yaml"
# Three routes register and log in one after another on this disposable
# server, so Synapse's rc_login burst limits 429 the third route's first
# login (seen as rc_login.address). The campaign proves SDK wire behavior
# and routing, not server throttling: raise the login limiters out of the
# way for the generated loopback-only server. Message/receipt flood
# controls stay at their defaults.
cat >>"$evidence/data/homeserver.yaml" <<'YAML'
rc_login:
  account:
    per_second: 1000
    burst_count: 1000
  address:
    per_second: 1000
    burst_count: 1000
  failed_attempts:
    per_second: 1000
    burst_count: 1000
YAML
container_id="$(docker run --pull=never -d --user "$uid_gid" \
	--label org.medre.lab=chat-services --cidfile "$evidence/container.cid" \
	-p 127.0.0.1::8008 -v "$evidence/data:/data" "$image_id")"
port="$(docker port "$container_id" 8008/tcp | awk -F: 'NR == 1 {print $2}')"

# The IRC case runs a disposable ergo server next to Synapse: TLS chain
# generated at run time (never committed), the network rendered from the
# image's own default.yaml, and one registration window for the two
# disposable accounts (the runner provisions them over that TLS port).
irc_args=()
if [[ -n ${selected[$irc_flag]-} ]]; then
	# The bridge's SASL credential is minted here, before any container
	# starts: the scan-input file lands first, so a bring-up failure
	# still exits through the teardown scan with its needles on disk.
	# The nickname comes from the fixture source so the scanned needle
	# stays the credential the wire actually carries.
	irc_nick="$("$python" -c "
import sys
sys.path.insert(0, '$root/lab/chat-services')
from wire_boundaries import IRC_BRIDGE_NICKNAME
print(IRC_BRIDGE_NICKNAME)
")"
	irc_sasl_password="$("$python" -c "import secrets; print('bridge-' + secrets.token_hex(16))")"
	printf 'irc\n%s\n%s\n' "$irc_nick" "$irc_sasl_password" >"$evidence/.irc-scan-secret"
	chmod 0600 "$evidence/.irc-scan-secret"
	ergo_id="$(docker image inspect --format '{{.Id}}' "$ergo_image")"
	mkdir -p "$evidence/ergo" "$evidence/certs"
	chmod 700 "$evidence/ergo" "$evidence/certs"
	openssl req -x509 -newkey rsa:3072 -nodes \
		-keyout "$evidence/certs/ca.key" -out "$evidence/certs/ca.pem" \
		-days 3650 -sha256 \
		-subj "/CN=medre chat qualification CA" \
		-addext "basicConstraints=critical,CA:TRUE" \
		-addext "keyUsage=critical,keyCertSign,cRLSign" >/dev/null 2>&1
	openssl req -newkey rsa:2048 -nodes \
		-keyout "$evidence/ergo/privkey.pem" -out "$evidence/ergo/server.csr" \
		-subj "/CN=medre chat qualification ergo" >/dev/null 2>&1
	openssl x509 -req -in "$evidence/ergo/server.csr" \
		-CA "$evidence/certs/ca.pem" -CAkey "$evidence/certs/ca.key" -CAcreateserial \
		-out "$evidence/ergo/server.pem" -days 30 -sha256 \
		-extfile <(printf 'subjectAltName=DNS:localhost,IP:127.0.0.1\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n') >/dev/null 2>&1
	openssl req -newkey rsa:2048 -nodes \
		-keyout "$evidence/certs/irc_bridge.key" -out "$evidence/certs/irc_bridge.csr" \
		-subj "/CN=medre chat qualification irc client" >/dev/null 2>&1
	openssl x509 -req -in "$evidence/certs/irc_bridge.csr" \
		-CA "$evidence/certs/ca.pem" -CAkey "$evidence/certs/ca.key" -CAcreateserial \
		-out "$evidence/certs/irc_bridge.pem" -days 30 -sha256 \
		-extfile <(printf 'basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=clientAuth\n') >/dev/null 2>&1
	chmod 0600 "$evidence/certs/ca.key" "$evidence/ergo/privkey.pem" "$evidence/certs/irc_bridge.key"
	chmod 0644 "$evidence/certs/ca.pem" "$evidence/ergo/server.pem" "$evidence/certs/irc_bridge.pem"
	cat "$evidence/ergo/server.pem" "$evidence/certs/ca.pem" >"$evidence/ergo/fullchain.pem"

	# The reconnect leg kills the bridge's connection with an oper KILL,
	# so the campaign owns the oper credential; docker restart cannot be
	# used because it rebinds the ephemeral host port.
	irc_oper="admin"
	irc_oper_password="$("$python" -c 'import secrets; print(secrets.token_hex(16))')"
	oper_hash="$(printf '%s\n' "$irc_oper_password" | docker run --pull=never --rm -i \
		--entrypoint /ircd-bin/ergo "$ergo_id" genpasswd)"
	docker run --pull=never --rm --entrypoint cat "$ergo_id" /ircd-bin/default.yaml \
		>"$evidence/ergo-default.yaml"
	"$python" "$root/lab/chat-services/irc_support.py" render-ergo-config \
		--oper-password-hash "$oper_hash" \
		"$evidence/ergo-default.yaml" "$evidence/ergo/ircd.yaml"
	docker run --pull=never --rm --user "$uid_gid" --entrypoint /ircd-bin/ergo \
		-v "$evidence/ergo:/ircd" "$ergo_id" initdb --quiet \
		>"$evidence/ergo-initdb.log" 2>&1
	ergo_container="medre-irc-ergo-$(basename "$evidence")"
	docker run --pull=never -d --user "$uid_gid" \
		--name "$ergo_container" --label org.medre.lab=chat-services \
		--cidfile "$evidence/ergo.cid" \
		-p 127.0.0.1::6697 -v "$evidence/ergo:/ircd" "$ergo_id" >/dev/null
	irc_port="$(docker port "$ergo_container" 6697/tcp | awk -F: 'NR == 1 {print $2}')"
	ergo_ready() {
		docker logs "$ergo_container" 2>&1 | awk '/Server running/ { ready = 1 } END { exit !ready }'
	}
	for _ in $(seq 1 40); do
		ergo_ready && break
		sleep 0.5
	done
	ergo_ready ||
		{
			echo "the ergo container did not report startup" >&2
			exit 1
		}
	export SSL_CERT_FILE="$evidence/certs/ca.pem"
	irc_args=(
		--irc-host 127.0.0.1
		--irc-port "$irc_port"
		--irc-oper "$irc_oper"
		--irc-oper-password "$irc_oper_password"
		--irc-sasl-password "$irc_sasl_password"
		--image-id-irc "$ergo_id"
	)
fi

qualify_timeout=140
[[ -n ${selected[$irc_flag]-} ]] && qualify_timeout=300
set +e
printf '%s\n' "$secret" | timeout "$qualify_timeout" "$python" "$root/lab/chat-services/qualify.py" \
	--evidence-dir "$evidence" --matrix-port "$port" --image-id "$image_id" \
	"${irc_args[@]}" "${args[@]}" \
	2>&1 | tee "$evidence/qualification.log"
runner_status="${PIPESTATUS[1]}"
set -e

# Propagate the runner's status as the script's; the EXIT trap preserves it
# for teardown. (A trailing explicit exit makes shellcheck flag the trap-only
# cleanup function as unused.)
[ "${runner_status:-1}" -eq 0 ]
