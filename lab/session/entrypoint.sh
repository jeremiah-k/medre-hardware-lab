#!/usr/bin/env bash
# =============================================================================
# SOGS lane entrypoint: seed state, then exec uwsgi as the container user.
#
# The seed steps are idempotent and run on every start so a reused volume
# resumes and a fresh volume is usable immediately:
#   1. the uploads directory must exist before sogs loads its config;
#   2. `--initialize` runs only while the database is missing (it refuses
#      an existing schema); it creates the database schema and lets sogs
#      generate and persist its own server key (the operator never supplies
#      one). A reused volume resumes with its recorded key: the blinded-id
#      domain of every qualified user stays stable across restarts;
#   3. the seeded qualification room is created only when missing.
# No setuid anywhere: sogs refuses root and the image runs 1000:1000.
# =============================================================================
set -euo pipefail

cd /opt/sogs

install -d -m 0750 /data/uploads

if [[ ! -e /data/sogs.db ]]; then
	python3 -msogs --initialize
fi

if ! rooms="$(python3 -msogs -L 2>/dev/null)" || ! grep -qx interop <<<"${rooms}"; then
	python3 -msogs --add-room interop --name 'MEDRE Lab Interop' \
		--description 'Hardware lab Session Communities qualification room'
fi

echo "sogs seeding settled; starting uwsgi on :3030"
exec uwsgi --ini /opt/sogs/uwsgi-sogs.ini
