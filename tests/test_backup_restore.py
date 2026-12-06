"""Tests for Workstreams B & C: recovery-kit (PBKDF2-600k + AES-256-GCM), backup integrity &
degraded-cloud guard & offsite mirror, one-command restore, init bootstrap, doctor diagnostics,
and mh convenience subcommands. All Docker/network calls are stubbed; never touches live stack."""

from __future__ import annotations

import http.server
import io
import json
import os
import shutil
import subprocess
import tarfile
import threading
from pathlib import Path

import pytest

from app import recovery_kit

ROOT = Path(__file__).parent.parent
SCRIPTS = ROOT / "compose" / "scripts"
MH_SH = ROOT / "compose" / "mh.sh"
MH_PS1 = ROOT / "compose" / "mh.ps1"


def _find_bash() -> str | None:
    for cand in (r"C:\Program Files\Git\usr\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe"):
        if Path(cand).exists():
            return cand
    found = shutil.which("bash")
    return found if found and "system32" not in found.lower() and "windowsapps" not in found.lower() else None


BASH = _find_bash()
PWSH = shutil.which("pwsh") or shutil.which("powershell")
needs_bash = pytest.mark.skipif(not BASH, reason="POSIX bash not installed")
needs_pwsh = pytest.mark.skipif(not PWSH, reason="PowerShell not installed")


def _write_exec(path: Path, body: str) -> Path:
    path.write_bytes(body.encode("utf-8"))
    path.chmod(0o755)
    return path


# ------------------------------------------------------------------ recovery_kit (Python API)

def test_recovery_kit_create_verify_restore_roundtrip(tmp_path):
    src = tmp_path / "src_home"
    src.mkdir()
    (src / "stack.env").write_text("MEDIA_ROOT=/srv/media\nTZ=Etc/UTC\n", encoding="utf-8")
    (src / "secrets.env").write_text("MCP_TOKEN=top-secret-token-value\n", encoding="utf-8")
    (src / "rclone.conf").write_text("[gdrive_crypt]\npassword = super-crypt-key\n", encoding="utf-8")
    (src / "vpn.env").write_text("WIREGUARD_PRIVATE_KEY=wg-secret\n", encoding="utf-8")
    (src / "unrelated.txt").write_text("should not be bundled\n", encoding="utf-8")

    out = tmp_path / "kit.tar.gz.enc"
    passphrase = "correct-horse-battery-staple"
    entries = recovery_kit.create_kit(src, out, passphrase, iterations=100_000)
    assert [n for n, _ in entries] == ["stack.env", "secrets.env", "rclone.conf", "vpn.env"]
    raw_enc = out.read_bytes()
    assert b"top-secret-token-value" not in raw_enc
    assert b"super-crypt-key" not in raw_enc

    verified = recovery_kit.verify_kit(out, passphrase)
    assert verified == entries

    # Wrong passphrase fails GCM authentication.
    with pytest.raises(recovery_kit.RecoveryKitError, match="Wrong passphrase"):
        recovery_kit.verify_kit(out, "wrong-passphrase")

    # Tampered byte fails GCM authentication.
    tampered = tmp_path / "tampered.enc"
    buf = bytearray(raw_enc)
    buf[-1] ^= 0xFF
    tampered.write_bytes(bytes(buf))
    with pytest.raises(recovery_kit.RecoveryKitError, match="Wrong passphrase or corrupted"):
        recovery_kit.verify_kit(tampered, passphrase)

    # Restore into empty destination succeeds.
    dst = tmp_path / "dst_home"
    restored = recovery_kit.restore_kit(out, dst, passphrase)
    assert restored == ["stack.env", "secrets.env", "rclone.conf", "vpn.env"]
    assert (dst / "secrets.env").read_text(encoding="utf-8") == "MCP_TOKEN=top-secret-token-value\n"
    assert (dst / "rclone.conf").read_text(encoding="utf-8") == "[gdrive_crypt]\npassword = super-crypt-key\n"
    assert not (dst / "unrelated.txt").exists()
    if os.name == "posix":
        assert (dst / "secrets.env").stat().st_mode & 0o777 == 0o600
        assert (dst / "rclone.conf").stat().st_mode & 0o777 == 0o600

    # Refuses to overwrite existing files without force=True.
    (dst / "secrets.env").write_text("MCP_TOKEN=modified\n", encoding="utf-8")
    with pytest.raises(recovery_kit.RecoveryKitError, match="would be overwritten"):
        recovery_kit.restore_kit(out, dst, passphrase, force=False)
    assert (dst / "secrets.env").read_text(encoding="utf-8") == "MCP_TOKEN=modified\n"

    # Overwrites when force=True.
    recovery_kit.restore_kit(out, dst, passphrase, force=True)
    assert (dst / "secrets.env").read_text(encoding="utf-8") == "MCP_TOKEN=top-secret-token-value\n"


