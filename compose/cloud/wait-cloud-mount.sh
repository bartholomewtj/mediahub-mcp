#!/bin/sh
# Wait for the cloud overlay's merged mount before starting the container's /init.
# Docker Desktop restarts containers concurrently after a host reboot and ignores
# depends_on: service_healthy, which otherwise lets qBittorrent open its torrents
# before /media is mounted and mark them missingFiles.
set -eu

SENTINEL="${CLOUD_SENTINEL:-/media/.cloud-mounted}"
WAIT_SECONDS="${CLOUD_MOUNT_WAIT_SECONDS:-180}"
INIT_CMD="${CLOUD_INIT_CMD:-/init}"

trap 'exit 0' TERM INT

i=0
while [ ! -f "$SENTINEL" ]; do
    if [ "$i" -eq 0 ]; then
        echo "wait-cloud-mount: waiting for $SENTINEL (up to ${WAIT_SECONDS}s)..."
    fi
    if [ "$i" -ge "$WAIT_SECONDS" ]; then
        echo "wait-cloud-mount: $SENTINEL did not appear after ${WAIT_SECONDS}s; exiting so Docker restarts" >&2
        exit 1
    fi
    sleep 1
    i=$((i + 1))
done

if [ "$i" -gt 0 ]; then
    echo "wait-cloud-mount: $SENTINEL is ready after ${i}s; starting $INIT_CMD"
fi

exec "$INIT_CMD" "$@"
