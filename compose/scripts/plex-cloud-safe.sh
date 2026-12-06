#!/usr/bin/env bash
# Apply plex-cloud-safe.py to the plex volume: stop Plex, edit Preferences.xml, start Plex.
#
#   ./compose/scripts/plex-cloud-safe.sh
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
compose_dir="$(cd "$here/.." && pwd)"
mh="$compose_dir/mh.sh"
script="$here/plex-cloud-safe.py"
prefs="/config/Library/Application Support/Plex Media Server/Preferences.xml"
vol="${COMPOSE_PROJECT_NAME:-mediahub}_plex-config"

"$mh" stop plex >/dev/null
trap '"$mh" start plex >/dev/null' EXIT

MSYS_NO_PATHCONV=1 docker run --rm \
    -v "${vol}:/config" \
    -v "${script}:/plex-cloud-safe.py:ro" \
    python:3.12-slim \
    python /plex-cloud-safe.py --prefs "$prefs"