def test_recovery_kit_rejects_path_traversal_and_unexpected_members(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        info = tarfile.TarInfo(name="../evil.env")
        data = b"pwned=1\n"
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    evil = tmp_path / "evil.enc"
    evil.write_bytes(recovery_kit.encrypt_bytes(buf.getvalue(), "passphrase123", iterations=100_000))
    with pytest.raises(recovery_kit.RecoveryKitError, match="unexpected archive entry"):
        recovery_kit.verify_kit(evil, "passphrase123")


@needs_bash
def test_recovery_kit_sh_cli_never_echoes_secrets_or_passphrase(tmp_path):
    home = tmp_path / "mh"
    home.mkdir()
    (home / "stack.env").write_text("MEDIA_ROOT=/srv/media\n", encoding="utf-8")
    (home / "secrets.env").write_text("MCP_TOKEN=SECRET_TOKEN_XYZ\n", encoding="utf-8")
    pw_file = tmp_path / "pass.txt"
    pw_file.write_text("MY_PASS_PHRASE_99\n", encoding="utf-8")
    kit = tmp_path / "out.tar.gz.enc"

    env = {**os.environ, "MEDIAHUB_HOME": home.as_posix(), "RECOVERY_PASSPHRASE_FILE": pw_file.as_posix()}
    r_create = subprocess.run([BASH, (SCRIPTS / "recovery-kit.sh").as_posix(), "create", "--out", kit.as_posix()],
                              capture_output=True, text=True, env=env, cwd=ROOT)
    assert r_create.returncode == 0, r_create.stdout + r_create.stderr
    assert "password manager or offline USB drive" in r_create.stdout
    assert "SECRET_TOKEN_XYZ" not in r_create.stdout + r_create.stderr
    assert "MY_PASS_PHRASE_99" not in r_create.stdout + r_create.stderr

    r_verify = subprocess.run([BASH, (SCRIPTS / "recovery-kit.sh").as_posix(), "verify", kit.as_posix()],
                              capture_output=True, text=True, env=env, cwd=ROOT)
    assert r_verify.returncode == 0, r_verify.stdout + r_verify.stderr
    assert "OK recovery kit verified" in r_verify.stdout and "secrets.env" in r_verify.stdout
    assert "SECRET_TOKEN_XYZ" not in r_verify.stdout + r_verify.stderr

    dst = tmp_path / "restored"
    env_dst = {**env, "MEDIAHUB_HOME": dst.as_posix()}
    r_res = subprocess.run([BASH, (SCRIPTS / "recovery-kit.sh").as_posix(), "restore", kit.as_posix()],
                           capture_output=True, text=True, env=env_dst, cwd=ROOT)
    assert r_res.returncode == 0, r_res.stdout + r_res.stderr
    assert (dst / "secrets.env").read_text(encoding="utf-8") == "MCP_TOKEN=SECRET_TOKEN_XYZ\n"

    # Re-running restore without --force refuses to overwrite.
    r_dup = subprocess.run([BASH, (SCRIPTS / "recovery-kit.sh").as_posix(), "restore", kit.as_posix()],
                           capture_output=True, text=True, env=env_dst, cwd=ROOT)
    assert r_dup.returncode == 1 and "would be overwritten" in r_dup.stderr


@needs_pwsh
def test_recovery_kit_ps1_cli_roundtrip(tmp_path):
    home = tmp_path / "mh"
    home.mkdir()
    (home / "stack.env").write_text("MEDIA_ROOT=D:/Media\n", encoding="utf-8")
    (home / "secrets.env").write_text("MCP_TOKEN=PS_SECRET_VALUE\n", encoding="utf-8")
    pw_file = tmp_path / "pass.txt"
    pw_file.write_text("PS_PASS_PHRASE_42\n", encoding="utf-8")
    kit = tmp_path / "ps-kit.tar.gz.enc"

    env = {**os.environ, "MEDIAHUB_HOME": str(home), "RECOVERY_PASSPHRASE_FILE": str(pw_file)}
    r1 = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(SCRIPTS / "recovery-kit.ps1"),
                         "create", "-Out", str(kit)], capture_output=True, text=True, env=env, cwd=ROOT)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "PS_SECRET_VALUE" not in r1.stdout + r1.stderr
    assert "PS_PASS_PHRASE_42" not in r1.stdout + r1.stderr

    r2 = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(SCRIPTS / "recovery-kit.ps1"),
                         "verify", str(kit)], capture_output=True, text=True, env=env, cwd=ROOT)
    assert r2.returncode == 0 and "OK recovery kit verified" in r2.stdout

    dst = tmp_path / "ps_restored"
    r3 = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(SCRIPTS / "recovery-kit.ps1"),
                         "restore", str(kit)], capture_output=True, text=True,
                        env={**env, "MEDIAHUB_HOME": str(dst)}, cwd=ROOT)
    assert r3.returncode == 0, r3.stdout + r3.stderr
    assert (dst / "secrets.env").read_text(encoding="utf-8") == "MCP_TOKEN=PS_SECRET_VALUE\n"


