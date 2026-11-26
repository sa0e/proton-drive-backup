#!/bin/sh
# Start as root only long enough to make /config writable for PUID:PGID, then drop privileges.
# Set PUID=0 to keep running as root (e.g. to read datasets the apps user can't).
set -eu

mkdir -p "$CONFIG_DIR" "$HOME" "$XDG_DATA_HOME" "$XDG_STATE_HOME" "$XDG_CACHE_HOME"

if [ "$(id -u)" = "0" ] && [ "${PUID}" != "0" ]; then
    chown -R "${PUID}:${PGID}" "$CONFIG_DIR"
    chmod 700 "$CONFIG_DIR"
    exec su-exec "${PUID}:${PGID}" "$@"
fi

exec "$@"
