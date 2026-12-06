#!/usr/bin/env bash
# Read-only self-diagnostics for MediaHub. Changes nothing.
# Combines health-host.sh, GET /api/checks, and optional `mh run --rm --no-deps -T setup check`,
# then prints a concise summary with 1-line actionable fix hints for every failing check.
#
#   ./compose/mh.sh doctor
#   ./compose/scripts/doctor.sh [--skip-setup] [--json]
set -uo pipefail

skip_setup=0
as_json=0
while [ $# -gt 0 ]; do
    case "$1" in
        --skip-setup) skip_setup=1 ;;
        --json) as_json=1 ;;
        -h|--help)
            echo "usage: doctor.sh [--skip-setup] [--json]"
            exit 0
            ;;
        *)
            echo "unknown option: $1 (use --skip-setup, --json)" >&2
            exit 2
            ;;
    esac
    shift
done

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
mh="${MEDIAHUB_MH:-$here/../mh.sh}"
health_host="${MEDIAHUB_HEALTH_HOST:-$here/health-host.sh}"
mh_home="${MEDIAHUB_HOME:-$HOME/.mediahub}"
stack_env="$mh_home/stack.env"

setting() {
    if [ -n "${!1:-}" ]; then printf '%s' "${!1}"; return; fi
    local v=""
    [ -f "$stack_env" ] && v="$(sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$stack_env" | tail -n1 | tr -d '\r"'"'"' ')"
    printf '%s' "${v:-$2}"
}

prefix="$(setting MEDIAHUB_PREFIX '')"
stack_mode="$(setting MEDIAHUB_STACK full)"
base="$(setting MEDIAHUB_URL '')"
if [ -z "$base" ]; then
    bind="$(setting MEDIAHUB_PORT_BIND '127.0.0.1:8000')"
    case "$bind" in *:*) bhost="${bind%:*}"; bport="${bind##*:}" ;; *) bhost=127.0.0.1; bport="$bind" ;; esac
    case "$bhost" in ''|0.0.0.0|'[::]'|::) bhost=127.0.0.1 ;; esac
    base="http://$bhost:$bport"
fi
base="${base%/}"

# 1. Host health checks (read-only)
host_json="$("$health_host" 2>/dev/null || true)"

# 2. App deep checks (GET /api/checks)
app_json="$(curl -sf -m 60 "$base/api/checks" 2>/dev/null || true)"

# 3. Optional setup drift check (read-only)
setup_out=""
setup_rc=0
if [ "$skip_setup" = 0 ] && [ "$stack_mode" = "full" ]; then
    setup_out="$("$mh" run --rm --no-deps -T setup check 2>&1)" || setup_rc=$?
fi

# Pick a Python interpreter (host python3/python, else mediahub container).
PY_CMD=()
if command -v python3 >/dev/null 2>&1 && python3 -c "import json" >/dev/null 2>&1; then
    PY_CMD=(python3)
elif command -v python >/dev/null 2>&1 && python -c "import json" >/dev/null 2>&1; then
    PY_CMD=(python)
elif command -v docker >/dev/null 2>&1 && docker exec "${prefix}mediahub" python -c "import json" >/dev/null 2>&1; then
    PY_CMD=(docker exec -i "${prefix}mediahub" python)
else
    echo "FAIL doctor: no python interpreter found on host or in ${prefix}mediahub" >&2
    exit 1
fi

DOCTOR_HOST_JSON="$host_json" \
DOCTOR_APP_JSON="$app_json" \
DOCTOR_SETUP_OUT="$setup_out" \
DOCTOR_SETUP_RC="$setup_rc" \
DOCTOR_SKIP_SETUP="$skip_setup" \
DOCTOR_STACK="$stack_mode" \
DOCTOR_BASE="$base" \
DOCTOR_AS_JSON="$as_json" \
"${PY_CMD[@]}" - <<'PY'
import json, os, sys