# ------------------------------------------------------------------ backup.sh (integrity, cloud guard, offsite)

BACKUP_DOCKER_STUB = """#!/bin/sh
echo "docker $*" >> "$STUB_LOG"
case "$1" in
  inspect)
    echo "${STUB_CLOUD_STATE:-running|healthy}"
    exit 0
    ;;
  volume)
    if [ "$2" = "ls" ]; then
      printf 'mediahub_sonarr-config\\nmediahub_cloud-cache\\n'
      exit 0
    fi
    exit 0
    ;;
  run)
    dst=""
    for a in "$@"; do
      case "$a" in
        *:/dst) dst="${a%:/dst}" ;;
      esac
    done
    case "$*" in
      *"tar -czf"*)
        if [ "${STUB_TAR_FAIL:-0}" = "1" ]; then
          echo "gzip: invalid compressed data" >&2
          exit 1
        fi
        # Create dummy .tgz file so du -h works
        touch "$dst/mediahub_sonarr-config.tgz"
        exit 0
        ;;
      *"rclone"*"copy"*)
        echo "offsite_copied" >> "$STUB_LOG"
        exit 0
        ;;
    esac
    exit 0
    ;;
esac
exit 0
"""


@needs_bash
def test_backup_sh_integrity_failure_aborts_before_pruning_and_restarts_stack(tmp_path):
    stub = tmp_path / "stub"
    stub.mkdir()
    _write_exec(stub / "docker", BACKUP_DOCKER_STUB)
    mh_stub = _write_exec(stub / "mh.sh", '#!/bin/sh\necho "mh $*" >> "$STUB_LOG"\nexit 0\n')
    log = tmp_path / "calls.log"
    home = tmp_path / "mh"
    (home / "backups").mkdir(parents=True)
    (home / "stack.env").write_text("MEDIAHUB_CLOUD=none\n", encoding="utf-8")
    old_stamps = ["20260101-010000", "20260102-010000", "20260103-010000", "20260104-010000", "20260105-010000"]
    for s in old_stamps:
        (home / "backups" / s).mkdir()

    env = {
        **os.environ,
        "MEDIAHUB_HOME": home.as_posix(),
        "MEDIAHUB_MH": mh_stub.as_posix(),
        "STUB_LOG": log.as_posix(),
        "STUB_TAR_FAIL": "1",
        "PATH": os.pathsep.join([str(stub), str(Path(BASH).parent), os.environ.get("PATH", "")]),
    }
    r = subprocess.run([BASH, (SCRIPTS / "backup.sh").as_posix(), "--keep", "2"], capture_output=True, text=True, env=env)
    assert r.returncode == 1
    assert "aborting before pruning" in r.stderr
    # Stack stopped AND restarted via trap; old backups NOT pruned!
    calls = log.read_text(encoding="utf-8")
    assert "mh stop" in calls and "mh start" in calls
    for s in old_stamps:
        assert (home / "backups" / s).is_dir(), f"{s} should NOT have been pruned on failed backup"


