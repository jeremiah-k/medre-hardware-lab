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
args=()
declare -A selected=()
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
	local status=$? container_id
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
container_id="$(docker run --pull=never -d --user "$uid_gid" \
	--label org.medre.lab=chat-services --cidfile "$evidence/container.cid" \
	-p 127.0.0.1::8008 -v "$evidence/data:/data" "$image_id")"
port="$(docker port "$container_id" 8008/tcp | awk -F: 'NR == 1 {print $2}')"

# The IRC case runs a disposable ergo server next to Synapse: TLS chain
# generated at run time (never committed), the network rendered from the
# image's own default.yaml, and one registration window for the two
# disposable accounts (the runner provisions them over that TLS port).
irc_args=()
if [[ -n ${selected[--irc - wheel]-} ]]; then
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

	docker run --pull=never --rm --entrypoint cat "$ergo_id" /ircd-bin/default.yaml \
		>"$evidence/ergo-default.yaml"
	"$python" "$root/lab/chat-services/irc_support.py" render-ergo-config \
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
	for _ in $(seq 1 40); do
		docker logs "$ergo_container" 2>&1 | grep -q "Server running" && break
		sleep 0.5
	done
	docker logs "$ergo_container" 2>&1 | grep -q "Server running" ||
		{
			echo "the ergo container did not report startup" >&2
			exit 1
		}
	export SSL_CERT_FILE="$evidence/certs/ca.pem"
	irc_args=(
		--irc-host 127.0.0.1
		--irc-port "$irc_port"
		--irc-container "$ergo_container"
		--image-id-irc "$ergo_id"
	)
fi

qualify_timeout=140
[[ -n ${selected[--irc - wheel]-} ]] && qualify_timeout=300
printf '%s\n' "$secret" | timeout "$qualify_timeout" "$python" "$root/lab/chat-services/qualify.py" \
	--evidence-dir "$evidence" --matrix-port "$port" --image-id "$image_id" \
	"${irc_args[@]}" "${args[@]}" \
	2>&1 | tee "$evidence/qualification.log"
