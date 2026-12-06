#!/usr/bin/env bash
# Offline passphrase-encrypted Emergency Recovery Kit for MediaHub.
# Bundles <MEDIAHUB_HOME>/{stack.env,secrets.env,rclone.conf,vpn.env} using PBKDF2-600k + AES-256-GCM.
# Prompts interactively for a passphrase (or reads from RECOVERY_PASSPHRASE_FILE); never echoes secrets.
#
#   ./compose/mh.sh recovery-kit create [--out <path>]
#   ./compose/mh.sh recovery-kit verify <archive.tar.gz.enc>
#   ./compose/mh.sh recovery-kit restore [--force] <archive.tar.gz.enc>
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
mh_home="${MEDIAHUB_HOME:-$HOME/.mediahub}"

if [ $# -lt 1 ] || [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then
    echo "usage:"
    echo "  recovery-kit.sh create [--out <path>]"
    echo "  recovery-kit.sh verify <archive.tar.gz.enc>"
    echo "  recovery-kit.sh restore [--force] <archive.tar.gz.enc>"
    exit 0
fi

# Prefer local Python if cryptography is installed (fast, zero Docker overhead for dev/tests);
# otherwise run offline inside mediahub-dashboard:local (zero host dependencies beyond Docker).
find_local_python() {
    local cand
    for cand in "$repo/.venv/Scripts/python.exe" "$repo/.venv/bin/python" python3 python; do
        if command -v "$cand" >/dev/null 2>&1 || [ -x "$cand" ]; then
            if "$cand" -c "import cryptography" >/dev/null 2>&1; then
                printf '%s' "$cand"
                return 0
            fi
        fi
    done
    return 1
}

if [ "${MEDIAHUB_RECOVERY_USE_DOCKER:-0}" != "1" ] && py="$(find_local_python)"; then
    if command -v cygpath >/dev/null 2>&1 && [[ "$py" == *.exe ]]; then
        py_repo="$(cygpath -w "$repo")"
        py_home="$(cygpath -w "$mh_home")"
        if [ -n "${RECOVERY_PASSPHRASE_FILE:-}" ]; then
            export RECOVERY_PASSPHRASE_FILE="$(cygpath -w "$RECOVERY_PASSPHRASE_FILE")"
        fi
        PYTHONPATH="$py_repo" MEDIAHUB_HOME="$py_home" exec "$py" -m app.recovery_kit "$@"
    fi
    PYTHONPATH="$repo${PYTHONPATH:+:$PYTHONPATH}" MEDIAHUB_HOME="$mh_home" exec "$py" -m app.recovery_kit "$@"
fi

# Docker fallback (zero host dependencies beyond Docker).
if ! docker image inspect mediahub-dashboard:local >/dev/null 2>&1; then
    echo "Building mediahub-dashboard:local..." >&2
    docker build -t mediahub-dashboard:local -f "$repo/compose/dashboard/Dockerfile" "$repo" >&2
fi

cmd="$1"; shift
out_path=""
archive_path=""
force_flag=()
while [ $# -gt 0 ]; do
    case "$1" in
        --out) out_path="${2:?--out needs a file path}"; shift ;;
        --force) force_flag=(--force) ;;
        -*) echo "unknown option: $1" >&2; exit 2 ;;
        *) archive_path="$1" ;;
    esac
    shift
done

mkdir -p "$mh_home"
docker_args=(run --rm)
if [ -z "${RECOVERY_PASSPHRASE_FILE:-}" ] && [ -t 0 ]; then
    docker_args+=(-it)
fi
if [ -n "${RECOVERY_PASSPHRASE_FILE:-}" ]; then
    pass_abs="$(cd "$(dirname "$RECOVERY_PASSPHRASE_FILE")" && pwd)/$(basename "$RECOVERY_PASSPHRASE_FILE")"
    docker_args+=(-v "${pass_abs}:/tmp/mh-passphrase:ro" -e "RECOVERY_PASSPHRASE_FILE=/tmp/mh-passphrase")
fi
docker_args+=(-v "${mh_home}:/mh-home")

case "$cmd" in
    create)
        if [ -n "$out_path" ]; then
            out_dir="$(cd "$(dirname "$out_path")" 2>/dev/null && pwd || { mkdir -p "$(dirname "$out_path")" && cd "$(dirname "$out_path")" && pwd; })"
            out_base="$(basename "$out_path")"
            docker_args+=(-v "${out_dir}:/work")
            MSYS_NO_PATHCONV=1 exec docker "${docker_args[@]}" --entrypoint python mediahub-dashboard:local \
                -m app.recovery_kit create --home /mh-home --out "/work/$out_base"
        else
            MSYS_NO_PATHCONV=1 exec docker "${docker_args[@]}" --entrypoint python mediahub-dashboard:local \
                -m app.recovery_kit create --home /mh-home
        fi
        ;;
    verify)
        [ -n "$archive_path" ] || { echo "FAIL: verify requires <archive.tar.gz.enc>" >&2; exit 2; }
        arch_dir="$(cd "$(dirname "$archive_path")" && pwd)"
        arch_base="$(basename "$archive_path")"
        docker_args+=(-v "${arch_dir}:/work:ro")
        MSYS_NO_PATHCONV=1 exec docker "${docker_args[@]}" --entrypoint python mediahub-dashboard:local \
            -m app.recovery_kit verify "/work/$arch_base"
        ;;
    restore)
        [ -n "$archive_path" ] || { echo "FAIL: restore requires <archive.tar.gz.enc>" >&2; exit 2; }
        arch_dir="$(cd "$(dirname "$archive_path")" && pwd)"
        arch_base="$(basename "$archive_path")"
        docker_args+=(-v "${arch_dir}:/work:ro")
        MSYS_NO_PATHCONV=1 exec docker "${docker_args[@]}" --entrypoint python mediahub-dashboard:local \
            -m app.recovery_kit restore --home /mh-home "${force_flag[@]}" "/work/$arch_base"
        ;;
    *)
        echo "unknown command: $cmd (use create, verify, restore)" >&2
        exit 2
        ;;
esac
