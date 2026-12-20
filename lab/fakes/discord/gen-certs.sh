#!/usr/bin/env bash
# =============================================================================
# lab/fakes/discord/gen-certs.sh - local certificate material for the
# lab-only discord.com REST redirect (discord-tls-front).
#
# hikari pins the adapter's REST base to https://discord.com/api/v10 and the
# adapter never passes rest_url, so the lab redirects the NAME, not the
# adapter: the front terminates TLS for `discord.com` with a certificate
# issued by this lab CA and splices the plaintext to the fake's plain HTTP
# REST listener. Consumers map discord.com to the front (compose
# extra_hosts) and trust this CA in their system trust store.
#
# Generates into the GITIGNORED lab/state/discord-fake/ tree:
#   ca.pem         the lab's self-signed CA certificate (the trust anchor
#                  every consumer mounts into its trust store)
#   ca.key         the CA private key (never leaves this directory)
#   server.pem     the TLS front's certificate (SAN: discord.com)
#   server.key     the TLS front's private key
#   server.csr     signing intermediate, kept out of the front's mount
#
# The front mounts server.pem/server.key read-only; the redirect probe and
# a future adapter container mount the CA. Nothing is ever committed or
# baked into an image. Certificates are deliberately short-lived (30 days):
# rerunning this script replaces material that has passed half its
# validity, and --force replaces it now.
#
# Idempotent: existing, current material is reused. The private directory
# is created 0700 per the lab's state convention; private keys are 0600 and
# certificates 0644 (public material), so a regeneration run can replace
# files written by a previous run.
# =============================================================================
set -euo pipefail

LAB_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
STATE_DIR="${LAB_ROOT}/lab/state/discord-fake"
FORCE=0
for arg in "$@"; do
	case "${arg}" in
	--force) FORCE=1 ;;
	*)
		echo "Unknown option: ${arg}" >&2
		echo "Usage: lab/fakes/discord/gen-certs.sh [--force]" >&2
		exit 2
		;;
	esac
done

CA_DAYS=3650
SERVER_DAYS=30
# The only name a consumer verifies: hikari dials the pinned REST base
# https://discord.com/api/v10. The front's static address is SANned too so
# a consumer that dials the front directly still verifies.
SERVER_SANS="DNS:discord.com,IP:10.230.0.10,DNS:discord-tls-front,DNS:localhost,IP:127.0.0.1"

command -v openssl >/dev/null 2>&1 ||
	{
		echo "ERROR: openssl(1) is required to generate the lab CA" >&2
		exit 1
	}

umask 077
mkdir -p "${STATE_DIR}"
chmod 0700 "${STATE_DIR}"

# A certificate is reusable while it has more than HALF its validity left:
# a freshly issued pair passes, and material near retirement regenerates.
reusable() {
	local cert="${STATE_DIR}/$1"
	local days="${2:-30}"
	[[ -f ${cert} ]] || return 1
	openssl x509 -checkend "$((days * 86400 / 2))" -noout -in "${cert}" >/dev/null 2>&1
}

# The anchor must satisfy the strict verifier: basicConstraints CA:TRUE and
# the certificate-signing key usage. Material issued before this gate (or by
# a bare `openssl req -x509`) regenerates instead of being trusted.
ca_is_strict() {
	local text
	text="$(openssl x509 -in "${STATE_DIR}/ca.pem" -noout -text 2>/dev/null)" || return 1
	grep -q "CA:TRUE" <<<"${text}" &&
		grep -q "Certificate Sign" <<<"${text}"
}

# The server certificate must chain to ca.pem, match server.key, and carry
# the discord.com SAN: mismatched, orphaned or wrong-named material from an
# interrupted or outdated run triggers regeneration.
server_chains_to_ca() {
	[[ -f ${STATE_DIR}/ca.pem && -f ${STATE_DIR}/server.pem ]] || return 1
	openssl verify -CAfile "${STATE_DIR}/ca.pem" "${STATE_DIR}/server.pem" >/dev/null 2>&1
}

server_matches_key() {
	[[ -f ${STATE_DIR}/server.pem && -s ${STATE_DIR}/server.key ]] || return 1
	local cert_pub key_pub
	cert_pub="$(openssl x509 -in "${STATE_DIR}/server.pem" -pubkey -noout 2>/dev/null)" || return 1
	key_pub="$(openssl pkey -in "${STATE_DIR}/server.key" -pubout 2>/dev/null)" || return 1
	[[ -n ${cert_pub} && ${cert_pub} == "${key_pub}" ]]
}

server_names_discord() {
	[[ -f ${STATE_DIR}/server.pem ]] || return 1
	openssl x509 -in "${STATE_DIR}/server.pem" -noout -ext subjectAltName 2>/dev/null |
		grep -q "DNS:discord.com"
}

if ((FORCE == 0)) &&
	ca_is_strict &&
	reusable ca.pem "${CA_DAYS}" &&
	reusable server.pem "${SERVER_DAYS}" &&
	server_chains_to_ca &&
	server_matches_key &&
	server_names_discord; then
	echo "Discord redirect certificate material present and current: ${STATE_DIR}"
	exit 0
fi

echo "Generating the lab discord.com CA and front certificate in ${STATE_DIR}"
# Certificates of a previous run may be 0444/0400; start clean so every
# openssl write creates a fresh file.
rm -f "${STATE_DIR}"/ca.pem "${STATE_DIR}"/ca.key "${STATE_DIR}"/ca.srl \
	"${STATE_DIR}"/server.pem "${STATE_DIR}"/server.key "${STATE_DIR}"/server.csr

# Self-signed CA: a dedicated key so the anchor is independent of any node
# or relay identity material. The CA carries basicConstraints and keyUsage:
# strict verifiers refuse an anchor without them.
openssl req -x509 -newkey rsa:3072 -nodes \
	-keyout "${STATE_DIR}/ca.key" -out "${STATE_DIR}/ca.pem" \
	-days "${CA_DAYS}" -sha256 \
	-subj "/CN=medre-lab discord redirect CA" \
	-addext "basicConstraints=critical,CA:TRUE" \
	-addext "keyUsage=critical,keyCertSign,cRLSign" >/dev/null 2>&1

# Front certificate: the SAN carries the name the adapter dials
# (discord.com) plus the front's own names.
openssl req -newkey rsa:2048 -nodes \
	-keyout "${STATE_DIR}/server.key" -out "${STATE_DIR}/server.csr" \
	-subj "/CN=discord.com" >/dev/null 2>&1
openssl x509 -req -in "${STATE_DIR}/server.csr" \
	-CA "${STATE_DIR}/ca.pem" -CAkey "${STATE_DIR}/ca.key" -CAcreateserial \
	-out "${STATE_DIR}/server.pem" -days "${SERVER_DAYS}" -sha256 \
	-extfile <(printf 'subjectAltName=%s\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n' \
		"${SERVER_SANS}") >/dev/null 2>&1

chmod 0600 "${STATE_DIR}/ca.key" "${STATE_DIR}/server.key"
chmod 0644 "${STATE_DIR}/ca.pem" "${STATE_DIR}/server.pem" "${STATE_DIR}/server.csr"

echo "  CA:          ${STATE_DIR}/ca.pem (CA key retained alongside)"
echo "  Front cert:  ${STATE_DIR}/server.pem (SAN: ${SERVER_SANS})"
echo "Material is private state; it is never committed or baked into images."
