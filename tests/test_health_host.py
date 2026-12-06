"""compose/scripts/health-host.sh and health-host.ps1: the read-only host checks, run for real against stubbed
docker, curl, crontab (bash) and stubbed docker, Invoke-WebRequest, Get-ScheduledTaskInfo (PowerShell).
A pass and a fail for each check: containers, FlareSolverr, backups. Never the real docker."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
SH = ROOT / "compose" / "scripts" / "health-host.sh"
PS1 = ROOT / "compose" / "scripts" / "health-host.ps1"


def _find_bash() -> str | None:
    """Prefer Git for Windows' real usr/bin/bash.exe (does not prepend /usr/bin ahead of PATH stubs)."""
    for cand in (r"C:\Program Files\Git\usr\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe"):
        if Path(cand).exists():
            return cand
    found = shutil.which("bash")
    return found if found and "system32" not in found.lower() and "windowsapps" not in found.lower() else None


BASH = _find_bash()
PWSH = shutil.which("pwsh") or shutil.which("powershell")

STUB_DOCKER = """#!/bin/sh
# docker inspect --format FMT NAME: the containers named in STUB_RUNNING run; STUB_UNHEALTHY ones are unhealthy.
name="$4"
for c in $STUB_UNHEALTHY; do [ "$c" = "$name" ] && { echo "running|unhealthy|3|2026-11-20T00:00:00Z"; exit 0; }; done
for c in $STUB_RUNNING; do [ "$c" = "$name" ] && { echo "running||0|2026-11-20T00:00:00Z"; exit 0; }; done
echo "Error: No such object: $name" >&2
exit 1
"""
STUB_CURL = '#!/bin/sh\nprintf "%s" "${STUB_CURL:-000}"\n'
STUB_CRONTAB = '#!/bin/sh\n[ -n "$STUB_CRON" ] && printf "%s\\n" "$STUB_CRON"\nexit 0\n'
CORE = "mediahub-net mediahub"
FULL = CORE + " plex sonarr radarr prowlarr qbittorrent bazarr flaresolverr"


def rows(out: dict) -> dict[str, dict]:
    return {r["check"]: r for r in out["checks"]}


# ------------------------------------------------------------------ bash

def run_sh(tmp: Path, *, stack: str = "full", running: str = FULL, unhealthy: str = "", curl: str = "200",
           cron: str = "0 4 * * 0 /srv/mediahub/compose/scripts/backup.sh", backups: list[str] = (),
           secret_files: dict[str, str] | None = None, stat_stub: str | None = None) -> tuple[int, dict]:
    stub = tmp / "stub"
    stub.mkdir()
    stubs = {"docker": STUB_DOCKER, "curl": STUB_CURL, "crontab": STUB_CRONTAB}
    if stat_stub is not None:
        stubs["stat"] = stat_stub
    for name, body in stubs.items():
        (stub / name).write_bytes(body.encode())
        (stub / name).chmod(0o755)
    home = tmp / "mh"
    (home / "backups").mkdir(parents=True)
    (home / "stack.env").write_text(f"MEDIAHUB_STACK={stack}\n")
    for b in backups:
        (home / "backups" / b).mkdir()
    for fname, content in (secret_files or {}).items():
        p = home / fname
        p.write_text(content, encoding="utf-8")
    env = {**os.environ, "MEDIAHUB_HOME": str(home), "STUB_RUNNING": running, "STUB_UNHEALTHY": unhealthy,
           "STUB_CURL": curl, "STUB_CRON": cron,
           "PATH": os.pathsep.join([str(stub), str(Path(BASH).parent), os.environ.get("PATH", "")])}
    for k in ("MEDIAHUB_STACK", "MEDIAHUB_VPN", "MEDIAHUB_CLOUD", "MEDIAHUB_PREFIX", "HEALTH_BACKUP_MAX_DAYS"):
        env.pop(k, None)
    p = subprocess.run([BASH, SH.as_posix()], capture_output=True, text=True, env=env, cwd=tmp, timeout=120)
    return p.returncode, json.loads(p.stdout)


