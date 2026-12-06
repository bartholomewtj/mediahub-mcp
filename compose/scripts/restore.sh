#!/usr/bin/env bash
# One-command verified restore for MediaHub named volumes.
# Always validates EVERY selected .tgz archive with `tar -tzf` BEFORE stopping any container
# or clearing any volume.
#
#   ./compose/mh.sh restore --list [--from-cloud]
#   ./compose/mh.sh restore --dry-run [latest|<stamp>] [--volume <name>] [--from-cloud]
#   ./compose/mh.sh restore [latest|<stamp>] [--volume <name>] [--from-cloud]
set -euo pipefail

list_only=0
dry_run=0
from_cloud=0
volume_arg=""
stamp_arg="latest"
stamp_seen=0

while [ $# -gt 0 ]; do
    case "$1" in
        --list) list_only=1 ;;
        --dry-run) dry_run=1 ;;
        --from-cloud) from_cloud=1 ;;
        --volume) volume_arg="${2:?--volume needs a volume or service name}"; shift ;;
        -h|--help)
            echo "usage: restore.sh [--list] [--dry-run] [--volume <name>] [--from-cloud] [<stamp|latest>]"
            exit 0
            ;;
        -*)
            echo "unknown option: $1" >&2
            exit 2
            ;;
        *)
            if [ "$stamp_seen" = 1 ]; then
                echo "unexpected argument: $1" >&2
                exit 2
            fi
            stamp_arg="$1"
            stamp_seen=1
            ;;
    esac
    shift
done

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mh="${MEDIAHUB_MH:-$here/../mh.sh}"
mh_home="${MEDIAHUB_HOME:-$HOME/.mediahub}"
stack_env="$mh_home/stack.env"
backups_root="$mh_home/backups"
project="${COMPOSE_PROJECT_NAME:-mediahub}"

setting() {
    if [ -n "${!1:-}" ]; then printf '%s' "${!1}"; return; fi
    local v=""
    [ -f "$stack_env" ] && v="$(sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$stack_env" | tail -n1 | tr -d '\r"'"'"' ')"
    printf '%s' "${v:-$2}"
}

cloud="$(setting MEDIAHUB_CLOUD none)"
cloud_remote="$(setting CLOUD_REMOTE gdrive_crypt)"
rclone_conf="$mh_home/rclone.conf"

rclone_run() {
    if [ ! -s "$rclone_conf" ]; then
        echo "FAIL: --from-cloud requires $rclone_conf" >&2
        exit 1
    fi
    MSYS_NO_PATHCONV=1 docker run --rm \
        -v "${rclone_conf}:/config/rclone-src/rclone.conf:ro" \
        "$@"
}

if [ "$list_only" = 1 ]; then
    echo "Local backups ($backups_root):"
    if [ -d "$backups_root" ]; then
        stamps="$(ls -1 "$backups_root" 2>/dev/null | grep -E '^[0-9]{8}-[0-9]{6}$' | sort -r || true)"
        if [ -z "$stamps" ]; then
            echo "  (none)"
        else
            for s in $stamps; do
                cnt="$(find "$backups_root/$s" -maxdepth 1 -name '*.tgz' 2>/dev/null | wc -l | tr -d ' ')"
                sz="$(du -sh "$backups_root/$s" 2>/dev/null | cut -f1)"
                printf '  %-18s %2s archive(s)  %s\n' "$s" "$cnt" "$sz"
            done
        fi
    else
        echo "  (none)"
    fi
    if [ "$from_cloud" = 1 ]; then
        echo ""
        echo "Remote cloud backups (${cloud_remote}:_backups/):"
        remote_stamps="$(rclone_run -e "CLOUD_REMOTE=${cloud_remote}" --entrypoint bash mediahub-cloud:local -c '
            set -euo pipefail
            cp /config/rclone-src/rclone.conf /tmp/rclone.conf && chmod 600 /tmp/rclone.conf
            rclone --config /tmp/rclone.conf lsf --dirs-only "${CLOUD_REMOTE}:_backups" 2>/dev/null | sed "s#/$##" | grep -E "^[0-9]{8}-[0-9]{6}$" | sort -r || true
        ')"
        if [ -z "$remote_stamps" ]; then
            echo "  (none)"
        else
            for s in $remote_stamps; do
                echo "  $s"
            done
        fi
    fi
    exit 0
fi

tmp_dir=""
stopped_mode=""
stopped_svc=""
cleanup() {
    if [ "$stopped_mode" = "down" ]; then
        "$mh" up -d >/dev/null || true
    elif [ "$stopped_mode" = "stop" ]; then
        "$mh" start >/dev/null || true
    elif [ "$stopped_mode" = "svc" ] && [ -n "$stopped_svc" ]; then
        "$mh" start "$stopped_svc" >/dev/null || true
    fi
    stopped_mode=""
    if [ -n "$tmp_dir" ] && [ -d "$tmp_dir" ]; then
        rm -rf "$tmp_dir"
    fi
}
trap cleanup EXIT

src_dir=""
stamp="$stamp_arg"

