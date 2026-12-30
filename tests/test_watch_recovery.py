"""The watch loop after a restart: torrents qBittorrent lost although their files are on disk, the cloud
mount not being up yet, and "never grabbed" requests whose grab is simply not loaded yet."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app import config, requests_store, stack, watch
from app.scope import Episodes, Seasons
from fake_stack import GB, ep_id

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
OLD = NOW - timedelta(hours=5)


def run(coro):
    return asyncio.run(coro)


def fresh():
    return {"items": {}, "actions": []}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "WATCH_ENABLED", True)
    monkeypatch.setattr(config, "REQUESTS_PATH", tmp_path / "requests.json")
    monkeypatch.setattr(config, "CLOUD_SENTINEL", "")
    monkeypatch.setattr(config, "WEEKLY_CLEANUP", "off")
    monkeypatch.setattr(config, "WEEKLY_PICKS", "off")
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "watch-state.json")
    monkeypatch.setattr(watch, "MEDIA_ROOT", tmp_path / "media")
    (tmp_path / "media" / "Downloads").mkdir(parents=True)
    monkeypatch.setattr(watch.notify, "send", AsyncMock(return_value=True))
    watch._ALERTS.clear()
    yield
    watch._ALERTS.clear()


# ------------------------------------------------------------------ torrent_files_exist

def test_torrent_files_exist(tmp_path):
    downloads = tmp_path / "media" / "Downloads"
    (downloads / "Pack").mkdir()
    (downloads / "Empty").mkdir()
    (downloads / "Pack" / "ep1.mkv").write_bytes(b"x")
    (downloads / "part.mkv.!qB").write_bytes(b"x")
    (tmp_path / "outside.mkv").write_bytes(b"x")

    def exists(path):
        return watch.torrent_files_exist({"content_path": str(path)})

    assert exists(downloads / "Pack") and exists(downloads / "Pack" / "ep1.mkv")
    assert exists(downloads / "part.mkv")               # unfinished files can carry qBittorrent's suffix
    assert not exists(downloads / "Empty") and not exists(downloads / "Gone.mkv")
    # a stranger wrote the name: nothing outside the media folder, nor the folder itself, counts
    assert not exists(tmp_path / "outside.mkv")
    assert not exists(downloads / ".." / ".." / "outside.mkv")
    assert not exists(tmp_path / "media")
    assert not watch.torrent_files_exist({"content_path": ""}) and not watch.torrent_files_exist({})


# ------------------------------------------------------------------ missingFiles with the files on disk

def _lost_movie(f, tmp_path, *, on_disk=True, progress=0.0):
    """A queued download in missingFiles (qBittorrent then reports progress 0) and a better release."""
    path = tmp_path / "media" / "Downloads" / "Night.Train.mkv"
    if on_disk:
        path.write_bytes(b"x")
    f.seed_movie(7, "Night Train", tmdb_id=700, size=None)
    f.seed_download("dl1", movie_id=7, imported=False, queued=True, title="Night.Train.mkv", tracked_status="warning",
                    torrent={"state": "missingFiles", "progress": progress, "content_path": str(path),
                             "added_on": int(OLD.timestamp())})
    f.seed_release("radarr", "Night.Train.2020.1080p.ALT", movie_id=7, seeders=50)


def _qbit_calls(f):
    return [w for w in f.log if w[0].startswith("qbit_")]


def test_a_start_is_enough_when_the_files_are_back(fake_stack, tmp_path):
    f, state = fake_stack, fresh()
    _lost_movie(f, tmp_path)
    f.files_back.add("dl1")
    run(watch._run_pass(state, NOW))
    assert _qbit_calls(f) == [("qbit_resume", "dl1")]      # no recheck: 100 GB of reading for nothing
    assert state["items"]["radarr:dl1"]["verdict"] == "waiting"
    run(watch._run_pass(state, NOW + timedelta(minutes=2)))
    assert len(_qbit_calls(f)) == 1 and state["missing_recovery"] == {}
    assert f.grabbed == [] and f.blocklist == set()


def test_the_time_a_download_was_lost_is_not_a_stall(fake_stack, tmp_path):
    f = fake_stack
    _lost_movie(f, tmp_path)
    f.files_back.add("dl1")
    state = {"items": {"radarr:dl1": {"first_seen": OLD.isoformat(), "last_bytes": 5, "last_progress_at": OLD.isoformat(),
                                      "dead_since": OLD.timestamp()}}, "actions": []}
    run(watch._run_pass(state, NOW))
    f._torrents["dl1"]["state"] = "stalledDL"                 # back, no peer connected yet
    run(watch._run_pass(state, NOW + timedelta(minutes=2)))
    assert state["items"]["radarr:dl1"]["verdict"] == "progressing" and f.grabbed == []


def test_recheck_follows_a_start_that_did_not_help_then_it_is_dead(fake_stack, tmp_path):
    f, state = fake_stack, fresh()
    _lost_movie(f, tmp_path)
    run(watch._run_pass(state, NOW))
    run(watch._run_pass(state, NOW + timedelta(minutes=2)))
    assert _qbit_calls(f) == [("qbit_resume", "dl1"), ("qbit_recheck", "dl1")]
    run(watch._run_pass(state, NOW + timedelta(minutes=4)))   # checkingDL: wait for it
    assert len(_qbit_calls(f)) == 2 and f.grabbed == [] and state["missing_recovery"] == {"dl1": 2}
    f._torrents["dl1"]["state"] = "missingFiles"
    run(watch._run_pass(state, NOW + timedelta(minutes=6)))
    assert len(_qbit_calls(f)) == 2                           # never a third try
    assert f.grabbed == [("radarr", "Night.Train.2020.1080p.ALT")]


def test_a_failing_qbittorrent_call_is_not_a_reason_to_swap(fake_stack, tmp_path):
    f, state = fake_stack, fresh()
    _lost_movie(f, tmp_path)
    f.qbit_resume = AsyncMock(side_effect=RuntimeError("busy"))
    run(watch._run_pass(state, NOW))
    assert f.grabbed == [] and f.blocklist == set()
    assert state["actions"][0]["action"] == "missing-files-resume-failed"


def test_really_missing_files_are_swapped_as_before(fake_stack, tmp_path):
    f = fake_stack
    _lost_movie(f, tmp_path, on_disk=False)
    run(watch._run_pass(fresh(), NOW))
    assert _qbit_calls(f) == [] and f.grabbed == [("radarr", "Night.Train.2020.1080p.ALT")]


def test_a_seeding_torrent_in_no_queue_is_recovered_too(fake_stack, tmp_path):
    path = tmp_path / "media" / "Downloads" / "Done.mkv"
    path.write_bytes(b"x")
    fake_stack.seed_download("seed", movie_id=9, torrent={"state": "missingFiles", "content_path": str(path)})
    run(watch._run_pass(fresh(), NOW))
    assert _qbit_calls(fake_stack) == [("qbit_resume", "seed")]


@pytest.mark.parametrize("off, swapped", [(timedelta(hours=8), False), (timedelta(minutes=2), True)])
def test_time_the_stack_was_off_does_not_count(fake_stack, off, swapped):
    """No data for 30 hours: enough for a swap, unless the stack was off for 8 of them."""
    f, seen = fake_stack, NOW - off
    f.seed_movie(7, "Night Train", tmdb_id=700, size=None)
    f.seed_download("dl1", movie_id=7, imported=False, queued=True, torrent={
        "state": "stalledDL", "num_seeds": 0, "availability": 0.2, "progress": 0.3, "downloaded": 5,
        "added_on": int((NOW - timedelta(days=2)).timestamp())})
    f.seed_release("radarr", "Night.Train.2020.1080p.ALT", movie_id=7, seeders=50)
    old = (NOW - timedelta(hours=30)).isoformat()
    state = {"items": {"radarr:dl1": {"first_seen": old, "last_seen": seen.isoformat(), "last_bytes": 5,
                                      "last_progress_at": old, "dead_since": (NOW - timedelta(hours=30)).timestamp()}},
             "actions": []}
    run(watch._run_pass(state, NOW))
    assert state["items"]["radarr:dl1"]["verdict"] == "stalled" and bool(f.grabbed) is swapped
    if not swapped:                                           # the clock went on from 22 hours, not from zero
        state["items"]["radarr:dl1"]["last_seen"] = (NOW + timedelta(hours=2)).isoformat()
        run(watch._run_pass(state, NOW + timedelta(hours=2)))
        assert f.grabbed == [("radarr", "Night.Train.2020.1080p.ALT")]


# ------------------------------------------------------------------ the cloud mount

def test_nothing_happens_until_the_cloud_mount_is_up(fake_stack, tmp_path, monkeypatch):
    f = fake_stack
    sentinel = tmp_path / ".cloud-mounted"
    monkeypatch.setattr(config, "CLOUD_SENTINEL", str(sentinel))
    _lost_movie(f, tmp_path, on_disk=False)
    state = {"items": {"radarr:dl1": {"first_seen": OLD.isoformat(), "verdict": "progressing"}}, "actions": []}
    loaded: set[str] = set()
    _, problems = run(watch._run_pass(state, NOW, loaded=loaded))
    assert f.log == [] and f.grabbed == [] and loaded == set()
    assert [p["title"] for p in problems] == ["Cloud mount"]
    assert state["items"]["radarr:dl1"]["verdict"] == "progressing"      # the last verdict stands
    sentinel.write_text("mounted")
    run(watch._run_pass(state, NOW, loaded=loaded))
    assert loaded == {"sonarr", "radarr"}


def test_a_dead_mount_is_not_ready(monkeypatch):
    class Dead:
        def __init__(self, *a): pass
        def is_file(self): raise OSError(107, "Transport endpoint is not connected")
    monkeypatch.setattr(config, "CLOUD_SENTINEL", "/media/.cloud-mounted")
    monkeypatch.setattr(watch, "Path", Dead)
    assert watch.cloud_mount_ready() is False


# ------------------------------------------------------------------ "never grabbed" after a restart

def _request(row):
    run(requests_store.add(row, now=NOW - timedelta(hours=2)))


def _ungrabbed_movie(f):
    f.seed_movie(7, "Night Train", tmdb_id=700, size=None)
    f.seed_release("radarr", "Night.Train.2020.1080p.SECOND", movie_id=7, seeders=50)
    _request({"type": "movie", "app": "radarr", "arr_id": 7, "title": "Night Train"})


SECOND = [("radarr", "Night.Train.2020.1080p.SECOND")]


def test_the_first_pass_after_a_start_rescues_nothing(fake_stack, monkeypatch):
    _ungrabbed_movie(fake_stack)
    stop, real, grabs = asyncio.Event(), watch.tick, []

    async def tick(*, rescue_apps):
        loaded = await real(NOW, rescue_apps=rescue_apps)
        grabs.append(list(fake_stack.grabbed))
        if len(grabs) == 2:
            stop.set()
        return loaded

    async def no_wait(coro, timeout):
        coro.close()
        if stop.is_set():
            return True
        raise asyncio.TimeoutError

    monkeypatch.setattr(watch, "tick", tick)
    monkeypatch.setattr(watch.asyncio, "wait_for", no_wait)
    run(watch.run(stop))
    assert grabs == [[], SECOND]


def test_tick_reports_what_was_loaded_per_app(fake_stack):
    f = fake_stack
    _ungrabbed_movie(f)
    real = f.queue

    async def no_sonarr(app):
        if app == "sonarr":
            raise RuntimeError("no API key")
        return await real(app)

    f.queue = no_sonarr                                       # one app down never blocks the other's requests
    assert run(watch.tick(NOW, rescue_apps=set())) == {"radarr"} and f.grabbed == []
    run(watch.tick(NOW, rescue_apps={"radarr"}))
    assert f.grabbed == SECOND


@pytest.mark.parametrize("broken", ["unreadable", "loading"])
def test_nothing_is_rescued_until_qbittorrent_has_loaded(fake_stack, broken):
    f = fake_stack
    _ungrabbed_movie(f)
    if broken == "unreadable":
        f.qbit_torrents = AsyncMock(side_effect=RuntimeError("starting"))
    else:
        f.seed_download("other", movie_id=99, torrent={"state": "checkingResumeData"})
    assert run(watch.tick(NOW)) == set() and f.grabbed == []


def test_another_torrents_lost_files_do_not_block_rescues(fake_stack):
    _ungrabbed_movie(fake_stack)
    fake_stack.seed_download("gone", movie_id=99, torrent={"state": "missingFiles", "content_path": "/media/x"})
    run(watch._run_pass(fresh(), NOW))
    assert fake_stack.grabbed == SECOND


@pytest.mark.parametrize("qstate", ["downloading", "missingFiles", "stalledUP"])
def test_a_movie_whose_grab_is_still_in_qbittorrent_is_not_grabbed_again(fake_stack, qstate):
    f = fake_stack
    _ungrabbed_movie(f)
    f.seed_download("first", movie_id=7, imported=False, queued=False, torrent={"state": qstate})   # The Covenant
    run(watch._run_pass(fresh(), NOW))
    assert f.grabbed == [] and not run(requests_store.snapshot(NOW))[0].get("attempts")
    f._torrents.clear()                                       # the first copy is gone: now it is ungrabbed
    run(watch._run_pass(fresh(), NOW))
    assert f.grabbed == SECOND


def test_unreadable_history_waits_for_the_next_pass(fake_stack):
    _ungrabbed_movie(fake_stack)
    fake_stack.history_download_ids = AsyncMock(side_effect=RuntimeError("radarr starting"))
    run(watch._run_pass(fresh(), NOW))
    assert fake_stack.grabbed == [] and not run(requests_store.snapshot(NOW))[0].get("attempts")


def test_a_season_whose_pack_is_still_in_qbittorrent_is_not_grabbed_again(fake_stack):
    f = fake_stack
    f.seed_show(5, "Copper Valley", tmdb_id=500, seasons={1: 3, 2: 3}, on_disk={1: [1, 2, 3]})
    f.seed_download("s1", series_id=5, season=1, episodes=[1, 2, 3])                       # seeding, another season
    f.seed_download("s2", series_id=5, season=2, episodes=[1, 2, 3], imported=False)
    f.seed_release("sonarr", "Copper.Valley.S02.1080p.WEB", series_id=5, season=2, size=3 * GB, full_season=True)
    _request({"type": "tv", "app": "sonarr", "arr_id": 5, "title": "Copper Valley", "seasons": [2]})
    run(watch._run_pass(fresh(), NOW))
    assert f.grabbed == []
    f._torrents.pop("s2")
    run(watch._run_pass(fresh(), NOW))
    assert f.grabbed == [("sonarr", "Copper.Valley.S02.1080p.WEB")]


def test_a_deleted_episode_of_a_seeding_pack_can_be_rescued(fake_stack):
    """Its pack was imported, so it is not a grab in flight although the torrent still seeds."""
    f = fake_stack
    f.seed_show(5, "Copper Valley", tmdb_id=500, seasons={2: 3}, on_disk={2: [1, 2]})
    f.seed_download("pack", series_id=5, season=2, episodes=[1, 2, 3])
    f.seed_release("sonarr", "Copper.Valley.S02E03.1080p.WEB", episode_id=ep_id(5, 2, 3))
    _request({"type": "tv", "app": "sonarr", "arr_id": 5, "title": "Copper Valley", "seasons": [2]})
    run(watch._run_pass(fresh(), NOW))
    assert f.grabbed == [("sonarr", "Copper.Valley.S02E03.1080p.WEB")]


def test_pending_download_ids():
    def rec(event, dl, n):
        return {"eventType": event, "downloadId": dl, "episode": {"seasonNumber": 1, "episodeNumber": n}}
    recs = [rec("grabbed", "DONE", 1), rec("downloadFolderImported", "DONE", 1),
            rec("grabbed", "HALF", 2), rec("grabbed", "HALF", 3), rec("downloadFolderImported", "HALF", 2),
            rec("grabbed", "NEW", 3), rec("downloadFailed", "NEW", 3)]
    assert stack.download_ids(recs, pending=True) == {"new"}
    assert stack.download_ids(recs, scope=Episodes(1, (3,)), pending=True) == {"half", "new"}
    assert stack.download_ids(recs, scope=Seasons((2,)), pending=True) == set()
    assert stack.download_ids(recs) == {"done", "half", "new"}
