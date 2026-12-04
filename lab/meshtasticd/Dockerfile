# checkov:skip=CKV_DOCKER_2:Compose probes service health (/proc process scan).
# =============================================================================
# meshtasticd lab image: unprivileged-runtime wrapper around the upstream
# meshtastic/meshtasticd alpha image.
#
# The upstream image declares VOLUME /var/lib/meshtasticd, ships NO /data,
# and runs everything as root (Cmd: meshtasticd --fsdir=/var/lib/meshtasticd).
# Pre-owning /data and /var/lib/meshtasticd for uid 1000 (the compose user:)
# lets the lab services run unprivileged: Docker seeds fresh named volumes
# with the image's directory ownership, so meshtasticd writes its state
# (--fsdir=/data) as uid 1000 with no root-mode bootstrap in the bring-up
# path (same mechanism as the mmrelay/medre lab images). Compose mounts a
# tmpfs over /var/lib/meshtasticd (unused when --fsdir=/data; verified empty)
# so the image's VOLUME declaration no longer mints an orphaned anonymous
# volume per container.
#
# The base tracks the alpha firmware channel by owner directive: the
# floating alpha tag, not a digest pin (Renovate is disabled for this
# image, see renovate.json — the digest it tracked froze at 2.7.26.54e0d8d
# when upstream stopped publishing the latest tag). lab/up.sh records the
# declared base, the running firmware version and the local image id in
# lab/VERSION at each bring-up, and its fallback digest line pins a
# known-good build for a reproducible re-run. Compose references this
# build via medre-lab/meshtasticd-lab.
# =============================================================================
# Upstream base (owner directive: track the alpha firmware channel).
FROM meshtastic/meshtasticd:alpha

RUN mkdir -p /data /var/lib/meshtasticd && chown -R 1000:1000 /data /var/lib/meshtasticd

USER 1000:1000
