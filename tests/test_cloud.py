"""Cloud overlay (compose/cloud.yml), local disk guard override, and cloud mount health check."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app import checks, config
from app.stack import HttpStack
from test_compose import COMPOSE, load


def test_cloud_overlay_structure_and_overrides():
    cloud = load("cloud.yml")
    svc = cloud["services"]
    c = svc["cloud"]
    assert c["container_name"] == "${MEDIAHUB_PREFIX:-}mediahub-cloud"
    assert "SYS_ADMIN" in c["cap_add"]
    assert "/dev/fuse:/dev/fuse" in c["devices"]
    assert any(":/mnt:rshared" in v for v in c["volumes"])
    assert "cloud-cache:/cache" in c["volumes"]
    assert "cloud-cache" in cloud["volumes"]

    for name in ("sonarr", "radarr", "qbittorrent", "plex", "bazarr", "mediahub", "setup"):
        assert svc[name]["depends_on"]["cloud"]["condition"] == "service_healthy", name
        assert any(":/media:rslave" in v for v in svc[name]["volumes"]), name

    assert svc["mediahub"]["environment"]["LOCAL_DISK_PATH"] == "/local-media"
    assert svc["mediahub"]["environment"]["CLOUD_SENTINEL"] == "/media/.cloud-mounted"
    assert any(":/local-media:ro" in v for v in svc["mediahub"]["volumes"])

    text = (COMPOSE / "cloud.yml").read_text(encoding="utf-8")
    assert len(re.findall(r"volumes: !override", text)) == 7


def test_cloud_dockerfile_pins_rclone_version():
    df = (COMPOSE / "cloud" / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"rclone/rclone\.git#[0-9a-f]{40} ", df)
    assert "user_allow_other" in df


def test_cloud_image_fixes_and_tests_the_parallel_reader():
    """Stock rclone hangs a read forever when one parallel chunk fails, so the build must patch and test it."""
    df = (COMPOSE / "cloud" / "Dockerfile").read_text(encoding="utf-8")
    steps = [df.index(s) for s in ("git apply /tmp/rclone-parallel-reader.patch",
                                   "go test ./fs/chunkedreader", "go build ")]
    assert steps == sorted(steps)

    patch = (COMPOSE / "cloud" / "rclone-parallel-reader.patch").read_bytes()
    assert b"\r\n" not in patch, "git apply needs LF line endings"
    for test in (b"TestParallelOpenError", b"TestParallelReadError", b"TestParallelSeekError", b"TestParallelLateEOF"):
        assert test in patch


def test_backup_scripts_exclude_cloud_cache():
    ps1 = (COMPOSE / "scripts" / "backup.ps1").read_text(encoding="utf-8")
    sh = (COMPOSE / "scripts" / "backup.sh").read_text(encoding="utf-8")
    assert "_cloud-cache" in ps1
    assert "_cloud-cache" in sh


def test_disk_free_gb_uses_local_disk_path_when_configured(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "LOCAL_DISK_PATH", str(tmp_path))
    http = HttpStack()
    http.arr = AsyncMock(return_value=[{"path": "/media/Shows", "freeSpace": 20_000_000_000_000}])
    free = asyncio.run(http.disk_free_gb())
    assert free is not None and free > 0
    http.arr.assert_not_called()


def test_disk_free_gb_falls_back_to_arr_when_local_disk_path_unset(monkeypatch):
    monkeypatch.setattr(config, "LOCAL_DISK_PATH", "")
    http = HttpStack()
    http.arr = AsyncMock(return_value=[{"path": "/media/Shows", "freeSpace": 123_400_000_000}])
    assert asyncio.run(http.disk_free_gb()) == 123.4


def test_qbittorrent_waits_for_cloud_sentinel_before_init():
    cloud = load("cloud.yml")
    qbit = cloud["services"]["qbittorrent"]
    assert qbit["entrypoint"] == ["/bin/sh", "/usr/local/bin/wait-cloud-mount.sh"]
    assert "./cloud/wait-cloud-mount.sh:/usr/local/bin/wait-cloud-mount.sh:ro" in qbit["volumes"]

    script = COMPOSE / "cloud" / "wait-cloud-mount.sh"
    raw = script.read_bytes()
    assert b"\r\n" not in raw, "shell script must use LF line endings"
    text = raw.decode("utf-8")
    assert "/media/.cloud-mounted" in text
    assert "/init" in text and "exec " in text


def test_wait_cloud_mount_script_syntax_and_behavior(tmp_path):
    import os
    import shutil
    import subprocess

    bash = next(
        (p for p in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\bash.exe")
         if Path(p).exists()),
        None,
    ) or shutil.which("bash")
    if not bash or "system32" in bash.lower() or "windowsapps" in bash.lower():
        pytest.skip("no POSIX bash available")

    script = COMPOSE / "cloud" / "wait-cloud-mount.sh"
    # Syntax check
    chk = subprocess.run([bash, "-n", script.as_posix()], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr

    # Present sentinel: launches init immediately and passes args through
    sentinel = tmp_path / ".cloud-mounted"
    sentinel.write_text("mounted\n", encoding="utf-8")
    env = {**os.environ, "CLOUD_SENTINEL": sentinel.as_posix(), "CLOUD_MOUNT_WAIT_SECONDS": "2",
           "CLOUD_INIT_CMD": "echo"}
    ok = subprocess.run([bash, script.as_posix(), "started-ok"], capture_output=True, text=True, env=env)
    assert ok.returncode == 0 and "started-ok" in ok.stdout

    # Missing sentinel: exits non-zero after timeout without running init
    missing = tmp_path / "nope"
    env_miss = {**env, "CLOUD_SENTINEL": missing.as_posix(), "CLOUD_MOUNT_WAIT_SECONDS": "0"}
    fail = subprocess.run([bash, script.as_posix(), "should-not-run"], capture_output=True, text=True, env=env_miss)
    assert fail.returncode == 1 and "should-not-run" not in fail.stdout


def test_checks_cloud_mount_sentinel_passes_and_fails(monkeypatch, tmp_path, fake_stack):
    sentinel = tmp_path / ".cloud-mounted"
    monkeypatch.setattr(config, "CLOUD_SENTINEL", str(sentinel))
    monkeypatch.setattr(config, "TASTE_PATH", tmp_path / "taste.md")
    (tmp_path / "taste.md").write_text("# Watch taste\n\n## Rated\n", encoding="utf-8")

    # Missing sentinel fails the cloud mount check with actionable guidance.
    rows = asyncio.run(checks._misc())
    hit = [r for r in rows if r["check"] == "cloud mount"]
    assert len(hit) == 1 and not hit[0]["ok"]
    assert "sentinel missing" in hit[0]["detail"]
    assert "mediahub-cloud" in hit[0]["detail"]
    assert "mh down && mh up -d" in hit[0]["detail"]

    # Present sentinel passes it.
    sentinel.write_text("mounted\n", encoding="utf-8")
    rows = asyncio.run(checks._misc())
    hit = [r for r in rows if r["check"] == "cloud mount"]
    assert len(hit) == 1 and hit[0]["ok"] and hit[0]["detail"] == "mounted"


def test_checks_qbit_disk_io_type_when_cloud_sentinel_set(monkeypatch):
    import httpx
    from contextlib import asynccontextmanager

    prefs = {
        "save_path": "/media/Downloads",
        "torrent_content_layout": "Subfolder",
        "dl_limit": config.QBIT_DL_LIMIT_KIB * 1024,
        "up_limit": config.QBIT_UP_LIMIT_KIB * 1024,
        "max_ratio_enabled": True,
        "max_ratio": 2.0,
        "max_seeding_time_enabled": True,
        "max_seeding_time": 10080,
        "disk_io_type": 0,
    }

    @asynccontextmanager
    async def fake_session(timeout):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=prefs))
        ) as c:
            yield c

    monkeypatch.setattr(checks.clients, "qbit_session", fake_session)

    # Without cloud sentinel, disk I/O check is not added.
    monkeypatch.setattr(config, "CLOUD_SENTINEL", "")
    rows = asyncio.run(checks._qbit())
    assert not any(r["check"] == "qbit disk I/O" for r in rows)

    # With cloud sentinel, disk_io_type=0 fails and disk_io_type=2 passes.
    monkeypatch.setattr(config, "CLOUD_SENTINEL", "/media/.cloud-mounted")
    rows = asyncio.run(checks._qbit())
    hit = [r for r in rows if r["check"] == "qbit disk I/O"]
    assert len(hit) == 1 and not hit[0]["ok"] and "disk_io_type=0" in hit[0]["detail"]

    prefs["disk_io_type"] = 2
    rows = asyncio.run(checks._qbit())
    hit = [r for r in rows if r["check"] == "qbit disk I/O"]
    assert len(hit) == 1 and hit[0]["ok"] and "disk_io_type=2" in hit[0]["detail"]


def _posix_bash() -> str | None:
    import shutil
    for cand in (r"C:\Program Files\Git\usr\bin\bash.exe", r"C:\Program Files\Git\bin\bash.exe"):
        if Path(cand).exists():
            return cand
    found = shutil.which("bash")
    return found if found and "system32" not in found.lower() and "windowsapps" not in found.lower() else None


def test_cloud_extra_flags_default_for_gdrive_and_override_for_other_remotes():
    entry = (COMPOSE / "cloud" / "entrypoint.sh").read_text(encoding="utf-8")
    mover = (COMPOSE / "cloud" / "mover.sh").read_text(encoding="utf-8")
    assert "CLOUD_MOUNT_EXTRA_FLAGS" in entry
    assert "CLOUD_MOVER_EXTRA_FLAGS" in mover
    assert "--drive-pacer-min-sleep 10ms --drive-pacer-burst 200 --drive-chunk-size 64M" in entry
    assert "--drive-chunk-size 64M" in mover

    bash = _posix_bash()
    if not bash:
        pytest.skip("no POSIX bash available")
    import subprocess
    probe = r'''
resolve_mount() {
    local REMOTE="${CLOUD_REMOTE:-gdrive_crypt}"
    if [ -z "${CLOUD_MOUNT_EXTRA_FLAGS+x}" ]; then
        case "${REMOTE,,}" in
            gdrive*) CLOUD_MOUNT_EXTRA_FLAGS="--drive-pacer-min-sleep 10ms --drive-pacer-burst 200 --drive-chunk-size 64M" ;;
            *)       CLOUD_MOUNT_EXTRA_FLAGS="" ;;
        esac
    fi
    printf '%s' "$CLOUD_MOUNT_EXTRA_FLAGS"
}
printf 'default=%s\n' "$(unset CLOUD_REMOTE CLOUD_MOUNT_EXTRA_FLAGS; resolve_mount)"
printf 's3=%s\n' "$(CLOUD_REMOTE=s3_crypt; unset CLOUD_MOUNT_EXTRA_FLAGS; resolve_mount)"
printf 'custom=%s\n' "$(CLOUD_REMOTE=s3_crypt CLOUD_MOUNT_EXTRA_FLAGS='--s3-chunk-size 32M' resolve_mount)"
printf 'empty=%s\n' "$(CLOUD_REMOTE=gdrive_crypt CLOUD_MOUNT_EXTRA_FLAGS='' resolve_mount)"
'''
    r = subprocess.run([bash, "-c", probe], capture_output=True, text=True, check=True)
    lines = dict(line.split("=", 1) for line in r.stdout.splitlines())
    assert "--drive-pacer-min-sleep 10ms" in lines["default"]
    assert lines["s3"] == ""
    assert lines["custom"] == "--s3-chunk-size 32M"
    assert lines["empty"] == ""


def test_setup_cloud_and_plex_cloud_safe_have_linux_parity_oauth_note_and_reconnect():
    sh_setup = COMPOSE / "scripts" / "setup-cloud.sh"
    ps_setup = COMPOSE / "scripts" / "setup-cloud.ps1"
    sh_plex = COMPOSE / "scripts" / "plex-cloud-safe.sh"

    assert sh_setup.is_file() and ps_setup.is_file() and sh_plex.is_file()
    for p in (sh_setup, sh_plex):
        raw = p.read_bytes()
        assert b"\r\n" not in raw, f"{p.name} must use LF line endings"

    sh_text = sh_setup.read_text(encoding="utf-8")
    ps_text = ps_setup.read_text(encoding="utf-8")
    for text in (sh_text, ps_text):
        assert "In production" in text
        assert "Testing" in text
        assert "7 days" in text
        assert "config reconnect" in text
        assert ".bak-" in text
        assert "lsf" in text
    assert "--reconnect" in sh_text
    assert "-Reconnect" in ps_text


def test_setup_cloud_sh_reconnect_preserves_crypt_keys_and_guards_on_failure(tmp_path):
    import os
    import subprocess

    bash = _posix_bash()
    if not bash:
        pytest.skip("no POSIX bash available")

    sh_setup = COMPOSE / "scripts" / "setup-cloud.sh"
    stub_dir = tmp_path / "stub"
    stub_dir.mkdir()

    # Stub docker: simulates image inspect, reconnect (optionally mutating crypt or failing lsf).
    docker_stub = stub_dir / "docker"
    docker_stub.write_bytes(b"""#!/bin/sh