def stamp(days_ago: float) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y%m%d-%H%M%S")


needs_bash = pytest.mark.skipif(not BASH, reason="bash not installed")


@needs_bash
def test_sh_all_pass(tmp_path):
    code, out = run_sh(tmp_path, backups=[stamp(20), stamp(2)])
    assert code == 0 and out["ok"] and out["failed"] == 0, out
    r = rows(out)
    assert set(out) == {"ok", "failed", "warnings", "checks"}
    assert r["container sonarr"]["ok"] and "restarts 0" in r["container sonarr"]["detail"]
    assert "up " in r["container sonarr"]["detail"]
    assert r["flaresolverr reachable"]["ok"] and r["backup"]["ok"] and r["backup schedule"]["ok"]


@needs_bash
def test_sh_fails_on_a_stopped_or_unhealthy_container(tmp_path):
    code, out = run_sh(tmp_path, running=FULL.replace(" radarr", ""), unhealthy="sonarr", backups=[stamp(1)])
    r = rows(out)
    assert code == 1 and not out["ok"]
    assert r["container radarr"]["detail"] == "not found" and not r["container radarr"]["ok"]
    assert not r["container sonarr"]["ok"] and "unhealthy" in r["container sonarr"]["detail"]


@needs_bash
def test_sh_fails_when_flaresolverr_does_not_answer(tmp_path):
    code, out = run_sh(tmp_path, curl="000", backups=[stamp(1)])
    assert code == 1 and not rows(out)["flaresolverr reachable"]["ok"]


@needs_bash
def test_sh_core_checks_only_its_containers(tmp_path):
    code, out = run_sh(tmp_path, stack="core", running=CORE, curl="000", backups=[stamp(1)])
    r = rows(out)
    assert code == 0 and "container sonarr" not in r and r["flaresolverr reachable"]["ok"]


@needs_bash
def test_sh_fails_on_an_old_or_missing_backup_and_warns_without_cron(tmp_path):
    code, out = run_sh(tmp_path, backups=[stamp(9), "not-a-stamp"], cron="")
    r = rows(out)
    assert code == 1 and not r["backup"]["ok"] and "limit 8" in r["backup"]["detail"]
    assert not r["backup schedule"]["ok"] and r["backup schedule"]["severity"] == "warning"
    (tmp_path / "again").mkdir()
    code, out = run_sh(tmp_path / "again", backups=[])
    assert code == 1 and not rows(out)["backup"]["ok"]


@needs_bash
def test_sh_secret_file_permissions_check_passes_and_warns(tmp_path):
    # Tight 600 passes as warning-severity check with 0 warnings.
    d_ok = tmp_path / "ok"
    d_ok.mkdir()
    stat_600 = "#!/bin/sh\necho 600\n"
    code, out = run_sh(
        d_ok,
        backups=[stamp(1)],
        secret_files={"secrets.env": "MCP_TOKEN=x\n", "rclone.conf": "[gdrive]\n"},
        stat_stub=stat_600,
    )
    r = rows(out)
    assert code == 0 and out["ok"] and out["warnings"] == 0, out
    assert r["secret file permissions"]["ok"] and r["secret file permissions"]["severity"] == "warning"
    assert "secrets.env (600)" in r["secret file permissions"]["detail"]

    # Loose 644 warns with chmod 600 hint, while exit code stays 0 (warning severity).
    d_bad = tmp_path / "bad"
    d_bad.mkdir()
    stat_644 = "#!/bin/sh\necho 644\n"
    code, out = run_sh(
        d_bad,
        backups=[stamp(1)],
        secret_files={"secrets.env": "MCP_TOKEN=x\n"},
        stat_stub=stat_644,
    )
    r = rows(out)
    assert code == 0 and out["ok"] and out["warnings"] == 1, out
    assert not r["secret file permissions"]["ok"]
    assert r["secret file permissions"]["severity"] == "warning"
    assert "chmod 600" in r["secret file permissions"]["detail"]