@needs_bash
def test_backup_sh_degraded_cloud_guard_and_offsite_mirror(tmp_path):
    stub = tmp_path / "stub"
    stub.mkdir()
    _write_exec(stub / "docker", BACKUP_DOCKER_STUB)
    mh_stub = _write_exec(stub / "mh.sh", '#!/bin/sh\necho "mh $*" >> "$STUB_LOG"\nexit 0\n')

    # 1. Unhealthy mediahub-cloud auto-switches to hot backup (never calls mh stop).
    home1 = tmp_path / "mh1"
    home1.mkdir()
    (home1 / "stack.env").write_text("MEDIAHUB_CLOUD=rclone\nCLOUD_REMOTE=gdrive_crypt\n", encoding="utf-8")
    (home1 / "rclone.conf").write_text("[gdrive_crypt]\n", encoding="utf-8")
    log1 = tmp_path / "log1.txt"
    env1 = {
        **os.environ,
        "MEDIAHUB_HOME": home1.as_posix(),
        "MEDIAHUB_MH": mh_stub.as_posix(),
        "STUB_LOG": log1.as_posix(),
        "STUB_CLOUD_STATE": "running|unhealthy",
        "PATH": os.pathsep.join([str(stub), str(Path(BASH).parent), os.environ.get("PATH", "")]),
    }
    r1 = subprocess.run([BASH, (SCRIPTS / "backup.sh").as_posix(), "--offsite"], capture_output=True, text=True, env=env1)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert "Switching to --no-stop hot backup" in r1.stderr
    calls1 = log1.read_text(encoding="utf-8")
    assert "mh stop" not in calls1
    assert "offsite_copied" in calls1
    assert "_cloud-cache" not in calls1

    # 2. --force overrides degraded-cloud guard and stops/restarts stack.
    log2 = tmp_path / "log2.txt"
    env2 = {**env1, "STUB_LOG": log2.as_posix()}
    r2 = subprocess.run([BASH, (SCRIPTS / "backup.sh").as_posix(), "--force"], capture_output=True, text=True, env=env2)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    calls2 = log2.read_text(encoding="utf-8")
    assert "mh stop" in calls2 and "mh start" in calls2


# ------------------------------------------------------------------ restore.sh

RESTORE_DOCKER_STUB = """#!/bin/sh
echo "docker $*" >> "$STUB_LOG"
case "$*" in
  *"tar -tzf"*)
    [ "${STUB_CORRUPT:-0}" = "1" ] && exit 1
    exit 0
    ;;
esac
exit 0
"""


