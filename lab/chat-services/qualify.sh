#!/usr/bin/env bash
set -euo pipefail
umask 077

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python="${MEDRE_CHAT_QUALIFICATION_PYTHON:-python3}"
image="${MEDRE_CHAT_SYNAPSE_IMAGE:-matrixdotorg/synapse@sha256:673b4223c81a7634fd07d832b939a58f97081cfdaae7cdd2d1664cdcf7611b62}"
if (($# == 0)) || [[ $1 == --help || $1 == -h ]]; then
	echo "Usage: $0 [--discord-wheel WHEEL] [--telegram-wheel WHEEL]"
	exit 0
fi

# Check the candidate arguments before allocating the isolated server.
args=()
declare -A selected=()
while (($#)); do
	case "$1" in
	--discord-wheel | --telegram-wheel)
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
printf '%s\n' "$secret" | timeout 140 "$python" "$root/lab/chat-services/qualify.py" \
	--evidence-dir "$evidence" --matrix-port "$port" --image-id "$image_id" "${args[@]}" \
	2>&1 | tee "$evidence/qualification.log"
