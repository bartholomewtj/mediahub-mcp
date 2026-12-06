#!/usr/bin/env bash
# Host-side health checks that cannot run inside the mediahub container. Read only: it starts,
# stops and changes nothing. Prints one JSON object in the same shape as the health() MCP tool:
#   {"ok", "failed", "warnings", "checks": [{"ok", "severity", "check", "detail"}]}
# Exit 1 when an error-severity check fails.
#
#   - each container of the stack: running, health status (if it has one), restart count, uptime
#   - FlareSolverr answers on 127.0.0.1:8191 (MEDIAHUB_STACK=full)
#   - backups: the newest backup's time, from the names of the stamped folders backup.sh makes in
#     <MEDIAHUB_HOME>/backups (YYYYMMDD-HHMMSS; no file is opened), fails when it is older than
#     HEALTH_BACKUP_MAX_DAYS (default 8); a warning when no crontab line runs backup.sh
#
# Settings: the environment first, then <MEDIAHUB_HOME>/stack.env (last KEY=value wins, like mh.sh).
# MEDIAHUB_STACK, MEDIAHUB_VPN and MEDIAHUB_PREFIX pick the containers.
#
#   ./health-host.sh
set -uo pipefail
mh_home="${MEDIAHUB_HOME:-$HOME/.mediahub}"
stack_env="$mh_home/stack.env"
setting() {   # name default
    if [ -n "${!1:-}" ]; then printf '%s' "${!1}"; return; fi
    local v=""
    [ -f "$stack_env" ] && v="$(sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$stack_env" | tail -n1 | tr -d '\r"'"'"' ')"
    printf '%s' "${v:-$2}"
}
prefix="$(setting MEDIAHUB_PREFIX '')"
stack="$(setting MEDIAHUB_STACK full)"
vpn="$(setting MEDIAHUB_VPN none)"
cloud="$(setting MEDIAHUB_CLOUD none)"
max_days="$(setting HEALTH_BACKUP_MAX_DAYS 8)"

rows=""; failed=0; warnings=0
esc() { local s="${1//\\/\\\\}"; s="${s//\"/\\\"}"; printf '%s' "$s" | tr -d '\000-\037'; }
row() {   # ok(true|false) check detail [severity]
    local sev="${4:-error}"
    [ -n "$rows" ] && rows="$rows,"
    rows="$rows{\"ok\": $1, \"severity\": \"$sev\", \"check\": \"$(esc "$2")\", \"detail\": \"$(esc "$3")\"}"
    if [ "$1" = false ]; then
        if [ "$sev" = error ]; then failed=$((failed + 1)); else warnings=$((warnings + 1)); fi
    fi
}

# --- containers -------------------------------------------------------------
names="mediahub-net mediahub"
[ "$stack" = full ] && names="$names plex sonarr radarr prowlarr qbittorrent bazarr flaresolverr"
[ "$vpn" = gluetun ] && names="$names gluetun"
[ "$cloud" = rclone ] && names="$names mediahub-cloud"
fmt='{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.RestartCount}}|{{.State.StartedAt}}'
now_s="$(date +%s)"
for n in $names; do
    c="$prefix$n"
    if ! out="$(docker inspect --format "$fmt" "$c" 2>/dev/null)" || [ -z "$out" ]; then
        row false "container $c" "not found"; continue
    fi
    IFS='|' read -r status health restarts started <<<"$out"
    detail="$status"
    [ -n "$health" ] && detail="$detail, $health"
    detail="$detail, restarts $restarts"
    if [ "$status" = running ] && since="$(date -d "$started" +%s 2>/dev/null)"; then
        up=$((now_s - since))
        detail="$detail, up $((up / 86400))d $((up % 86400 / 3600))h $((up % 3600 / 60))m"
    fi
    if [ "$status" = running ] && { [ -z "$health" ] || [ "$health" = healthy ]; }; then
        row true "container $c" "$detail"
    else
        row false "container $c" "$detail"
    fi
done

# --- FlareSolverr -----------------------------------------------------------
if [ "$stack" = full ]; then
    code="$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1:8191/health || true)"
    if [ "$code" -ge 200 ] 2>/dev/null && [ "$code" -lt 400 ]; then
        row true "flaresolverr reachable" "127.0.0.1:8191 HTTP $code"
    else
        row false "flaresolverr reachable" "127.0.0.1:8191 did not answer"
    fi
else
    row true "flaresolverr reachable" "skipped: MEDIAHUB_STACK=core has no bundled FlareSolverr"
fi

# --- backups ----------------------------------------------------------------
newest=""
if [ -d "$mh_home/backups" ]; then
    newest="$(ls -1 "$mh_home/backups" 2>/dev/null | grep -E '^[0-9]{8}-[0-9]{6}$' | sort | tail -n1)"
fi
if [ -z "$newest" ]; then
    row false "backup" "no backup found (backup.sh writes stamped folders in MEDIAHUB_HOME/backups)"
else
    when="${newest:0:4}-${newest:4:2}-${newest:6:2} ${newest:9:2}:${newest:11:2}:${newest:13:2}"
    if b_s="$(date -d "$when" +%s 2>/dev/null)"; then
        age=$(((now_s - b_s) / 3600))
        if [ "$age" -le $((${max_days%.*} * 24)) ]; then
            row true "backup" "newest $when ($((age / 24)) days ago, limit $max_days)"
        else
            row false "backup" "newest $when ($((age / 24)) days ago, limit $max_days)"
        fi
    else
        row false "backup" "could not read the time of the newest backup"
    fi
fi
if crontab -l 2>/dev/null | grep -v '^[[:space:]]*#' | grep -q 'backup\.sh'; then
    row true "backup schedule" "a crontab line runs backup.sh" warning
else
    row false "backup schedule" "no crontab line runs backup.sh (see INSTALL.md)" warning
fi

# --- secret file permissions ------------------------------------------------
checked_sec=""; loose_sec=""
for sf in secrets.env vpn.env rclone.conf; do
    sp="$mh_home/$sf"
    [ -f "$sp" ] || continue
    mode="$(stat -c '%a' "$sp" 2>/dev/null || stat -f '%Lp' "$sp" 2>/dev/null || true)"
    case "$mode" in
        ''|*[!0-7]*) continue ;;
    esac
    [ -n "$checked_sec" ] && checked_sec="$checked_sec, "
    checked_sec="$checked_sec$sf ($mode)"
    if (( (8#$mode & 077) != 0 )); then
        [ -n "$loose_sec" ] && loose_sec="$loose_sec, "
        loose_sec="$loose_sec$sf ($mode)"
    fi
done
if [ -n "$loose_sec" ]; then
    row false "secret file permissions" "too open: $loose_sec (run: chmod 600 ~/.mediahub/secrets.env ~/.mediahub/rclone.conf ~/.mediahub/vpn.env)" warning
elif [ -n "$checked_sec" ]; then
    row true "secret file permissions" "ok: $checked_sec" warning
else
    row true "secret file permissions" "no secret files present" warning
fi

ok=true; [ "$failed" -gt 0 ] && ok=false
printf '{"ok": %s, "failed": %d, "warnings": %d, "checks": [%s]}\n' "$ok" "$failed" "$warnings" "$rows"
[ "$failed" -gt 0 ] && exit 1
exit 0
