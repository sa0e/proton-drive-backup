# Proton Drive Backup: web UI + scheduler around Proton's official proton-drive CLI.
FROM alpine:3.22

# Bump to upgrade the CLI. Its checksum is read from Proton's release manifest and verified.
ARG PROTON_DRIVE_VERSION=0.9.0
ARG TARGETARCH=amd64

RUN apk add --no-cache python3 tzdata su-exec libstdc++ libgcc ca-certificates curl

COPY docker/fetch-cli.py /tmp/fetch-cli.py
RUN python3 /tmp/fetch-cli.py "$PROTON_DRIVE_VERSION" "$TARGETARCH" /usr/local/bin/proton-drive \
 && chmod 755 /usr/local/bin/proton-drive \
 && rm /tmp/fetch-cli.py \
 && proton-drive --version

COPY app /app
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod 755 /entrypoint.sh && python3 -m compileall -q /app

# Everything the CLI and the app keep (session, cache, jobs, logs) lives under /config.
ENV CONFIG_DIR=/config \
    DATA_ROOT=/data \
    PORT=8080 \
    HOME=/config/home \
    XDG_DATA_HOME=/config/cli/data \
    XDG_STATE_HOME=/config/cli/state \
    XDG_CACHE_HOME=/config/cli/cache \
    PROTON_DRIVE_CREDENTIALS_STORE=unsafe_file \
    PUID=568 \
    PGID=568 \
    TZ=UTC \
    PYTHONUNBUFFERED=1

VOLUME /config
EXPOSE 8080
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
  CMD curl -fs -o /dev/null "http://127.0.0.1:${PORT}/" -u ":${UI_PASSWORD:-}" || exit 1

ENTRYPOINT ["/entrypoint.sh"]
CMD ["python3", "/app/server.py"]

LABEL org.opencontainers.image.title="Proton Drive Backup" \
      org.opencontainers.image.description="Scheduled one-way backups to Proton Drive with a small web UI, using Proton's official CLI"
