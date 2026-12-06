#!/usr/bin/env bash
# One-command idempotent bootstrap for MediaHub.
# Safe to re-run at any time; never prints secret values.
#
#   ./compose/mh.sh init
#   ./compose/scripts/init.sh [--fresh] [--allow-low-disk]
set -euo pipefail

fresh=0
allow_low_disk=0
while [ $# -gt 0 ]; do
    case "$1" in
        --fresh) fresh=1 ;;
        --allow-low-disk) allow_low_disk=1 ;;
        -h|--help)
            echo "usage: init.sh [--fresh] [--allow-low-disk]"
            exit 0
            ;;
        *)
            echo "unknown option: $1 (use --fresh, --allow-low-disk)" >&2
            exit 2
            ;;
    esac
    shift
done

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
compose_dir="$(cd "$here/.." && pwd)"
mh="${MEDIAHUB_MH:-$compose_dir/mh.sh}"
verify_script="${MEDIAHUB_VERIFY:-$here/verify-stack.sh}"
mh_home="${MEDIAHUB_HOME:-$HOME/.mediahub}"
stack_env="$mh_home/stack.env"
secrets_env="$mh_home/secrets.env"

mkdir -p "$mh_home"
chmod 700 "$mh_home" 2>/dev/null || true

# 1. Ensure stack.env exists.
if [ ! -f "$stack_env" ]; then
    cp "$compose_dir/stack.env.example" "$stack_env"
    cat <<EOF
Created $stack_env from compose/stack.env.example.

Edit these settings in $stack_env before starting the stack:
  1. MEDIA_ROOT=/path/to/your/media   (folder holding Movies, TV, Downloads)
  2. TZ=Your/Timezone                 (IANA name, e.g. America/New_York, Europe/London)
  3. PLEX_CLAIM=claim-...             (optional, from https://plex.tv/claim, valid 4 min)

Then re-run:
  compose/mh.sh init
EOF
    exit 2
fi

# 2. Ensure secrets.env exists (0600 on POSIX).
if [ ! -f "$secrets_env" ]; then
    : > "$secrets_env"
    chmod 600 "$secrets_env" 2>/dev/null || true
    echo "Created empty $secrets_env (mode 600)."
fi

# Read non-secret setting from stack.env (last KEY=value wins).
setting() {
    local v=""
    v="$(sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$stack_env" | tail -n1 | tr -d '\r"'"'"' ')"
    printf '%s' "${v:-$2}"
}

# Presence/length check only — never stores or prints the value.
secret_is_set() {
    local key="$1"
    [ -f "$secrets_env" ] || return 1
    awk -v k="$key" '
        /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
        {
            line = $0
            sub(/^[[:space:]]*(export[[:space:]]+)?/, "", line)
            if (index(line, k "=") == 1) {
                val = substr(line, length(k) + 2)
                gsub(/["'"'"'[:space:]\r]/, "", val)
                found = (length(val) > 0) ? 1 : 0
            }
        }
        END { exit(found ? 0 : 1) }
    ' "$secrets_env"
}

stack_mode="$(setting MEDIAHUB_STACK full)"
first_run=0
if ! secret_is_set MCP_TOKEN; then
    first_run=1
fi

echo "== Starting stack ($stack_mode mode)"
"$mh" up -d

stopped_qbit=0
restart_qbit() {
    if [ "$stopped_qbit" = 1 ]; then
        echo "== Starting qbittorrent"
        "$mh" start qbittorrent >/dev/null || true
        stopped_qbit=0
    fi
}
trap restart_qbit EXIT

if [ "$stack_mode" = "full" ] && ! secret_is_set QBIT_PASS; then
    echo "== Stopping qbittorrent so setup can set its initial WebUI login"
    "$mh" stop qbittorrent >/dev/null
    stopped_qbit=1
fi

echo "== Syncing secrets (key names only)"
"$mh" run --rm setup secrets

restart_qbit

echo "== Recreating mediahub with current secrets"
"$mh" up -d --force-recreate mediahub

if [ "$stack_mode" = "full" ]; then
    echo "== Wiring bundled apps"
    "$mh" run --rm setup wire
    echo "== Checking wiring"
    "$mh" run --rm setup check
fi

verify_args=()
if [ "$fresh" = 1 ] || [ "$first_run" = 1 ]; then
    verify_args+=(--fresh)
fi
if [ "$allow_low_disk" = 1 ]; then
    verify_args+=(--allow-low-disk)
fi

echo "== Verifying stack"
verify_rc=0
verify_out="$("$verify_script" "${verify_args[@]}" 2>&1)" || verify_rc=$?
printf '%s\n' "$verify_out"

echo ""
echo "== Next steps"
if printf '%s\n' "$verify_out" | grep -Eq '(PENDING|FAIL) (plex claimed|plex -)'; then
    echo "  - Claim Plex: set PLEX_CLAIM in $stack_env (from https://plex.tv/claim) and run: compose/mh.sh up -d && compose/mh.sh init"
fi
if printf '%s\n' "$verify_out" | grep -Eq '(PENDING|FAIL) prowlarr indexers'; then
    echo "  - Add indexers: open http://127.0.0.1:9696 and add your indexers (Prowlarr syncs them to Sonarr & Radarr)"
fi
echo "  - Status page:   http://127.0.0.1:8000 (read-only)"
echo "  - Connect agent: compose/scripts/register-mcp.sh claude|codex|json"
echo "  - Diagnostics:   compose/mh.sh doctor"

exit "$verify_rc"
