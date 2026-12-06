#!/usr/bin/env bash
# Mount the encrypted rclone remote and merge it with local media under /mnt/media.
# Consuming containers mount the parent folder with :rslave so /mnt/media propagates live.
set -euo pipefail

REMOTE="${CLOUD_REMOTE:-gdrive_crypt}"
LIB_DIRS="${CLOUD_LIBRARY_DIRS:-Shows,Movies}"
CACHE_MAX_SIZE="${CLOUD_CACHE_MAX_SIZE:-50G}"
CACHE_MAX_AGE="${CLOUD_CACHE_MAX_AGE:-168h}"
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
UPLOAD_ENABLED="${CLOUD_UPLOAD_ENABLED:-true}"
UPLOAD_INTERVAL_MIN="${CLOUD_UPLOAD_INTERVAL_MINUTES:-30}"

if [ -z "${CLOUD_MOUNT_EXTRA_FLAGS+x}" ]; then
    case "${REMOTE,,}" in
        gdrive*) CLOUD_MOUNT_EXTRA_FLAGS="--drive-pacer-min-sleep 10ms --drive-pacer-burst 200 --drive-chunk-size 64M" ;;
        *)       CLOUD_MOUNT_EXTRA_FLAGS="" ;;
    esac
fi
extra_mount_args=()
if [ -n "$CLOUD_MOUNT_EXTRA_FLAGS" ]; then
    read -r -a extra_mount_args <<< "$CLOUD_MOUNT_EXTRA_FLAGS"
fi

RCLONE_SRC="/config/rclone-src/rclone.conf"
RCLONE_CONF="/config/rclone/rclone.conf"
REMOTE_MNT="/mnt/remote"
MERGED_MNT="/mnt/merged"
SENTINEL=".cloud-mounted"

if [ ! -s "$RCLONE_SRC" ]; then
    echo "cloud: missing or empty $RCLONE_SRC" >&2
    exit 1
fi

# Copy read-only host config into a writable dir so rclone can atomically save
# refreshed OAuth access tokens without hitting EBUSY on a single-file bind mount.
mkdir -p /config/rclone "$REMOTE_MNT" "$MERGED_MNT" /cache
cp "$RCLONE_SRC" "$RCLONE_CONF"
chmod 600 "$RCLONE_CONF"

# Clear any stale FUSE mounts left behind by an unclean container stop.
fusermount3 -uz "$MERGED_MNT" 2>/dev/null || umount -l "$MERGED_MNT" 2>/dev/null || true
fusermount3 -uz "$REMOTE_MNT" 2>/dev/null || umount -l "$REMOTE_MNT" 2>/dev/null || true

# Ensure top-level folders and the recycle bin exist on the remote so mergerfs can
# execute server-side renames into .recyclebin without downloading cloud files locally.
IFS=',' read -ra dirs <<< "$LIB_DIRS"
for d in "${dirs[@]}"; do
    d="$(echo "$d" | xargs)"
    [ -z "$d" ] && continue
    mkdir -p "/local/$d"
    rclone --config "$RCLONE_CONF" mkdir "${REMOTE}:${d}" || true
done
mkdir -p /local/Downloads /local/.recyclebin
rclone --config "$RCLONE_CONF" mkdir "${REMOTE}:.recyclebin" || true

# Ensure the healthcheck sentinel exists on the remote itself (never on /local).
if ! rclone --config "$RCLONE_CONF" lsf "${REMOTE}:${SENTINEL}" --files-only 2>/dev/null | grep -qx "$SENTINEL"; then
    printf 'mounted\n' | rclone --config "$RCLONE_CONF" rcat "${REMOTE}:${SENTINEL}"
fi

# Start rclone VFS mount in the background; RC stays container-local on 127.0.0.1:5572.
rclone mount "${REMOTE}:" "$REMOTE_MNT" \
    --config "$RCLONE_CONF" \
    --allow-other \
    --uid "$PUID" \
    --gid "$PGID" \
    --umask 002 \
    --vfs-cache-mode full \
    --cache-dir /cache \
    --vfs-cache-max-size "$CACHE_MAX_SIZE" \
    --vfs-cache-max-age "$CACHE_MAX_AGE" \
    --vfs-read-chunk-size 32M \
    --vfs-read-chunk-size-limit 128M \
    --vfs-read-chunk-streams 0 \
    --vfs-read-ahead 8M \
    --vfs-read-wait 5ms \
    --vfs-fast-fingerprint \
    --no-checksum \
    --buffer-size 0 \
    --dir-cache-time 72h \
    --poll-interval 1m \
    "${extra_mount_args[@]}" \
    --rc \
    --rc-addr 127.0.0.1:5572 \
    --rc-no-auth \
    --log-level INFO &
RCLONE_PID=$!

# Wait for the remote sentinel to become visible through the FUSE mount.
ready=0
for _ in $(seq 1 60); do
    if [ -f "${REMOTE_MNT}/${SENTINEL}" ]; then
        ready=1
        break
    fi
    if ! kill -0 "$RCLONE_PID" 2>/dev/null; then
        echo "cloud: rclone mount exited early" >&2
        exit 1
    fi
    sleep 0.5
done

if [ "$ready" -ne 1 ]; then
    echo "cloud: timed out waiting for ${REMOTE_MNT}/${SENTINEL}" >&2
    kill "$RCLONE_PID" 2>/dev/null || true
    exit 1
fi

# Merge /local (first-found write target for fast imports & hardlinks) with /mnt/remote.
mergerfs \
    -o "allow_other,use_ino,cache.files=partial,dropcacheonclose=true,category.create=ff,moveonenospc=true,func.getattr=newest" \
    "/local:${REMOTE_MNT}" \
    "$MERGED_MNT"

echo "cloud: mounted ${REMOTE}: -> ${REMOTE_MNT} and merged /local + ${REMOTE_MNT} -> ${MERGED_MNT}"

MOVER_PID=""
cleanup() {
    echo "cloud: shutting down mounts"
    [ -n "$MOVER_PID" ] && kill "$MOVER_PID" 2>/dev/null || true
    fusermount3 -uz "$MERGED_MNT" 2>/dev/null || umount -l "$MERGED_MNT" 2>/dev/null || true
    kill -TERM "$RCLONE_PID" 2>/dev/null || true
    wait "$RCLONE_PID" 2>/dev/null || true
    fusermount3 -uz "$REMOTE_MNT" 2>/dev/null || umount -l "$REMOTE_MNT" 2>/dev/null || true
    exit 0
}
trap cleanup SIGTERM SIGINT

if [ "${UPLOAD_ENABLED,,}" = "true" ] || [ "$UPLOAD_ENABLED" = "1" ]; then
    (
        sleep 60
        while true; do
            /usr/local/bin/cloud-mover.sh || echo "cloud: mover pass failed (will retry)" >&2
            sleep "$((UPLOAD_INTERVAL_MIN * 60))"
        done
    ) &
    MOVER_PID=$!
else
    echo "cloud: background mover disabled (CLOUD_UPLOAD_ENABLED=${UPLOAD_ENABLED})"
fi

wait "$RCLONE_PID"
