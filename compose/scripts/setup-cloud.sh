#!/usr/bin/env bash
# Interactive setup and safe OAuth reconnect for <MEDIAHUB_HOME>/rclone.conf (Google Drive + rclone crypt).
# Runs inside mediahub-cloud:local so rclone does not need to be installed on the host.
# Secrets stay strictly in <MEDIAHUB_HOME>/rclone.conf (never written to the repo, never printed).
#
#   ./compose/scripts/setup-cloud.sh
#   ./compose/scripts/setup-cloud.sh --scope drive.file --remote-folder mediahub-vault
#   ./compose/scripts/setup-cloud.sh --reconnect
set -euo pipefail

RECONNECT=0
SCOPE="drive.file"
REMOTE_FOLDER="mediahub-vault"
RAW_NAME="gdrive"
CRYPT_NAME="gdrive_crypt"

while [ $# -gt 0 ]; do
    case "$1" in
        --reconnect) RECONNECT=1 ;;
        --scope) SCOPE="${2:?--scope needs a value}"; shift ;;
        --remote-folder) REMOTE_FOLDER="${2:?--remote-folder needs a value}"; shift ;;
        --raw-name) RAW_NAME="${2:?--raw-name needs a value}"; shift ;;
        --crypt-name) CRYPT_NAME="${2:?--crypt-name needs a value}"; shift ;;
        -h|--help)
            echo "usage: setup-cloud.sh [--reconnect] [--scope drive.file] [--remote-folder mediahub-vault] [--raw-name gdrive] [--crypt-name gdrive_crypt]"
            exit 0
            ;;
        *)
            echo "unknown option: $1" >&2
            exit 2
            ;;
    esac
    shift
done

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
mh_home="${MEDIAHUB_HOME:-$HOME/.mediahub}"
conf_path="$mh_home/rclone.conf"
mkdir -p "$mh_home"
chmod 700 "$mh_home" 2>/dev/null || true