case "$1" in
  image) exit 0 ;;
  run)
    # Find -v <host>:<container>
    out_host=""
    for arg in "$@"; do
      case "$arg" in
        *:/out) out_host="${arg%:/out}" ;;
      esac
    done
    case "$*" in
      *"config reconnect"*)
        if [ "${STUB_MUTATE_CRYPT:-0}" = "1" ]; then
          sed -i 's/password = OBSCURED_ONE/password = TAMPERED/' "$out_host/rclone.conf"
        else
          sed -i 's/token = OLD_TOKEN/token = NEW_TOKEN/' "$out_host/rclone.conf"
        fi
        exit 0
        ;;
      *"lsf"*)
        [ "${STUB_LSF_FAIL:-0}" = "1" ] && exit 1
        echo "Shows/"
        exit 0
        ;;
    esac
    exit 0
    ;;
esac
exit 0
""")
    docker_stub.chmod(0o755)

    def run_reconnect(home: Path, **extra_env):
        env = {
            **os.environ,
            "MEDIAHUB_HOME": home.as_posix(),
            "PATH": os.pathsep.join([str(stub_dir), str(Path(bash).parent), os.environ.get("PATH", "")]),
            **extra_env,
        }
        return subprocess.run([bash, sh_setup.as_posix(), "--reconnect"], capture_output=True, text=True, env=env, cwd=tmp_path)

    # 1. Missing rclone.conf fails cleanly.
    h_missing = tmp_path / "missing"
    r0 = run_reconnect(h_missing)
    assert r0.returncode == 1 and "does not exist" in r0.stderr

    sample_conf = (
        "[gdrive]\ntype = drive\ntoken = OLD_TOKEN\n\n"
        "[gdrive_crypt]\ntype = crypt\nremote = gdrive:mediahub-vault\n"
        "password = OBSCURED_ONE\npassword2 = OBSCURED_TWO\n"
    )

    # 2. Mutated crypt section aborts WITHOUT overwriting rclone.conf.
    h_mut = tmp_path / "mut"
    h_mut.mkdir()
    (h_mut / "rclone.conf").write_text(sample_conf, encoding="utf-8")
    r_mut = run_reconnect(h_mut, STUB_MUTATE_CRYPT="1")
    assert r_mut.returncode == 1 and "changed unexpectedly" in r_mut.stderr
    assert "OLD_TOKEN" in (h_mut / "rclone.conf").read_text(encoding="utf-8")
    assert "OBSCURED_ONE" not in (r_mut.stdout + r_mut.stderr)

    # 3. Failed lsf verification aborts WITHOUT overwriting rclone.conf.
    h_lsf = tmp_path / "lsf"
    h_lsf.mkdir()
    (h_lsf / "rclone.conf").write_text(sample_conf, encoding="utf-8")
    r_lsf = run_reconnect(h_lsf, STUB_LSF_FAIL="1")
    assert r_lsf.returncode == 1 and "could not list decrypted remote" in r_lsf.stderr
    assert "OLD_TOKEN" in (h_lsf / "rclone.conf").read_text(encoding="utf-8")

    # 4. Valid reconnect creates backup, updates token, keeps crypt keys intact, reminds whole-stack restart.
    h_ok = tmp_path / "ok"
    h_ok.mkdir()
    (h_ok / "rclone.conf").write_text(sample_conf, encoding="utf-8")
    r_ok = run_reconnect(h_ok)
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    assert list(h_ok.glob("rclone.conf.bak-*")), "must create backup before reconnecting"
    final_conf = (h_ok / "rclone.conf").read_text(encoding="utf-8")
    assert "NEW_TOKEN" in final_conf and "OBSCURED_ONE" in final_conf and "OBSCURED_TWO" in final_conf
    assert "mh.sh down && compose/mh.sh up -d" in r_ok.stdout
    assert "OBSCURED_ONE" not in (r_ok.stdout + r_ok.stderr)
    assert "NEW_TOKEN" not in (r_ok.stdout + r_ok.stderr)
