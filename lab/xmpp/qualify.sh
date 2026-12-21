#!/usr/bin/env bash
set -euo pipefail
umask 077

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
python="${MEDRE_XMPP_QUALIFICATION_PYTHON:-python3}"
image="${MEDRE_XMPP_SYNAPSE_IMAGE:-matrixdotorg/synapse@sha256:673b4223c81a7634fd07d832b939a58f97081cfdaae7cdd2d1664cdcf7611b62}"
prosody_image="${MEDRE_XMPP_PROSODY_IMAGE:-prosodyim/prosody@sha256:529999c9e4f20cfa5040450530f219bb1723d6471b3b8299ce5e6c64a9f208a5}"
if (($# == 0)) || [[ $1 == --help || $1 == -h ]]; then
	echo "Usage: $0 --xmpp-wheel WHEEL"
	exit 0
fi

# Check the candidate arguments before allocating the isolated servers.
xmpp_wheel=""
while (($#)); do
	case "$1" in
	--xmpp-wheel)
		if (($# < 2)) || [[ ! -f $2 ]]; then
			echo "$1 requires a wheel path" >&2
			exit 2
		fi
		xmpp_wheel="$2"
		shift 2
		;;
	*)
		echo "Unknown argument: $1" >&2
		exit 2
		;;
	esac
done
if [[ -z $xmpp_wheel ]]; then
	echo "--xmpp-wheel is required" >&2
	exit 2
fi

xmpp_support="$root/lab/xmpp"
"$python" "$xmpp_support/prosody_support.py" --help >/dev/null
image_id="$(docker image inspect --format '{{.Id}}' "$image")"
prosody_id="$(docker image inspect --format '{{.Id}}' "$prosody_image")"
run_root="$root/.local/campaigns/xmpp"
mkdir -p "$run_root"
evidence="$(mktemp -d "$run_root/run.XXXXXXXX")"
mkdir "$evidence/data"
printf 'Evidence: %s\n' "$evidence"

teardown_verdicts=()
cleanup() {
	local status=$? container_id verdict
	for pair in "synapse:$evidence/container.cid:synapse.log" "prosody:$evidence/prosody.cid:prosody.log"; do
		verdict="pass"
		name="${pair%%:*}"
		rest="${pair#*:}"
		cid_file="${rest%%:*}"
		log_file="${rest#*:}"
		if [[ -s $cid_file ]]; then
			container_id="$(cat "$cid_file")"
			docker logs "$container_id" >"$evidence/$log_file" 2>&1 || true
			if docker rm -f "$container_id" >/dev/null; then
				verdict="pass"
			else
				verdict="failed"
				status=1
			fi
		else
			verdict="absent"
		fi
		teardown_verdicts+=("$name=$verdict")
	done
	{
		printf '{\n'
		first=1
		for entry in "${teardown_verdicts[@]}"; do
			name="${entry%%=*}"
			verdict="${entry#*=}"
			((first)) || printf ',\n'
			first=0
			printf '  "%s": "%s"' "$name" "$verdict"
		done
		printf '\n}\n'
	} >"$evidence/teardown.json"
	# The scan runs only after the container logs above are on disk, so
	# every file the campaign wrote is inside the contract — on the
	# failure paths too, since this is the EXIT path.
	if [[ -s $evidence/.xmpp-scan-secret ]]; then
		local -a scan_args=()
		local -a scan_lines=()
		local i
		mapfile -t scan_lines <"$evidence/.xmpp-scan-secret"
		for ((i = 0; i < ${#scan_lines[@]} - 2; i += 3)); do
			scan_args+=("${scan_lines[i]}" "${scan_lines[i + 1]}" "${scan_lines[i + 2]}")
		done
		if [[ -s $evidence/certs/ca.key ]]; then
			# Both key representations are needles: the newline-free body
			# matches single-line copies, the wrapped body matches a PEM
			# transcription with its original line breaks.
			ca_key_body="$(awk 'NR > 1 && $0 !~ /^-/ {printf "%s", $0}' "$evidence/certs/ca.key")"
			ca_key_pem_body="$(awk 'NR > 1 && $0 !~ /^-/ {printf "%s\n", $0}' "$evidence/certs/ca.key")"
			scan_args+=("lab_ca_key" "lab-ca" "$ca_key_body")
			scan_args+=("lab_ca_key_pem" "lab-ca-pem" "$ca_key_pem_body")
		fi
		"$python" "$xmpp_support/prosody_support.py" scan-credentials \
			"$evidence" "$evidence/credential-scan.json" "${scan_args[@]}" ||
			{
				echo "the credential scan failed" >&2
				status=1
			}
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
# Three route accounts register and log in one after another on this
# disposable server, so Synapse's rc_login burst limits would 429 the
# third login. The campaign proves SDK wire behavior and routing, not
# server throttling; message/receipt flood controls stay at defaults.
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
synapse_container="medre-xmpp-synapse-$(basename "$evidence")"
docker run --pull=never -d --user "$uid_gid" \
	--name "$synapse_container" --label org.medre.lab=xmpp --cidfile "$evidence/container.cid" \
	-p 127.0.0.1::8008 -v "$evidence/data:/data" "$image_id" >/dev/null
matrix_port="$(docker port "$synapse_container" 8008/tcp | awk -F: 'NR == 1 {print $2}')"

# The route runs a disposable prosody server next to Synapse, from the
# adapter's own loopback recipe: TLS chain generated at run time (never
# committed), accounts registered through prosodyctl before the server
# starts, a real MUC component, and the server's HTTP file-share service
# as the XEP-0363 counterpart. The upload port is PREALLOCATED: the
# server's http_external_url must name the host-mapped port inside the
# configuration, which is written before the container exists — no
# ephemeral-port chicken-and-egg.
http_port="$("$python" -c "
import sys
sys.path.insert(0, sys.argv[1])
from prosody_support import preallocate_loopback_port
print(preallocate_loopback_port())
" "$xmpp_support")"
external_url="http://127.0.0.1:$http_port/"
mkdir -p "$evidence/prosody/data" "$evidence/prosody/certs" "$evidence/certs"
chmod 700 "$evidence/prosody" "$evidence/prosody/data" "$evidence/prosody/certs" "$evidence/certs"
"$python" "$xmpp_support/prosody_support.py" render-prosody-config \
	--external-url "$external_url" "$evidence/prosody/prosody.cfg.lua"

bridge_password="$("$python" -c 'import secrets; print(secrets.token_hex(16))')"
peer_password="$("$python" -c 'import secrets; print(secrets.token_hex(16))')"
# The scan input lands before any container starts, so a bring-up
# failure still exits through the teardown scan with its needles on
# disk; the file is the one intentional holder of these secrets.
printf 'bridge\nmedre_xmpp_qual\n%s\npeer\nmedre_peer_qual\n%s\n' \
	"$bridge_password" "$peer_password" >"$evidence/.xmpp-scan-secret"
chmod 0600 "$evidence/.xmpp-scan-secret"
openssl req -x509 -newkey rsa:3072 -nodes \
	-keyout "$evidence/certs/ca.key" -out "$evidence/certs/ca.pem" \
	-days 3650 -sha256 \
	-subj "/CN=medre xmpp route qualification CA" \
	-addext "basicConstraints=critical,CA:TRUE" \
	-addext "keyUsage=critical,keyCertSign,cRLSign" >/dev/null 2>&1
openssl req -newkey rsa:2048 -nodes \
	-keyout "$evidence/prosody/certs/localhost.key" \
	-out "$evidence/prosody/certs/localhost.csr" \
	-subj "/CN=localhost" >/dev/null 2>&1
openssl x509 -req -in "$evidence/prosody/certs/localhost.csr" \
	-CA "$evidence/certs/ca.pem" -CAkey "$evidence/certs/ca.key" -CAcreateserial \
	-out "$evidence/prosody/certs/localhost.crt" -days 30 -sha256 \
	-extfile <(printf 'subjectAltName=DNS:localhost,DNS:conference.localhost,IP:127.0.0.1\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n') >/dev/null 2>&1
chmod 0600 "$evidence/certs/ca.key" "$evidence/prosody/certs/localhost.key"
chmod 0644 "$evidence/certs/ca.pem" "$evidence/prosody/certs/localhost.crt"

# Disposable accounts: prosodyctl writes the account store before the
# server starts; the server container then aligns the data directory's
# owner through the image's own entrypoint.
prosody_run=(
	docker run --pull=never --rm --user "$uid_gid"
	--entrypoint prosodyctl
	-v "$evidence/prosody/prosody.cfg.lua:/etc/prosody/prosody.cfg.lua:ro"
	-v "$evidence/prosody/certs:/etc/prosody/certs:ro"
	-v "$evidence/prosody/data:/var/lib/prosody"
	"$prosody_id"
)
for account in "medre_xmpp_qual:$bridge_password" "medre_peer_qual:$peer_password"; do
	user="${account%%:*}"
	password="${account#*:}"
	"${prosody_run[@]}" register "$user" localhost "$password" \
		>"$evidence/prosody-register-$user.log" 2>&1
done

prosody_container="medre-xmpp-prosody-$(basename "$evidence")"
docker run --pull=never -d \
	--name "$prosody_container" --label org.medre.lab=xmpp \
	--cidfile "$evidence/prosody.cid" \
	-p "127.0.0.1:$http_port:5280" -p 127.0.0.1::5222 \
	-v "$evidence/prosody/prosody.cfg.lua:/etc/prosody/prosody.cfg.lua:ro" \
	-v "$evidence/prosody/certs:/etc/prosody/certs:ro" \
	-v "$evidence/prosody/data:/var/lib/prosody" \
	"$prosody_id" >/dev/null
c2s_port="$(docker port "$prosody_container" 5222/tcp | awk -F: 'NR == 1 {print $2}')"
prosody_ready() {
	docker logs "$prosody_container" 2>&1 |
		awk "/Activated service 'c2s'/ { ready = 1 } END { exit !ready }"
}
for _ in $(seq 1 120); do
	prosody_ready && break
	sleep 0.5
done
prosody_ready ||
	{
		echo "the prosody container did not report c2s startup" >&2
		exit 1
	}

# The route process and the counterpart both build their TLS context
# with the default trust store, so the campaign CA is honored through
# this environment variable and hostname checks stay on.
export SSL_CERT_FILE="$evidence/certs/ca.pem"
export MEDRE_XMPP_BRIDGE_PASSWORD="$bridge_password"
export MEDRE_XMPP_PEER_PASSWORD="$peer_password"

qualify_timeout=300
set +e
printf '%s\n' "$secret" | timeout "$qualify_timeout" "$python" "$xmpp_support/qualify.py" \
	--evidence-dir "$evidence" --matrix-port "$matrix_port" \
	--prosody-port "$http_port" --c2s-port "$c2s_port" \
	--image-id "$image_id" --image-id-prosody "$prosody_id" \
	--xmpp-wheel "$xmpp_wheel" \
	2>&1 | tee "$evidence/qualification.log"
runner_status="${PIPESTATUS[1]}"
set -e

# Propagate the runner's status as the script's; the EXIT trap scans the
# evidence and tears the containers down before the status lands.
[ "${runner_status:-1}" -eq 0 ]