print_oauth_note() {
    cat <<'EOF'

NOTE (Google OAuth — prevent 7-day token expiry):
  In Google Cloud Console -> Google Auth Platform -> Audience (OAuth consent screen),
  switch Publishing status from "Testing" to "In production".
  - Leaving an app in "Testing" causes Google to revoke OAuth tokens every 7 days.
  - Switching to "In production" (with scope drive.file) makes tokens long-lived and
    does NOT require Google app verification for personal use (click "Advanced ->
    Go to <app> (unsafe)" once during browser sign-in).

EOF
}

ensure_cloud_image() {
    if ! docker image inspect mediahub-cloud:local >/dev/null 2>&1; then
        echo "Building mediahub-cloud:local..."
        docker build -t mediahub-cloud:local "$repo/compose/cloud"
    fi
}

# Extract a named INI section (normalized, without printing it) for crypt-key invariance checks.
crypt_section_hash() {
    local file="$1" section="$2"
    awk -v sec="[$section]" '
        { sub(/\r$/, "") }
        /^\[.*\]$/ { in_sec = ($0 == sec); next }
        in_sec && NF > 0 { print }
    ' "$file" | cksum
}

crypt_section_has_password() {
    local file="$1" section="$2"
    awk -v sec="[$section]" '
        { sub(/\r$/, "") }
        /^\[.*\]$/ { in_sec = ($0 == sec); next }
        in_sec && /^[[:space:]]*password[[:space:]]*=/ { found = 1 }
        END { exit(found ? 0 : 1) }
    ' "$file"
}

if [ "$RECONNECT" = 1 ]; then
    echo "=== MediaHub Cloud OAuth Reconnect ($RAW_NAME -> $CRYPT_NAME) ==="
    if [ ! -s "$conf_path" ]; then
        echo "FAIL: $conf_path does not exist or is empty. Run setup-cloud.sh without --reconnect first." >&2
        exit 1
    fi
    if ! crypt_section_has_password "$conf_path" "$CRYPT_NAME"; then
        echo "FAIL: [$CRYPT_NAME] section with crypt password not found in $conf_path." >&2
        exit 1
    fi

    print_oauth_note
    ensure_cloud_image

    backup_path="${conf_path}.bak-$(date +%Y%m%d-%H%M%S)"
    cp "$conf_path" "$backup_path"
    chmod 600 "$backup_path" 2>/dev/null || true
    echo "Backed up existing config to: $backup_path"

    before_hash="$(crypt_section_hash "$conf_path" "$CRYPT_NAME")"
    tmp_dir="$(mktemp -d)"
    chmod 700 "$tmp_dir" 2>/dev/null || true
    trap 'rm -rf "$tmp_dir"' EXIT
    cp "$conf_path" "$tmp_dir/rclone.conf"
    chmod 600 "$tmp_dir/rclone.conf" 2>/dev/null || true

    echo ""
    echo "Step 1/2: Refreshing OAuth token for '${RAW_NAME}:' (crypt keys will NOT be touched)..."
    echo "If prompted to refresh the token and use a web browser, answer 'y', then open the http://127.0.0.1:53682/auth?... link."
    echo ""

    MSYS_NO_PATHCONV=1 docker run --rm -it -p 127.0.0.1:53682:53683 \
        -e "RAW_NAME=$RAW_NAME" \
        -v "${tmp_dir}:/out" \
        --entrypoint bash mediahub-cloud:local -c '
            set -euo pipefail
            socat TCP-LISTEN:53683,bind=0.0.0.0,reuseaddr,fork TCP:127.0.0.1:53682 &
            SOCAT_PID=$!
            trap "kill $SOCAT_PID 2>/dev/null || true" EXIT
            rclone --config /out/rclone.conf config reconnect "${RAW_NAME}:"
        '

    echo ""
    echo "Step 2/2: Verifying crypt keys are unchanged and remote decrypts cleanly..."
    after_hash="$(crypt_section_hash "$tmp_dir/rclone.conf" "$CRYPT_NAME")"
    if [ "$before_hash" != "$after_hash" ] || ! crypt_section_has_password "$tmp_dir/rclone.conf" "$CRYPT_NAME"; then
        echo "FAIL: [$CRYPT_NAME] section changed unexpectedly! Existing $conf_path was NOT overwritten (backup: $backup_path)." >&2
        exit 1
    fi

    if ! MSYS_NO_PATHCONV=1 docker run --rm -v "${tmp_dir}/rclone.conf:/rclone.conf:ro" \
        --entrypoint rclone mediahub-cloud:local --config /rclone.conf lsf "${CRYPT_NAME}:" >/dev/null; then
        echo "FAIL: could not list decrypted remote '${CRYPT_NAME}:'. Existing $conf_path was NOT overwritten (backup: $backup_path)." >&2
        exit 1
    fi

    cp "$tmp_dir/rclone.conf" "$conf_path"
    chmod 600 "$conf_path" 2>/dev/null || true

    echo ""
    echo "Done! Refreshed OAuth token in $conf_path (crypt keys verified unchanged)."
    echo "IMPORTANT: Cycle the full stack so all :rslave FUSE mounts rebind cleanly:"
    echo "  compose/mh.sh down && compose/mh.sh up -d"
    exit 0
fi

# Fresh setup
if [ -f "$conf_path" ]; then
    echo "$conf_path already exists."
    echo "Tip: if you only need to refresh an expired OAuth token without changing crypt keys, cancel and run:"
    echo "  compose/scripts/setup-cloud.sh --reconnect"
    printf 'Overwrite existing %s? (y/N): ' "$conf_path"
    read -r ans
    case "$ans" in
        y|Y|yes|YES) ;;
        *)
            echo "Aborted; existing rclone.conf left untouched."
            exit 0
            ;;
    esac
fi

echo ""
echo "=== MediaHub Cloud Setup (Google Drive + rclone crypt) ==="
echo "Scope:  $SCOPE (rclone can only see files created by this OAuth Client ID)"
echo "Target: $conf_path"
print_oauth_note

printf 'Google Cloud OAuth Client ID: '
read -r client_id
printf 'Google Cloud OAuth Client Secret (input hidden): '
read -rs client_secret
echo ""
if [ -z "$client_id" ] || [ -z "$client_secret" ]; then
    echo "FAIL: Both Client ID and Client Secret are required." >&2
    exit 1
