import asyncio
import subprocess
import time
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock

import pytest

from app import config, playback_cache as cache
from test_cloud import _posix_bash
from test_compose import COMPOSE


def episode(n, season=1, **extra):
    file = f"/media/Shows/Series/S{season}/Episode {n}.mkv"
    return {"type": "episode", "grandparentRatingKey": "42", "parentIndex": season,
            "index": n, "ratingKey": season * 100 + n, "Media": [{"Part": [{"file": file}]}],
            "Player": {"state": "playing"}, **extra}


def test_next_two_cross_seasons_and_skip_watched():
    leaves = [episode(2, 2), episode(5, viewCount=1), episode(1, 2),
              episode(4), episode(4), episode(7, 0), episode(3), episode(6, Media=[])]
    assert cache.upcoming(leaves, (1, 3)) == [cache.video_path(episode(4)), cache.video_path(episode(1, 2))]
    assert cache.upcoming(leaves, (2, 2)) == []


@pytest.mark.parametrize("file", ["/media/Shows/x/../../etc/passwd.mkv", "/media/Shows/.hidden/x.mkv",
                                  "/media/Downloads/x/movie.mp4", "/media/Shows/x/video.exe",
                                  "/etc/passwd", "/media/Shows/x/..\\bad.mkv", "/media/Shows/x/\x00bad.mkv"])
def test_reject_untrusted_paths(file):
    assert cache.video_path(episode(1, Media=[{"Part": [{"file": file}]}])) is None


@pytest.fixture
def library(monkeypatch, tmp_path):
    root = tmp_path / "media"
    local = tmp_path / "local"
    local.mkdir()
    rel = cache.video_path(episode(2))
    (root / rel).parent.mkdir(parents=True)
    (root / rel).write_bytes(b"x" * 1024)
    sentinel = root / ".cloud-mounted"
    sentinel.touch()
    monkeypatch.setattr(cache, "MEDIA", root)
    monkeypatch.setattr(config, "LOCAL_DISK_PATH", str(local))
    monkeypatch.setattr(config, "CLOUD_SENTINEL", str(sentinel))
    monkeypatch.setattr(config, "CLOUD_PREFETCH", True)
    monkeypatch.setattr(config, "DISK_GUARD_GB", 0)
    monkeypatch.setattr(config, "CLOUD_CACHE_MAX_SIZE", "160000000000B")
    monkeypatch.setattr(cache, "_status", {})
    return rel


def test_cache_guards(library, monkeypatch):
    assert cache.enabled()
    assert cache.byte_limit("160000000000B") == 160_000_000_000
    assert cache.byte_limit("50G") == 50 * 1024 ** 3
    assert cache.byte_limit("invalid") == 0
    assert cache.warm(library, Event()) == "cached"
    abort = Event()
    abort.set()
    assert cache.warm(library, abort) == "interrupted"
    monkeypatch.setattr(config, "DISK_GUARD_GB", 10**8)
    assert cache.warm(library, Event()) == "space"
    monkeypatch.setattr(config, "CLOUD_CACHE_MAX_SIZE", "1B")
    assert cache.warm(library, Event()) == "skip"
    local = Path(config.LOCAL_DISK_PATH) / library
    local.parent.mkdir(parents=True)
    local.touch()
    assert cache.warm(library, Event()) == "local"
    Path(config.CLOUD_SENTINEL).unlink()
    assert cache.warm(library, Event()) == "mount"
    monkeypatch.setattr(config, "CLOUD_SENTINEL", "")
    assert not cache.enabled()


@pytest.mark.asyncio
async def test_prefetch_yields_to_viewer_and_resumes_idle(library, fake_stack, monkeypatch):
    fake_stack.sessions = [episode(1)]
    monkeypatch.setattr(fake_stack, "plex_leaves", AsyncMock(return_value=[episode(n) for n in range(1, 6)]))
    worker = cache.Prefetch()
    await worker.tick(0)
    assert cache.status()["state"] == "yielding"
    assert len(worker.plans["42"][2]) == 2
    await worker.tick(91)
    assert worker.current == library
    await worker.reader
    await worker.tick(92)
    assert cache.status()["completed"] == 1
    assert worker.current == cache.video_path(episode(3))
    fake_stack.sessions[0]["Player"]["state"] = "buffering"
    await worker.tick(93)
    assert worker.abort.is_set()
    await asyncio.gather(worker.reader, return_exceptions=True)
    fake_stack.sessions = [episode(2)]
    await worker.tick(95)
    assert library not in worker.plans["42"][2]
    assert cache.status()["state"] == "yielding"
    fake_stack.sessions = []
    await worker.tick(96)
    assert worker.current == cache.video_path(episode(4))
    await asyncio.gather(worker.reader, return_exceptions=True)
    await worker.tick(96 + cache.MAX_AGE)
    assert cache.status()["pending"] == 0
    assert not worker.plans


@pytest.mark.asyncio
async def test_switch_shows_and_share_a_queue_for_simultaneous_sessions(fake_stack, monkeypatch):
    leaves = AsyncMock(return_value=[episode(n) for n in range(1, 10)])
    monkeypatch.setattr(fake_stack, "plex_leaves", leaves)
    worker = cache.Prefetch()
    await worker.plan([episode(1)], 0)
    sessions = [episode(2, grandparentRatingKey="99"), episode(4, grandparentRatingKey="99")]
    await worker.plan(sessions, 1)
    await worker.plan(sessions[::-1], 2)
    assert leaves.await_count == 2
    assert list(worker.plans) == ["99"]
    assert worker.plans["99"][2] == [cache.video_path(episode(n)) for n in (5, 6)]
    await worker.plan([], 3)
    assert list(worker.plans) == ["99"]
    await worker.plan([{"type": "movie"}], 4)
    assert not worker.plans


def test_recent_import_retention_fits_budget(tmp_path):
    bash = _posix_bash()
    if not bash:
        pytest.skip("bash unavailable")
    root = tmp_path / "media"
    root.mkdir()
    (root / "older.mkv").write_bytes(b"a" * 9)
    time.sleep(0.05)
    (root / "new file.mkv").write_bytes(b"b" * 8)
    (root / "partial.part").write_bytes(b"c" * 3)
    (root / "too-large.mkv").write_bytes(b"x" * 100)
    script = COMPOSE / "cloud" / "retention.sh"
    cmd = r'''
set -eu
PATH=/usr/bin:$PATH
source "$1"
select_recent 10 10080 media
test "${#retained[@]}" = 1
test "${retained[media/new file.mkv]}" = 1
select_recent 0 10080 media
test "${#retained[@]}" = 0
'''
    subprocess.run([bash, "-c", cmd, "retention", script.as_posix()], cwd=tmp_path, check=True)


def test_parallel_mount_defaults():
    script = (COMPOSE / "cloud" / "entrypoint.sh").read_text(encoding="utf8")
    for flag, key, value in [("chunk-size", "CHUNK_SIZE", "4M"), ("chunk-streams", "STREAMS", "4"),
                             ("ahead", "AHEAD", "128M")]:
        assert f'--vfs-read-{flag} "${{CLOUD_READ_{key}:-{value}}}"' in script
    assert "--vfs-cache-min-free-space" in script
