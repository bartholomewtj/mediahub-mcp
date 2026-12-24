#!/usr/bin/env bash
# Zero-gap mover: copies aged local library files to the encrypted remote, refreshes the
# live rclone VFS directory cache, verifies each file is visible with matching byte size
# on /mnt/remote, and only then removes the local copy. Never touches /local/Downloads.
set -euo pipefail
source "$(dirname "$0")/retention.sh"

LOCK="/tmp/cloud-mover.lock"
exec 9>"$LOCK"
if ! flock -n 9; then
    echo "cloud-mover: already running, skipping"
    exit 0
fi

REMOTE="${CLOUD_REMOTE:-gdrive_crypt}"
LIB_DIRS="${CLOUD_LIBRARY_DIRS:-Shows,Movies}"
MIN_AGE="${CLOUD_MIN_AGE:-24h}"
BWLIMIT="${CLOUD_BWLIMIT:-07:00,1M 00:00,4M}"
MAX_TRANSFER="${CLOUD_MAX_TRANSFER:-700G}"
if [ -z "${CLOUD_MOVER_EXTRA_FLAGS+x}" ]; then
    case "${REMOTE,,}" in
        gdrive*) CLOUD_MOVER_EXTRA_FLAGS="--drive-chunk-size 64M" ;;
        *)       CLOUD_MOVER_EXTRA_FLAGS="" ;;
    esac
fi
extra_mover_args=()
if [ -n "$CLOUD_MOVER_EXTRA_FLAGS" ]; then
    read -r -a extra_mover_args <<< "$CLOUD_MOVER_EXTRA_FLAGS"
fi
RCLONE_CONF="/config/rclone/rclone.conf"
REMOTE_MNT="/mnt/remote"
RC_URL="http://127.0.0.1:5572"

# Allow one-off pilot overrides: cloud-mover.sh --min-age 0s --path "Movies/Some Movie"
CUSTOM_PATH=""
while [ $# -gt 0 ]; do
    case "$1" in
        --min-age) MIN_AGE="${2:?--min-age needs a value}"; shift ;;
        --path) CUSTOM_PATH="${2:?--path needs a relative path under /local}"; shift ;;
        *) echo "usage: cloud-mover.sh [--min-age DURATION] [--path REL_PATH]" >&2; exit 2 ;;
    esac
    shift
done

if [ ! -f "${REMOTE_MNT}/.cloud-mounted" ]; then
    echo "cloud-mover: remote mount sentinel missing, aborting" >&2
    exit 1
fi

