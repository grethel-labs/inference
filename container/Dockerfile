# The inference service as an image: Debian, llama.cpp's official release archive
# (pinned by SHA-256 in container/engine.json, checked by the service's own code),
# and this repository's Python. No compiler, no package manager use at run time.
#
#   docker build -f container/Dockerfile --build-arg BACKEND=cpu    -t inference .
#   docker build -f container/Dockerfile --build-arg BACKEND=vulkan -t inference:vulkan .

# debian:trixie-20261104-slim
FROM docker.io/library/debian@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2

ARG BACKEND=cpu
ARG TARGETARCH
ARG VERSION=0.0.0

# The same packages the host installer uses, without nftables. Debian's security
# updates since the base image was made are applied.
RUN set -eu; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -q; \
    apt-get upgrade -y -q; \
    extra=""; \
    if [ "$BACKEND" = "vulkan" ]; then extra="libvulkan1 mesa-vulkan-drivers"; fi; \
    apt-get install -y -q --no-install-recommends ca-certificates libgomp1 openssl python3 $extra; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*

COPY LICENSE /app/LICENSE
COPY bin/container /app/bin/container
COPY inference /app/inference
COPY models /app/models
COPY templates /app/templates
COPY container/engine.json /app/container/engine.json
COPY container/clamav.json /app/container/clamav.json
COPY container/yara-x.json /app/container/yara-x.json

# ClamAV, used only with INFERENCE_MALWARE_SCAN=on (docs/model-files.md): Debian's
# packages in the version pinned in container/clamav.json, kept only with their SHA-256.
# Its signatures are not part of the image: freshclam fetches them into /data/state.
# clamav-base needs a sysusers tool; installed here, with the package lists it comes from.
RUN set -eu; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -q; \
    apt-get install -y -q --no-install-recommends systemd-standalone-sysusers; \
    python3 -B /app/bin/container build-scanner --arch "$TARGETARCH" --format json; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*

# YARA-X supports mandatory whole-file verification of discovered artifacts.
RUN PYTHONPATH=/app TARGETARCH="$TARGETARCH" python3 -B -c \
    'import os; from inference.admission import install; install(os.environ["TARGETARCH"])'

# The engine: downloaded once, here, and kept only if it has its pinned checksum.
RUN set -eu; \
    python3 -B /app/bin/container build-engine --backend "$BACKEND" --arch "$TARGETARCH" --format json; \
    ln -s /app/bin/container /usr/local/bin/inference; \
    python3 -m compileall -q /app/inference; \
    groupadd --gid 10001 inference; \
    useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin inference; \
    mkdir -p /data/models /data/state /config; \
    chown -R 10001:10001 /data; \
    chmod 700 /data/state

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

LABEL org.opencontainers.image.title="inference" \
      org.opencontainers.image.description="llama.cpp's server behind an OpenAI-compatible API, with checked model downloads, a key per client and TLS" \
      org.opencontainers.image.source="https://github.com/grethel-labs/inference" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${VERSION}" \
      io.github.grethel-labs.inference.backend="${BACKEND}"

USER 10001:10001
WORKDIR /tmp
VOLUME ["/data"]
EXPOSE 9444
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/inference"]
CMD ["run"]
