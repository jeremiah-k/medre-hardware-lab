# Fake libsimplex builder for the MEDRE hardware lab.
#
# The product IS the native library: the real adapter worker (spawned by
# medre.adapters.simplexchat.session with SIMPLEX_LIBS_DIR set from the
# adapter's libs_dir config) dlopens libsimplex.so via the pinned
# simplex_chat SDK and exchanges JSON over eight chat_* C ABI functions
# (see fake_native.c for the derivation). The image bakes the built lib
# at /app/libs/libsimplex.so; the compose service (simplex-fake) publishes
# that file to the gitignored lab/state/simplex-fake/libs bind at
# /published on every start, so host-side consumers always find the
# baked artifact.
FROM debian:bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY build.sh fake_native.c /app/
RUN sh build.sh

# /published is the compose bind (lab/state/simplex-fake/libs); the
# entrypoint republishes idempotently and holds the container so the rig
# sees a restartable fixture whose healthcheck verifies the published
# file, not a one-shot builder.
CMD ["sh", "-c", "install -m 0755 /app/libs/libsimplex.so /published/libsimplex.so && exec sleep infinity"]
