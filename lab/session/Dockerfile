# checkov:skip=CKV_DOCKER_2:Compose probes service health (urllib capabilities endpoint).
# Debian packages follow the live pinned distribution and oxen repositories; the
# SOGS application source is the pinned sources.lock.json checkout baked below.
# hadolint global ignore=DL3008,DL3022
# =============================================================================
# PySOGS lab image: the pinned reference server (sources.lock.json
# session-pysogs) baked at /opt/sogs over the oxen deb dependency closure.
#
# PySOGS publishes no official image: the maintained Session Communities
# server is session-pysogs (what the official Session Communities run), and
# its compiled Session/Oxen bindings (python3-session-util, python3-oxenmq,
# python3-oxenc) have no PyPI wheels, so the deb.oxen.io repository provides
# the dependency closure (python3-sogs pulls the rest). The pinned checkout
# is baked at /opt/sogs and shadows the deb's sogs module via PYTHONPATH;
# the probe and the bring-up record verify the running sogs package is the
# baked source.
#
# /data is pre-owned by the runtime user so fresh named volumes seed
# 1000:1000 state and the whole bring-up path runs unprivileged (same
# mechanism as the synapse wrapper).
#
# The digest pin is tracked by Renovate's dockerfile manager (see
# renovate.json); compose references this build via medre-lab/sogs-lab.
# =============================================================================
# Pinned upstream base (Renovate tracks this FROM digest): 24.04.
FROM ubuntu:24.04@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && curl -fsSL https://deb.oxen.io/pub.gpg -o /usr/share/keyrings/oxen.gpg \
    && printf '%s\n' 'deb [signed-by=/usr/share/keyrings/oxen.gpg] https://deb.oxen.io noble main' >/etc/apt/sources.list.d/oxen.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        python3-sogs \
        python3-session-util \
        uwsgi \
        uwsgi-plugin-python3 \
    && rm -rf /var/lib/apt/lists/*

# The whole sogs package: Flask resolves the template and static folders
# against the package directory (sogs/templates, sogs/static).
COPY --from=session-pysogs-src sogs /opt/sogs/sogs
COPY lab/session/sogs.ini lab/session/uwsgi-sogs.ini lab/session/entrypoint.sh /opt/sogs/

RUN chmod 0755 /opt/sogs/entrypoint.sh \
    && mkdir -p /data \
    && chown 1000:1000 /data

ENV PYTHONPATH=/opt/sogs \
    SOGS_CONFIG=/opt/sogs/sogs.ini \
    PYTHONUNBUFFERED=1

USER 1000:1000

ENTRYPOINT ["/opt/sogs/entrypoint.sh"]