move_dir() {
    local rel="$1"
    local src="/local/${rel}"
    local dst="${REMOTE}:${rel}"
    local rem="${REMOTE_MNT}/${rel}"

    [ -d "$src" ] || return 0

    # Parse MIN_AGE into find -mmin cutoff so local verification matches rclone's filter.
    local min_minutes=0
    case "$MIN_AGE" in
        0|0s|0m|0h|0d) min_minutes=0 ;;
        *s) min_minutes=$(( ${MIN_AGE%s} / 60 )) ;;
        *m) min_minutes="${MIN_AGE%m}" ;;
        *h) min_minutes=$(( ${MIN_AGE%h} * 60 )) ;;
        *d) min_minutes=$(( ${MIN_AGE%d} * 1440 )) ;;
        *)  min_minutes=1440 ;;
    esac

    # Find eligible local files first to avoid unnecessary rclone API calls when idle.
    local -a candidates=() age=()
    if [ "$min_minutes" -gt 0 ]; then
        age=(-mmin "+${min_minutes}")
    fi
    mapfile -d '' -t candidates < <(find "$src" -type f "${age[@]}" \
        ! -name '*.part' ! -name '*.!qB' ! -name '.DS_Store' ! -name 'Thumbs.db' ! -name '.cloud-mounted' -print0)
    (( ${#candidates[@]} )) || return 0

    echo "cloud-mover: uploading eligible files from ${rel} (min-age=${MIN_AGE}, bwlimit=${BWLIMIT})"
    local -a copy_args=(
        --config "$RCLONE_CONF"
        --bwlimit "$BWLIMIT"
        --transfers 2
        --checkers 4
        --tpslimit 8
        --tpslimit-burst 8
        "${extra_mover_args[@]}"
        --max-transfer "$MAX_TRANSFER"
        --exclude '*.part'
        --exclude '*.!qB'
        --exclude '.DS_Store'
        --exclude 'Thumbs.db'
        --exclude '.cloud-mounted'
        --stats 60s
        --stats-one-line
        --log-level INFO
    )
    if [ "$min_minutes" -gt 0 ]; then
        copy_args+=(--min-age "$MIN_AGE")
    fi

    rclone copy "$src" "$dst" "${copy_args[@]}"

    # Refresh the top-level library folder in the live FUSE mount cache before unlinking any local copy.
    # Refreshing only a brand-new subfolder can miss when its parent dir cache hasn't seen it yet.
    local top_dir="${rel%%/*}"
    rclone rc --url "$RC_URL" vfs/refresh "dir=${top_dir}" recursive=true >/dev/null 2>&1 \
        || rclone rc --url "$RC_URL" vfs/refresh recursive=true >/dev/null 2>&1 || true

    local removed=0
    for local_file in "${candidates[@]}"; do
        [[ -z "${retained[$local_file]:-}" ]] || continue
        [ -f "$local_file" ] || continue
        local tail="${local_file#"$src"/}"
        local remote_file="${rem}/${tail}"
        if [ -f "$remote_file" ]; then
            local lsize rsize
            lsize="$(stat -c %s "$local_file" 2>/dev/null || echo -1)"
            rsize="$(stat -c %s "$remote_file" 2>/dev/null || echo -2)"
            if [ "$lsize" -ge 0 ] && [ "$lsize" = "$rsize" ]; then
                rm -f "$local_file"
                removed=$((removed + 1))
            fi
        fi
    done

    # Prune now-empty subdirectories inside $src without removing $src itself.
    find "$src" -mindepth 1 -type d -empty -delete 2>/dev/null || true
    echo "cloud-mover: verified and cleared ${removed} local file(s) from ${rel}"
}

if [ -n "$CUSTOM_PATH" ]; then
    move_dir "$CUSTOM_PATH"
    exit 0
fi

# Collect leaf/title directories (e.g. Movies/<Movie> and Shows/<Show>/<Season>) and
# process smallest first so local disk space is reclaimed incrementally every few hours.
work_dirs=()
roots=()
IFS=',' read -ra dirs <<< "$LIB_DIRS"
for d in "${dirs[@]}"; do
    d="$(echo "$d" | xargs)"
    [ -z "$d" ] && continue
    [ -d "/local/$d" ] || continue
    roots+=("/local/$d")
    while IFS= read -r sub; do
        [ -d "$sub" ] || continue
        work_dirs+=("${sub#/local/}")
    done < <(
        find "/local/$d" -mindepth 1 -maxdepth 2 -type d \
            -exec sh -c 'for p; do find "$p" -maxdepth 1 -type f -print -quit | grep -q . && du -sk "$p"; done' _ {} + \
            2>/dev/null | sort -n | cut -f2-
    )
done

select_recent "${CLOUD_RECENT_BYTES:-40000000000}" "${CLOUD_RECENT_MINUTES:-10080}" "${roots[@]}"
for rel in "${work_dirs[@]}"; do
    move_dir "$rel"
done

# Prune any now-empty title directories left behind under each top-level library folder.
for d in "${dirs[@]}"; do
    d="$(echo "$d" | xargs)"
    [ -n "$d" ] && [ -d "/local/$d" ] && find "/local/$d" -mindepth 1 -type d -empty -delete 2>/dev/null || true
done