def fix_hint(check: str) -> str | None:
    c = check.lower().strip()
    if c == "cloud mount" or c.endswith("mediahub-cloud"):
        return "Check logs (mh logs --tail 40 mediahub-cloud). If OAuth expired, run setup-cloud --reconnect, then cycle stack: mh down && mh up -d"
    if c in ("qbit disk i/o", "qbit speed caps", "qbit content layout", "qbit save path", "qbit seeding limits") or c.startswith("setup drift"):
        return "Run: mh run --rm setup wire"
    if c in ("prowlarr indexers", "sonarr indexers", "radarr indexers"):
        return "Open http://localhost:9696 and add your indexers (Prowlarr syncs them automatically)"
    if c == "plex claimed" or c == "plex":
        return "Set PLEX_CLAIM in stack.env (from https://plex.tv/claim) and run mh up -d"
    if c in ("backup", "backup task", "backup schedule"):
        return "Run compose/scripts/backup.sh and schedule it weekly (see INSTALL.md)"
    if c == "media disk free":
        return "Free space on MEDIA_ROOT above DISK_GUARD_GB (or ask your agent for cleanup_candidates)"
    if c == "secret file permissions":
        return "Run: chmod 600 ~/.mediahub/secrets.env ~/.mediahub/rclone.conf ~/.mediahub/vpn.env"
    if c == "mediahub reachable":
        return "Start the stack with: mh up -d (and check mh logs --tail 40 mediahub)"
    if c == "flaresolverr reachable":
        return "Check logs (mh logs --tail 40 flaresolverr) and restart with: mh up -d flaresolverr"
    if c.startswith("container "):
        svc = check.split(" ", 1)[1]
        return f"Check logs (mh logs --tail 40 {svc}) and restart with: mh up -d"
    if c.startswith("setup "):
        return "Run: mh run --rm setup wire (or inspect mh logs for the failing service)"
    return None

rows = []

def add_row(source: str, ok: bool, severity: str, check: str, detail: str):
    hint = None if ok else fix_hint(check)
    rows.append({
        "source": source,
        "ok": bool(ok),
        "severity": severity,
        "check": check,
        "detail": detail or "",
        "fix": hint,
    })

# 1. Host checks
host_raw = os.environ.get("DOCTOR_HOST_JSON", "").strip()
if host_raw:
    try:
        data = json.loads(host_raw)
        for r in data.get("checks", []):
            add_row("host", r.get("ok", False), r.get("severity", "error"), r.get("check", "host check"), r.get("detail", ""))
    except Exception as exc:
        add_row("host", False, "error", "health-host output", f"invalid JSON: {exc}")
else:
    add_row("host", False, "error", "health-host output", "health-host.sh produced no output")

# 2. App deep checks
app_raw = os.environ.get("DOCTOR_APP_JSON", "").strip()
base = os.environ.get("DOCTOR_BASE", "http://127.0.0.1:8000")
if app_raw:
    try:
        data = json.loads(app_raw)
        for r in data.get("checks", []):
            add_row("app", r.get("ok", False), r.get("severity", "error"), r.get("check", "app check"), r.get("detail", ""))
    except Exception as exc:
        add_row("app", False, "error", "mediahub reachable", f"{base}/api/checks returned invalid JSON: {exc}")
else:
    add_row("app", False, "error", "mediahub reachable", f"could not reach {base}/api/checks")

# 3. Setup check
if os.environ.get("DOCTOR_SKIP_SETUP") != "1" and os.environ.get("DOCTOR_STACK") == "full":
    setup_out = os.environ.get("DOCTOR_SETUP_OUT", "")
    setup_rc = int(os.environ.get("DOCTOR_SETUP_RC") or "0")
    drift_lines, fail_lines, ok_count = [], [], 0
    for line in setup_out.splitlines():
        s = line.strip()
        if s.startswith("DRIFT "):
            drift_lines.append(s[6:].strip())
        elif s.startswith("FAIL "):
            fail_lines.append(s[5:].strip())
        elif s.startswith("OK "):
            ok_count += 1
    for d in drift_lines:
        add_row("setup", False, "warning", "setup drift", d)
    for f in fail_lines:
        add_row("setup", False, "error", "setup check", f)
    if not drift_lines and not fail_lines:
        if setup_rc == 0:
            add_row("setup", True, "error", "setup check", f"{ok_count} wiring checks ok")
        else:
            last = next((l.strip() for l in reversed(setup_out.splitlines()) if l.strip()), "non-zero exit")
            add_row("setup", False, "warning", "setup check", f"could not run setup check ({last[:160]})")

failed = sum(1 for r in rows if not r["ok"] and r["severity"] == "error")
warnings = sum(1 for r in rows if not r["ok"] and r["severity"] != "error")
passed = sum(1 for r in rows if r["ok"])

if os.environ.get("DOCTOR_AS_JSON") == "1":
    print(json.dumps({"ok": failed == 0, "failed": failed, "warnings": warnings, "checks": rows}, indent=2))
else:
    for r in rows:
        tag = "[OK]  " if r["ok"] else ("[WARN]" if r["severity"] != "error" else "[FAIL]")
        detail = f" - {r['detail']}" if r["detail"] else ""
        print(f"{tag} {r['check']}{detail}")
        if not r["ok"] and r["fix"]:
            print(f"       Fix: {r['fix']}")
    print(f"Summary: {passed} passed, {warnings} warnings, {failed} failed")

sys.exit(1 if failed > 0 else 0)
PY