@needs_bash
def test_restore_sh_list_dry_run_corrupt_guard_and_single_volume(tmp_path):
    stub = tmp_path / "stub"
    stub.mkdir()
    _write_exec(stub / "docker", RESTORE_DOCKER_STUB)
    mh_stub = _write_exec(stub / "mh.sh", '#!/bin/sh\necho "mh $*" >> "$STUB_LOG"\nexit 0\n')

    home = tmp_path / "mh"
    bk = home / "backups" / "20261206-040000"
    bk.mkdir(parents=True)
    (home / "stack.env").write_text("MEDIAHUB_CLOUD=none\n", encoding="utf-8")
    (bk / "mediahub_sonarr-config.tgz").write_bytes(b"fake-tgz")
    (bk / "mediahub_radarr-config.tgz").write_bytes(b"fake-tgz")

    log = tmp_path / "restore.log"
    base_env = {
        **os.environ,
        "MEDIAHUB_HOME": home.as_posix(),
        "MEDIAHUB_MH": mh_stub.as_posix(),
        "STUB_LOG": log.as_posix(),
        "PATH": os.pathsep.join([str(stub), str(Path(BASH).parent), os.environ.get("PATH", "")]),
    }

    # --list
    r_list = subprocess.run([BASH, (SCRIPTS / "restore.sh").as_posix(), "--list"], capture_output=True, text=True, env=base_env)
    assert r_list.returncode == 0 and "20261206-040000" in r_list.stdout

    # Corrupt archive fails BEFORE calling mh stop
    r_bad = subprocess.run([BASH, (SCRIPTS / "restore.sh").as_posix(), "latest"], capture_output=True, text=True,
                           env={**base_env, "STUB_CORRUPT": "1"})
    assert r_bad.returncode == 1 and "nothing was stopped or modified" in r_bad.stderr
    assert "mh stop" not in (log.read_text(encoding="utf-8") if log.exists() else "")

    # --dry-run prints plan and stops nothing
    log.unlink(missing_ok=True)
    r_dry = subprocess.run([BASH, (SCRIPTS / "restore.sh").as_posix(), "--dry-run", "--volume", "sonarr", "latest"],
                           capture_output=True, text=True, env=base_env)
    assert r_dry.returncode == 0 and "Dry run" in r_dry.stdout and "mediahub_sonarr-config" in r_dry.stdout
    assert "mh stop" not in (log.read_text(encoding="utf-8") if log.exists() else "")

    # Single volume restore stops ONLY sonarr, restores volume, restarts sonarr
    log.unlink(missing_ok=True)
    r_one = subprocess.run([BASH, (SCRIPTS / "restore.sh").as_posix(), "--volume", "sonarr", "latest"],
                           capture_output=True, text=True, env=base_env)
    assert r_one.returncode == 0, r_one.stdout + r_one.stderr
    calls = log.read_text(encoding="utf-8")
    assert "mh stop sonarr" in calls and "mh start sonarr" in calls
    assert "tar -xzf" in calls

    # Full restore with MEDIAHUB_CLOUD=rclone cycles whole stack (mh down -> mh up -d)
    (home / "stack.env").write_text("MEDIAHUB_CLOUD=rclone\n", encoding="utf-8")
    log.unlink(missing_ok=True)
    r_all = subprocess.run([BASH, (SCRIPTS / "restore.sh").as_posix(), "latest"],
                           capture_output=True, text=True, env=base_env)
    assert r_all.returncode == 0, r_all.stdout + r_all.stderr
    calls_all = log.read_text(encoding="utf-8")
    assert "mh down" in calls_all and "mh up -d" in calls_all


# ------------------------------------------------------------------ init.sh / mh dispatch / doctor.sh

@needs_bash
def test_init_sh_creates_stack_env_and_exits_2_when_missing(tmp_path):
    home = tmp_path / "fresh_home"
    env = {
        **os.environ,
        "MEDIAHUB_HOME": home.as_posix(),
        "PATH": os.pathsep.join([str(Path(BASH).parent), os.environ.get("PATH", "")]),
    }
    # Call via mh.sh convenience subcommand!
    r = subprocess.run([BASH, MH_SH.as_posix(), "init"], capture_output=True, text=True, env=env, cwd=ROOT)
    assert r.returncode == 2
    assert (home / "stack.env").is_file()
    assert "MEDIA_ROOT" in r.stdout and "TZ" in r.stdout and "PLEX_CLAIM" in r.stdout