if [ "$from_cloud" = 1 ]; then
    if [ "$stamp" = "latest" ]; then
        stamp="$(rclone_run -e "CLOUD_REMOTE=${cloud_remote}" --entrypoint bash mediahub-cloud:local -c '
            set -euo pipefail
            cp /config/rclone-src/rclone.conf /tmp/rclone.conf && chmod 600 /tmp/rclone.conf
            rclone --config /tmp/rclone.conf lsf --dirs-only "${CLOUD_REMOTE}:_backups" 2>/dev/null | sed "s#/$##" | grep -E "^[0-9]{8}-[0-9]{6}$" | sort -r | head -n1 || true
        ')"
        [ -n "$stamp" ] || { echo "FAIL: no cloud backups found under ${cloud_remote}:_backups/" >&2; exit 1; }
    fi
    tmp_dir="$(mktemp -d)"
    echo "Downloading cloud backup ${cloud_remote}:_backups/${stamp}/ for verification..."
    rclone_run -v "${tmp_dir}:/dst" -e "CLOUD_REMOTE=${cloud_remote}" -e "STAMP=${stamp}" --entrypoint bash mediahub-cloud:local -c '
        set -euo pipefail
        cp /config/rclone-src/rclone.conf /tmp/rclone.conf && chmod 600 /tmp/rclone.conf
        rclone --config /tmp/rclone.conf copy "${CLOUD_REMOTE}:_backups/${STAMP}" /dst
    '
    src_dir="$tmp_dir"
else
    if [ "$stamp" = "latest" ]; then
        if [ -d "$backups_root" ]; then
            stamp="$(ls -1 "$backups_root" 2>/dev/null | grep -E '^[0-9]{8}-[0-9]{6}$' | sort -r | head -n1 || true)"
        else
            stamp=""
        fi
        [ -n "$stamp" ] || { echo "FAIL: no local backups found in $backups_root" >&2; exit 1; }
    fi
    src_dir="$backups_root/$stamp"
    [ -d "$src_dir" ] || { echo "FAIL: backup folder not found: $src_dir" >&2; exit 1; }
fi

# Resolve which .tgz archives to restore.
archives=()
if [ -n "$volume_arg" ]; then
    cand=""
    for try in "${volume_arg}.tgz" "${project}_${volume_arg}.tgz" "${project}_${volume_arg}-config.tgz"; do
        if [ -f "$src_dir/$try" ]; then
            cand="$try"
            break
        fi
    done
    if [ -z "$cand" ]; then
        echo "FAIL: volume '$volume_arg' not found in backup $stamp. Available:" >&2
        ls -1 "$src_dir"/*.tgz 2>/dev/null | xargs -r -n1 basename >&2 || true
        exit 1
    fi
    archives+=("$cand")
else
    while IFS= read -r f; do
        [ -n "$f" ] && archives+=("$(basename "$f")")
    done < <(find "$src_dir" -maxdepth 1 -type f -name '*.tgz' | sort)
fi

if [ "${#archives[@]}" -eq 0 ]; then
    echo "FAIL: no .tgz archives found in $src_dir" >&2
    exit 1
fi

# Validate EVERY archive with tar -tzf BEFORE stopping any container or clearing any volume.
echo "Verifying ${#archives[@]} archive(s) from $stamp..."
for a in "${archives[@]}"; do
    MSYS_NO_PATHCONV=1 docker run --rm -v "${src_dir}:/src:ro" alpine:3.20 tar -tzf "/src/$a" >/dev/null \
        || { echo "FAIL: archive integrity check failed for $a; nothing was stopped or modified" >&2; exit 1; }
    echo "  OK  $a"
done

service_for_volume() {
    local v="${1%.tgz}"
    case "$v" in
        *_sonarr-config) echo "sonarr" ;;
        *_radarr-config) echo "radarr" ;;
        *_prowlarr-config) echo "prowlarr" ;;
        *_qbittorrent-config) echo "qbittorrent" ;;
        *_plex-config) echo "plex" ;;
        *_bazarr-config) echo "bazarr" ;;
        *_mediahub-data|*_mediahub-taste) echo "mediahub" ;;
        *) echo "" ;;
    esac
}

stop_action="stop-all"
target_svc=""
if [ -n "$volume_arg" ]; then
    target_svc="$(service_for_volume "${archives[0]}")"
    if [ -n "$target_svc" ]; then
        stop_action="stop-svc"
    fi
elif [ "$cloud" = "rclone" ]; then
    stop_action="down-all"
fi

if [ "$dry_run" = 1 ]; then
    echo ""
    echo "Dry run — nothing stopped or modified."
    echo "  Source:  $stamp ($([ "$from_cloud" = 1 ] && echo "cloud:${cloud_remote}:_backups/$stamp" || echo "$src_dir"))"
    case "$stop_action" in
        stop-svc) echo "  Stop:    mh stop $target_svc (then mh start $target_svc)" ;;
        down-all) echo "  Stop:    mh down (cloud active; then mh up -d)" ;;
        stop-all) echo "  Stop:    mh stop (then mh start)" ;;
    esac
    echo "  Volumes to clear & restore:"
    for a in "${archives[@]}"; do
        echo "    - ${a%.tgz} <- $a"
    done
    exit 0
fi

# Stop affected container(s).
case "$stop_action" in
    stop-svc)
        echo "Stopping $target_svc..."
        "$mh" stop "$target_svc" >/dev/null
        stopped_mode="svc"
        stopped_svc="$target_svc"
        ;;
    down-all)
        echo "Stopping full stack (cloud active)..."
        "$mh" down >/dev/null
        stopped_mode="down"
        ;;
    stop-all)
        echo "Stopping stack..."
        "$mh" stop >/dev/null
        stopped_mode="stop"
        ;;
esac

for a in "${archives[@]}"; do
    vol="${a%.tgz}"
    echo "Restoring $vol from $a..."
    docker volume create "$vol" >/dev/null
    MSYS_NO_PATHCONV=1 docker run --rm -v "${vol}:/dst" -v "${src_dir}:/src:ro" alpine:3.20 \
        sh -c "find /dst -mindepth 1 -maxdepth 1 -exec rm -rf {} + && tar -xzf '/src/$a' -C /dst"
done

echo "Restarting..."
cleanup
echo "Restore complete ($stamp, ${#archives[@]} volume(s))."