fi

ensure_cloud_image

tmp_dir="$(mktemp -d)"
chmod 700 "$tmp_dir" 2>/dev/null || true
trap 'rm -rf "$tmp_dir"' EXIT

echo ""
echo "Step 1/3: Generating random rclone crypt keys..."
raw_pw1="$(head -c 32 /dev/urandom | base64 | tr -d '\r\n')"
raw_pw2="$(head -c 32 /dev/urandom | base64 | tr -d '\r\n')"
obs_pw1="$(docker run --rm --entrypoint rclone mediahub-cloud:local obscure "$raw_pw1" | tr -d '\r\n')"
obs_pw2="$(docker run --rm --entrypoint rclone mediahub-cloud:local obscure "$raw_pw2" | tr -d '\r\n')"
unset raw_pw1 raw_pw2
if [ -z "$obs_pw1" ] || [ -z "$obs_pw2" ]; then
    echo "FAIL: Failed to generate obscured crypt keys." >&2
    exit 1
fi

env_file="$tmp_dir/auth.env"
umask 077
cat > "$env_file" <<EOF
CLIENT_ID=$client_id
CLIENT_SECRET=$client_secret
SCOPE=$SCOPE
RAW_NAME=$RAW_NAME
CRYPT_NAME=$CRYPT_NAME
REMOTE_FOLDER=$REMOTE_FOLDER
OBS_PW1=$obs_pw1
OBS_PW2=$obs_pw2
EOF
unset client_id client_secret obs_pw1 obs_pw2

echo ""
echo "Step 2/3: Open the http://127.0.0.1:53682/auth?... link printed below in your browser and click Allow."
echo ""

MSYS_NO_PATHCONV=1 docker run --rm -it -p 127.0.0.1:53682:53683 \
    --env-file "$env_file" \
    -v "${tmp_dir}:/out" \
    --entrypoint bash mediahub-cloud:local -c '
        set -euo pipefail
        socat TCP-LISTEN:53683,bind=0.0.0.0,reuseaddr,fork TCP:127.0.0.1:53682 &
        SOCAT_PID=$!
        trap "kill $SOCAT_PID 2>/dev/null || true" EXIT
        printf "n\nn\nn\n" | rclone --config /out/rclone.conf config create "$RAW_NAME" drive \
            client_id "$CLIENT_ID" \
            client_secret "$CLIENT_SECRET" \
            scope "$SCOPE" \
            config_is_local true
        rclone --config /out/rclone.conf config create "$CRYPT_NAME" crypt \
            remote "${RAW_NAME}:${REMOTE_FOLDER}" \
            filename_encryption standard \
            directory_name_encryption true \
            password "$OBS_PW1" \
            password2 "$OBS_PW2" \
            --no-obscure
    '

cp "$tmp_dir/rclone.conf" "$conf_path"
chmod 600 "$conf_path" 2>/dev/null || true

echo ""
echo "Step 3/3: Verifying drive.file isolation and encrypted remote..."
existing="$(MSYS_NO_PATHCONV=1 docker run --rm -v "${conf_path}:/rclone.conf:ro" --entrypoint rclone mediahub-cloud:local \
    --config /rclone.conf lsf "${RAW_NAME}:")"
count="$(printf '%s\n' "$existing" | grep -c '[^[:space:]]' || true)"
echo "Visible items in Drive root via '$SCOPE': $count (0 confirms personal Drive files are invisible to rclone)"

MSYS_NO_PATHCONV=1 docker run --rm -v "${conf_path}:/rclone.conf:ro" --entrypoint rclone mediahub-cloud:local \
    --config /rclone.conf mkdir "${CRYPT_NAME}:Shows"

echo ""
echo "Done! Saved encrypted rclone config to: $conf_path (mode 600)"
echo "IMPORTANT: Back up your keys offline now with:"
echo "  compose/mh.sh recovery-kit create"
echo "Losing rclone.conf crypt keys or deleting the Google Cloud OAuth Client ID makes cloud files unreadable."