@needs_bash
def test_init_sh_idempotent_stops_qbit_only_when_pass_empty_and_never_prints_secrets(tmp_path):
    stub = tmp_path / "stub"
    stub.mkdir()
    mh_stub = _write_exec(stub / "mh.sh", '#!/bin/sh\necho "mh $*" >> "$STUB_LOG"\nexit 0\n')
    verify_stub = _write_exec(
        stub / "verify.sh",
        '#!/bin/sh\necho "verify $*" >> "$STUB_LOG"\necho "PENDING plex claimed"\necho "PENDING prowlarr indexers"\nexit 0\n',
    )

    # 1. First run: empty secrets.env -> creates secrets.env, stops & restarts qbittorrent, passes --fresh to verify-stack.
    home1 = tmp_path / "h1"
    home1.mkdir()
    (home1 / "stack.env").write_text("MEDIAHUB_STACK=full\nMEDIA_ROOT=/tmp/m\n", encoding="utf-8")
    log1 = tmp_path / "log1.txt"
    env1 = {
        **os.environ,
        "MEDIAHUB_HOME": home1.as_posix(),
        "MEDIAHUB_MH": mh_stub.as_posix(),
        "MEDIAHUB_VERIFY": verify_stub.as_posix(),
        "STUB_LOG": log1.as_posix(),
        "PATH": os.pathsep.join([str(Path(BASH).parent), os.environ.get("PATH", "")]),
    }
    r1 = subprocess.run([BASH, (SCRIPTS / "init.sh").as_posix()], capture_output=True, text=True, env=env1, cwd=ROOT)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    assert (home1 / "secrets.env").is_file()
    calls1 = log1.read_text(encoding="utf-8")
    assert "mh up -d" in calls1
    assert "mh stop qbittorrent" in calls1 and "mh start qbittorrent" in calls1
    assert "mh run --rm setup secrets" in calls1
    assert "mh up -d --force-recreate mediahub" in calls1
    assert "mh run --rm setup wire" in calls1 and "mh run --rm setup check" in calls1
    assert "verify --fresh" in calls1
    assert "Claim Plex" in r1.stdout and "Add indexers" in r1.stdout

    # 2. Repeat run with QBIT_PASS and MCP_TOKEN already set -> does NOT stop qbittorrent, never prints secrets!
    home2 = tmp_path / "h2"
    home2.mkdir()
    (home2 / "stack.env").write_text("MEDIAHUB_STACK=full\nMEDIA_ROOT=/tmp/m\n", encoding="utf-8")
    (home2 / "secrets.env").write_text("MCP_TOKEN=TOP_SECRET_MCP\nQBIT_PASS=TOP_SECRET_QBIT\n", encoding="utf-8")
    log2 = tmp_path / "log2.txt"
    env2 = {**env1, "MEDIAHUB_HOME": home2.as_posix(), "STUB_LOG": log2.as_posix()}
    r2 = subprocess.run([BASH, (SCRIPTS / "init.sh").as_posix()], capture_output=True, text=True, env=env2, cwd=ROOT)
    assert r2.returncode == 0, r2.stdout + r2.stderr
    calls2 = log2.read_text(encoding="utf-8")
    assert "mh stop qbittorrent" not in calls2
    assert "verify --fresh" not in calls2
    assert "TOP_SECRET_MCP" not in r2.stdout + r2.stderr
    assert "TOP_SECRET_QBIT" not in r2.stdout + r2.stderr


@needs_bash
def test_doctor_sh_maps_failures_to_actionable_fix_hints_and_supports_json(tmp_path):
    # Spin up tiny read-only localhost HTTP server for /api/checks
    app_checks = {
        "ok": False,
        "failed": 4,
        "checks": [
            {"ok": True, "check": "sonarr up", "detail": "v4.0.19"},
            {"ok": False, "check": "cloud mount", "detail": "sentinel missing (/media/.cloud-mounted)"},
            {"ok": False, "check": "qbit disk I/O", "detail": "disk_io_type=0"},
            {"ok": False, "check": "prowlarr indexers", "detail": "0 indexers"},
            {"ok": False, "check": "plex claimed", "detail": "not claimed"},
            {"ok": False, "check": "media disk free", "detail": "12 GB (guard 50 GB)"},
        ],
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(app_checks).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        stub = tmp_path / "stub"
        stub.mkdir()
        host_json = json.dumps({
            "ok": False,
            "failed": 1,
            "warnings": 1,
            "checks": [
                {"ok": False, "severity": "error", "check": "container mediahub-cloud", "detail": "running, unhealthy"},
                {"ok": False, "severity": "warning", "check": "secret file permissions", "detail": "too open: secrets.env (644)"},
                {"ok": True, "severity": "error", "check": "backup", "detail": "newest today"},
            ],
        })
        hh = _write_exec(stub / "health-host.sh", f"#!/bin/sh\nprintf '%s\\n' '{host_json}'\nexit 1\n")
        mh_log = tmp_path / "mh.log"
        mh = _write_exec(stub / "mh.sh", f"#!/bin/sh\necho \"$*\" >> '{mh_log.as_posix()}'\necho 'OK   sonarr recycle'\nexit 0\n")
        home = tmp_path / "mh"
        home.mkdir()
        (home / "stack.env").write_text("MEDIAHUB_STACK=full\n", encoding="utf-8")

        env = {
            **os.environ,
            "MEDIAHUB_HOME": home.as_posix(),
            "MEDIAHUB_HEALTH_HOST": hh.as_posix(),
            "MEDIAHUB_MH": mh.as_posix(),
            "MEDIAHUB_URL": f"http://127.0.0.1:{port}",
            "PATH": os.pathsep.join([str(Path(BASH).parent), os.environ.get("PATH", "")]),
        }

        # Human output via mh.sh doctor
        r = subprocess.run([BASH, MH_SH.as_posix(), "doctor"], capture_output=True, text=True, env=env, cwd=ROOT)
        assert r.returncode == 1
        assert "[FAIL] cloud mount" in r.stdout
        assert "setup-cloud --reconnect" in r.stdout
        assert "mh run --rm setup wire" in r.stdout
        assert "http://localhost:9696" in r.stdout
        assert "PLEX_CLAIM" in r.stdout
        assert "cleanup_candidates" in r.stdout
        assert "chmod 600" in r.stdout
        assert "--no-deps" in mh_log.read_text(encoding="utf-8")

        # --json output
        rj = subprocess.run([BASH, (SCRIPTS / "doctor.sh").as_posix(), "--json", "--skip-setup"],
                            capture_output=True, text=True, env=env, cwd=ROOT)
        assert rj.returncode == 1
        payload = json.loads(rj.stdout)
        assert payload["ok"] is False and payload["failed"] == 6 and payload["warnings"] == 1
        by_name = {c["check"]: c for c in payload["checks"]}
        assert "setup-cloud --reconnect" in by_name["cloud mount"]["fix"]
        assert "chmod 600" in by_name["secret file permissions"]["fix"]
    finally:
        srv.shutdown()


@needs_pwsh
def test_mh_ps1_init_creates_stack_env_and_exits_2_when_missing(tmp_path):
    home = tmp_path / "fresh_ps_home"
    env = {**os.environ, "MEDIAHUB_HOME": str(home)}
    r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(MH_PS1), "init"],
                       capture_output=True, text=True, env=env, cwd=ROOT)
    assert r.returncode == 2
    assert (home / "stack.env").is_file()
    assert "MEDIA_ROOT" in r.stdout and "TZ" in r.stdout and "PLEX_CLAIM" in r.stdout


