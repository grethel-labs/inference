# The inference gateway as an image: Debian, this repository's Python, and the pinned
# official releases of the Codex CLI (with its bubblewrap) and Ollama, each checked
# against its SHA-256 in container/gateway-tools.json by the gateway's own code. Google's
# Antigravity CLI is not in the image: it is downloaded, checked the same way, into the
# tools volume when someone signs in to Gemini.
#
#   docker build -f container/gateway.Dockerfile -t inference-gateway .

# debian:trixie-20261104-slim
FROM docker.io/library/debian@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2

ARG TARGETARCH
ARG VERSION=0.0.0

# python3-cryptography: the keys of cloud connections are encrypted at rest. zstd only
# unpacks Ollama's archive while building and is removed after.
RUN set -eu; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update -q; \
    apt-get upgrade -y -q; \
    apt-get install -y -q --no-install-recommends ca-certificates openssl python3 python3-cryptography zstd; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/*

COPY LICENSE /app/LICENSE
COPY bin/gateway /app/bin/gateway
COPY inference /app/inference
COPY gateway /app/gateway
COPY models /app/models
COPY templates /app/templates
COPY container/gateway-tools.json /app/container/gateway-tools.json

RUN set -eu; \
    python3 -B /app/bin/gateway build-tools --arch "$TARGETARCH" --opt /opt/gateway; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get purge -y -q zstd; \
    apt-get autoremove -y -q; \
    rm -rf /var/lib/apt/lists/* /var/cache/apt/archives/* /var/log/apt /var/log/dpkg.log; \
    ln -s /app/bin/gateway /usr/local/bin/gateway; \
    python3 -m compileall -q /app/inference /app/gateway; \
    groupadd --gid 10001 gateway; \
    useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin gateway; \
    mkdir -p /data/state /data/tools; \
    chown -R 10001:10001 /data; \
    chmod 700 /data/state /data/tools

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

LABEL org.opencontainers.image.title="inference-gateway" \
      org.opencontainers.image.description="One OpenAI-compatible API for local models, subscription CLIs and cloud APIs, with a management page" \
      org.opencontainers.image.source="https://github.com/grethel-labs/inference" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${VERSION}"

USER 10001:10001
WORKDIR /tmp
VOLUME ["/data/state", "/data/tools"]
EXPOSE 9445
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/local/bin/gateway"]
CMD ["run"]
