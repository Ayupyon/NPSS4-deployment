ARG PYTHON_VERSION=3.15
FROM python:${PYTHON_VERSION}-slim

ARG TARGETARCH
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential ca-certificates cargo curl git libffi-dev libssl-dev pkg-config tini util-linux \
    && rm -rf /var/lib/apt/lists/* \
    && arch="${TARGETARCH:-$(dpkg --print-architecture)}" \
    && case "$arch" in amd64|arm64) ;; *) exit 1 ;; esac \
    && curl --fail --silent --show-error --location --retry 3 \
        "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$arch" \
        --output /usr/local/bin/cloudflared \
    && chmod 0755 /usr/local/bin/cloudflared

COPY entrypoint-watcher.sh entrypoint-server.sh entrypoint-admin-api.sh entrypoint-tunnel.sh /usr/local/bin/
RUN chmod 0755 /usr/local/bin/entrypoint-*.sh \
    && mkdir -p /app /opt/venv /config /runtime /keys

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
ENTRYPOINT ["/usr/bin/tini", "-g", "--"]