@needs_pwsh
def test_doctor_ps1_maps_failures_and_supports_json(tmp_path):
    app_checks = {
        "ok": False,
        "failed": 2,
        "checks": [
            {"ok": False, "check": "cloud mount", "detail": "sentinel missing (/media/.cloud-mounted)"},
            {"ok": False, "check": "prowlarr indexers", "detail": "0 indexers"},
        ],
    }

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(app_checks).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        stub = tmp_path / "stub"
        stub.mkdir()
        hh = stub / "health-host.ps1"
        hh.write_text(
            'Write-Output \'{"ok": true, "failed": 0, "warnings": 0, "checks": [{"ok": true, "severity": "error", "check": "backup task", "detail": "ok"}]}\'\nexit 0\n',
            encoding="utf-8",
        )
        mh_log = tmp_path / "mh-ps.log"
        mh_stub = stub / "mh.ps1"
        mh_stub.write_text(
            f'Set-Content -Path "{mh_log}" -Value ($args -join " ")\nWrite-Output "OK   sonarr recycle"\nexit 0\n',
            encoding="utf-8",
        )
        home = tmp_path / "mh"
        home.mkdir()
        (home / "stack.env").write_text("MEDIAHUB_STACK=full\n", encoding="utf-8")
        env = {
            **os.environ,
            "MEDIAHUB_HOME": str(home),
            "MEDIAHUB_HEALTH_HOST": str(hh),
            "MEDIAHUB_MH": str(mh_stub),
            "MEDIAHUB_URL": f"http://127.0.0.1:{port}",
        }
        r = subprocess.run([PWSH, "-NoProfile", "-NonInteractive", "-File", str(MH_PS1), "doctor", "-Json"],
                           capture_output=True, text=True, env=env, cwd=ROOT)
        assert r.returncode == 1
        data = json.loads(r.stdout)
        assert data["ok"] is False and data["failed"] == 2
        by_name = {c["check"]: c for c in data["checks"]}
        assert "-Reconnect" in by_name["cloud mount"]["fix"]
        assert "http://localhost:9696" in by_name["prowlarr indexers"]["fix"]
        assert "--no-deps" in mh_log.read_text(encoding="utf-8")
    finally:
        srv.shutdown()