# ------------------------------------------------------------------ PowerShell

STUBS_PS = r"""
function docker {
    $name = $args[-1]
    if ($env:STUB_UNHEALTHY -split ' ' -contains $name) { $global:LASTEXITCODE = 0; return 'running|unhealthy|3|2026-11-20T00:00:00Z' }
    if ($env:STUB_RUNNING -split ' ' -contains $name) { $global:LASTEXITCODE = 0; return 'running||0|2026-11-20T00:00:00Z' }
    $global:LASTEXITCODE = 1
}
function Invoke-WebRequest {
    if ($env:STUB_CURL -eq '200') { return [pscustomobject]@{ StatusCode = 200 } }
    throw 'no answer'
}
function Get-ScheduledTaskInfo {
    param([string]$TaskName, $ErrorAction)
    if (-not $env:STUB_TASK_DAYS) { throw 'no such task' }
    [pscustomobject]@{ LastRunTime = (Get-Date).AddDays(-[double]$env:STUB_TASK_DAYS); LastTaskResult = [int]$env:STUB_TASK_RESULT }
}
"""


def run_ps(tmp: Path, *, stack: str = "full", running: str = FULL, unhealthy: str = "", curl: str = "200",
           task_days: str = "2", task_result: str = "0") -> tuple[int, dict]:
    home = tmp / "mh"
    home.mkdir(parents=True)
    (home / "stack.env").write_text(f"MEDIAHUB_STACK={stack}\n")
    script = tmp / "run.ps1"
    script.write_text(STUBS_PS + f"\n& '{PS1}'\nexit $LASTEXITCODE\n", encoding="utf-8")
    env = {**os.environ, "MEDIAHUB_HOME": str(home), "STUB_RUNNING": running, "STUB_UNHEALTHY": unhealthy,
           "STUB_CURL": curl, "STUB_TASK_DAYS": task_days, "STUB_TASK_RESULT": task_result}
    for k in ("MEDIAHUB_STACK", "MEDIAHUB_VPN", "MEDIAHUB_CLOUD", "MEDIAHUB_PREFIX", "HEALTH_BACKUP_MAX_DAYS", "HEALTH_BACKUP_TASK"):
        env.pop(k, None)
    p = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(script)],
                       capture_output=True, text=True, env=env, cwd=tmp, timeout=120)
    return p.returncode, json.loads(p.stdout)


needs_pwsh = pytest.mark.skipif(not PWSH, reason="PowerShell not installed")


@needs_pwsh
def test_ps1_all_pass(tmp_path):
    code, out = run_ps(tmp_path)
    assert code == 0 and out["ok"] and out["failed"] == 0, out
    r = rows(out)
    assert r["container plex"]["ok"] and "up " in r["container plex"]["detail"]
    assert r["flaresolverr reachable"]["ok"] and r["backup task"]["ok"]


@needs_pwsh
def test_ps1_fails_on_containers_and_flaresolverr(tmp_path):
    code, out = run_ps(tmp_path, running=FULL.replace(" bazarr", ""), unhealthy="plex", curl="000")
    r = rows(out)
    assert code == 1 and not out["ok"]
    assert not r["container bazarr"]["ok"] and not r["container plex"]["ok"]
    assert not r["flaresolverr reachable"]["ok"]


@needs_pwsh
def test_ps1_fails_on_an_old_failed_or_missing_backup_task(tmp_path):
    for i, (days, result) in enumerate((("9", "0"), ("1", "1"), ("", "0"))):
        code, out = run_ps(tmp_path / str(i), task_days=days, task_result=result)
        assert code == 1 and not rows(out)["backup task"]["ok"], (days, result, out)
