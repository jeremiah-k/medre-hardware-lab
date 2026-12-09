# checkov:skip=CKV_DOCKER_2:Compose owns service health; the healthcheck is process liveness only.
# =============================================================================
# TLS front image for the hardware lab (profile `websocket`).
#
# LAB-OWNED. This image contains NO Meshtastic code: it runs the lab's
# TLS-terminating splice, which ends TLS with the lab's self-signed CA
# certificate and forwards the plaintext bytes to the meshtasticd
# PhoneAPI listener, so wss:// clients genuinely exercise CA
# verification against a lab-controlled chain.
#
# The certificate and key are NOT baked: they are generated per
# installation by lab/websocket/gen-certs.sh into the gitignored
# lab/state/websocket/ tree and mounted read-only (see compose.yaml).
#
# No hardware: no /dev mounts, no cap_add, no privileged mode, and no
# host ports. The front is reachable only on the private compose network.
# =============================================================================

FROM python:3.15-slim-bookworm@sha256:703fe652e2a2e47adbeaad9e7513221004a80f013c7c2e01a5ddccf2854c43cc

ARG VCS_REF
LABEL org.opencontainers.image.title="WebSocket TLS front (hardware-lab)" \
    org.opencontainers.image.description="Lab-owned TLS-terminating splice between wss:// clients and the meshtasticd PhoneAPI listener" \
    org.opencontainers.image.revision="${VCS_REF:-unknown}"

RUN mkdir -p /app && chown 1000:1000 /app

COPY lab/websocket/tls_front.py /app/tls_front.py

ENV PYTHONUNBUFFERED=1
ENV PATH=/usr/local/bin:/usr/bin:/bin

USER 1000:1000

WORKDIR /app

CMD ["python3", "/app/tls_front.py", "--listen-host", "0.0.0.0", "--listen-port", "8443", "--upstream-host", "meshtasticd-ws", "--upstream-port", "4404", "--cert", "/etc/websocket-front/server.pem", "--key", "/etc/websocket-front/server.key"]
