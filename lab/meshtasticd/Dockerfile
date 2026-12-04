# checkov:skip=CKV_DOCKER_2:Compose probes service health (/proc process scan).
# =============================================================================
# meshtasticd lab image: unprivileged-runtime wrapper around the pinned
# upstream meshtastic/meshtasticd daily image.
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
# The digest pin is tracked by Renovate's dockerfile manager (see
# renovate.json); compose references this build via medre-lab/meshtasticd-lab.
# =============================================================================
# Pinned upstream base (Renovate tracks this FROM digest): 2.7.26.54e0d8d (built 2026-06-29T17:28:44Z).
FROM meshtastic/meshtasticd@sha256:23e92b1331a3a471eaef0c63cbca4365ca40b3111a9781cfdbe5a5114e5773d4

RUN mkdir -p /data /var/lib/meshtasticd && chown -R 1000:1000 /data /var/lib/meshtasticd

USER 1000:1000
