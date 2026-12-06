#!/usr/bin/env bash
# Tar every named volume into <MEDIAHUB_HOME>/backups/<stamp>/ (default ~/.mediahub).
# Stops the stack first so SQLite files are consistent, verifies every archive with
# `tar -tzf` before pruning older backups, and restarts the stack. Keeps the newest
# --keep backups (default 4). Run it from cron.
#
#   ./backup.sh                # stop, back up, verify, start
#   ./backup.sh --no-stop      # hot copy (WAL files included; fine for a quick safety net)
#   ./backup.sh --keep 8
#   ./backup.sh --offsite      # also mirror verified backup to ${CLOUD_REMOTE}:_backups/<stamp>/
#   ./backup.sh --force        # stop even if mediahub-cloud is unhealthy
set -euo pipefail

stop=1
keep=4
offsite=0
offsite_explicit=0
force=0
while [ $# -gt 0 ]; do
    case "$1" in
        --no-stop) stop=0 ;;
        --keep) keep="${2:?--keep needs a number}"; shift ;;
        --offsite) offsite=1; offsite_explicit=1 ;;
        --force) force=1 ;;
        -h|--help)
            echo "usage: backup.sh [--no-stop] [--keep N] [--offsite] [--force]"
            exit 0
            ;;
        *) echo "usage: backup.sh [--no-stop] [--keep N] [--offsite] [--force]" >&2; exit 2 ;;
    esac
    shift
done

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mh="${MEDIAHUB_MH:-$here/../mh.sh}"
mh_home="${MEDIAHUB_HOME:-$HOME/.mediahub}"
stack_env="$mh_home/stack.env"
project="${COMPOSE_PROJECT_NAME:-mediahub}"

setting() {
    if [ -n "${!1:-}" ]; then printf '%s' "${!1}"; return; fi
    local v=""
    [ -f "$stack_env" ] && v="$(sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$stack_env" | tail -n1 | tr -d '\r"'"'"' ')"
    printf '%s' "${v:-$2}"
}

prefix="$(setting MEDIAHUB_PREFIX '')"
cloud="$(setting MEDIAHUB_CLOUD none)"
cloud_remote="$(setting CLOUD_REMOTE gdrive_crypt)"
backup_offsite="$(setting BACKUP_OFFSITE false)"
case "${backup_offsite,,}" in
    1|true|yes|on) offsite=1 ;;
esac

# Degraded-cloud pre-stop guard: do not knock down an unhealthy cloud mount unless --force.
if [ "$cloud" = "rclone" ] && [ "$stop" = 1 ] && [ "$force" = 0 ]; then
    cloud_box="${prefix}mediahub-cloud"
    cloud_state="$(docker inspect --format '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$cloud_box" 2>/dev/null || echo 'missing|')"
    IFS='|' read -r c_status c_health <<< "$cloud_state"
    if [ "$c_status" != "running" ] || [ "$c_health" != "healthy" ]; then
        echo "WARNING: $cloud_box is unhealthy or not running (${c_status}${c_health:+, $c_health})." >&2
        echo "WARNING: Switching to --no-stop hot backup to avoid knocking down a degraded cloud mount (pass --force to override)." >&2
        stop=0
    fi
fi

root="$mh_home/backups"
stamp="$(date +%Y%m%d-%H%M%S)"
dest="$root/$stamp"
mkdir -p "$dest"

stopped=0
cleanup() {
    if [ "$stopped" = 1 ]; then
        "$mh" start >/dev/null || true
        stopped=0
    fi
}
trap cleanup EXIT

if [ "$stop" = 1 ]; then
    "$mh" stop >/dev/null
    stopped=1
fi

vols="$(docker volume ls --format '{{.Name}}' | grep "^${project}_" | grep -v '_cloud-cache$' || true)"
for v in $vols; do
    MSYS_NO_PATHCONV=1 docker run --rm -v "$v:/src:ro" -v "$dest:/dst" alpine:3.20 \
        sh -c "tar -czf '/dst/$v.tgz' -C /src . && tar -tzf '/dst/$v.tgz' >/dev/null && chown $(id -u):$(id -g) '/dst/$v.tgz'" \
        || { echo "backup or integrity check of $v failed; aborting before pruning" >&2; exit 1; }
    printf '%-32s %8s  [verified]\n' "$v" "$(du -h "$dest/$v.tgz" | cut -f1)"
done

# Restart the stack right after volume archiving completes (before optional offsite upload).
cleanup

echo "Backup in $dest"

# Optional encrypted off-site mirror to ${CLOUD_REMOTE}:_backups/<stamp>/ (never includes rclone.conf or secrets.env).
if [ "$offsite" = 1 ]; then
    rclone_conf="$mh_home/rclone.conf"
    if [ "$cloud" != "rclone" ] || [ ! -s "$rclone_conf" ]; then
        msg="offsite backup requires MEDIAHUB_CLOUD=rclone and a valid $rclone_conf"
        if [ "$offsite_explicit" = 1 ]; then
            echo "FAIL: $msg" >&2
            exit 1
        fi
        echo "WARNING: $msg (skipping offsite mirror)" >&2
    else
        echo "Mirroring verified backup to ${cloud_remote}:_backups/${stamp}/..."
        MSYS_NO_PATHCONV=1 docker run --rm \
            -v "${rclone_conf}:/config/rclone-src/rclone.conf:ro" \
            -v "${dest}:/src:ro" \
            -e "CLOUD_REMOTE=${cloud_remote}" \
            -e "STAMP=${stamp}" \
            -e "KEEP=${keep}" \
            --entrypoint bash mediahub-cloud:local -c '
                set -euo pipefail
                cp /config/rclone-src/rclone.conf /tmp/rclone.conf
                chmod 600 /tmp/rclone.conf
                rclone --config /tmp/rclone.conf copy /src "${CLOUD_REMOTE}:_backups/${STAMP}"
                old_dirs="$(rclone --config /tmp/rclone.conf lsf --dirs-only "${CLOUD_REMOTE}:_backups" 2>/dev/null | sed "s#/$##" | grep -E "^[0-9]{8}-[0-9]{6}$" | sort -r | tail -n +"$((KEEP + 1))" || true)"
                for d in $old_dirs; do
                    rclone --config /tmp/rclone.conf purge "${CLOUD_REMOTE}:_backups/${d}"
                    echo "pruned remote _backups/$d"
                done
            ' || { echo "FAIL: offsite backup mirror failed; aborting before local prune" >&2; exit 1; }
        echo "Offsite mirror complete: ${cloud_remote}:_backups/${stamp}/"
    fi
fi

# Prune older local backups only after every archive verified (and optional offsite mirror succeeded).
for old in $(ls -1 "$root" | grep -E '^[0-9]{8}-[0-9]{6}$' | sort -r | tail -n +"$((keep + 1))"); do
    rm -rf "${root:?}/$old"; echo "pruned $old"
done
