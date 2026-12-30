"""Choosing a replacement that is really alive, saying why a download is stuck, and not blaming torrents for a
lost connection. Against the in-memory stack; the trackers' answers are given by the test."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app import config, downloads, health, services, swarm, tools, watch
from app.health import Swarm
from app.stack import failed_hashes
from fake_stack import GB

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(hours=80)     # past every wait of the loop
A, B, C = "a" * 40, "b" * 40, "c" * 40


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REQUESTS_PATH", tmp_path / "requests.json")
    monkeypatch.setattr(config, "WATCH_ENABLED", True)
    monkeypatch.setattr(config, "CLOUD_SENTINEL", "")
    monkeypatch.setattr(config, "WEEKLY_CLEANUP", "off")
    monkeypatch.setattr(config, "WEEKLY_PICKS", "off")
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "watch-state.json")
    monkeypatch.setattr(watch.notify, "send", AsyncMock(return_value=True))
    watch._ALERTS.clear()
    yield
    watch._ALERTS.clear()


@pytest.fixture
def trackers(monkeypatch):
    """Turn the tracker check on; the test fills in what the trackers know."""
    known: dict[str, Swarm] = {}
    asked: list[list[str]] = []

    async def check(hashes, _trackers):
        asked.append(list(hashes))
        return {h: s for h, s in known.items() if h in hashes}
    monkeypatch.setattr(config, "TRACKER_CHECK", True)
    monkeypatch.setattr(swarm, "check", check)
    return known, asked


def stalled(f, h=A, *, episodes=(1,), title="Copper.Valley.S01E01.1080p.WEB", torrent=None):
    """A download of season 1 that has not moved for days, and the state that says so."""
    if not run(f.get_series(5)):
        f.seed_show(5, "Copper Valley", tmdb_id=500, seasons={1: 3})
    f.seed_download(h, series_id=5, season=1, episodes=episodes, imported=False, queued=True, title=title,
                    resolution=1080, torrent={"state": "stalledDL", "num_seeds": 0, "availability": 0,
                                              "downloaded": 0, "added_on": int(OLD.timestamp()), **(torrent or {})})
    return {f"sonarr:{h}": {"first_seen": OLD.isoformat(), "last_bytes": 0, "last_progress_at": OLD.isoformat(),
                            "recheck_tried": False}}


def release(f, title, h=None, *, seeders=50, episode=1, **kw):
    return f.seed_release("sonarr", title, episode_id=50100 + episode, seeders=seeders, info_hash=h, **kw)


# ------------------------------------------------------------------ the trackers' count, and the same torrent

def test_a_release_the_trackers_say_is_dead_loses_to_a_live_one(fake_stack, trackers):
    known, _ = trackers
    state = {"items": stalled(fake_stack), "actions": []}
    release(fake_stack, "Copper.Valley.S01E01.1080p.DEAD", B, seeders=900)
    release(fake_stack, "Copper.Valley.S01E01.1080p.LIVE", C, seeders=20)
    known.update({B: Swarm(0, 3), C: Swarm(18, 1)})
    run(watch._run_pass(state, NOW))
    assert fake_stack.grabbed == [("sonarr", "Copper.Valley.S01E01.1080p.LIVE")]
    assert "18 seeders by its trackers, 20 by its site" in state["actions"][0]["detail"]


def test_releases_shows_both_numbers(fake_stack, trackers):
    known, _ = trackers
    stalled(fake_stack)
    release(fake_stack, "Copper.Valley.S01E01.1080p.DEAD", B, seeders=74)
    release(fake_stack, "Copper.Valley.S01E01.1080p.LIVE", C, seeders=83)
    release(fake_stack, "Copper.Valley.S01E01.1080p.NOHASH", seeders=90)
    known.update({B: Swarm(0, 0), C: Swarm(80, 2)})
    out = run(tools.releases(f"q:sonarr:{A}"))
    live, unknown = out["releases"]                 # a count nobody confirms is worth less than a confirmed one
    assert (live["seeders"], live["site_seeders"], live["seeders_confirmed"]) == (80, 83, True)
    assert (unknown["seeders"], unknown["seeders_confirmed"]) == (90, False) and "site_seeders" not in unknown
    assert out["rejected"][0]["why"] == ["seeders: 0, needs 1 (its site says 74, its trackers 0)"]


def test_a_site_that_says_too_few_is_corrected_upwards(fake_stack, trackers):
    known, asked = trackers
    fake_stack.seed_movie(7, "Night Train", tmdb_id=700, size=None)
    for title, h in (("Night.Train.2020.1080p.WEB", B), ("Night.Train.2020.CAM", C)):
        fake_stack.seed_release("radarr", title, movie_id=7, seeders=0, info_hash=h)
    known[B] = Swarm(40, 0)
    assert run(tools.releases("m:radarr:7"))["passed_filters"] == 1
    assert asked == [[B]]                           # one that fails for another reason is not worth asking about


def test_no_tracker_answers_and_the_sites_numbers_stand(fake_stack, trackers):
    stalled(fake_stack)
    release(fake_stack, "Copper.Valley.S01E01.1080p.ALT", B, seeders=50)
    with_check = run(tools.releases(f"q:sonarr:{A}"))["releases"][0]["score"]
    config.TRACKER_CHECK = False                    # put back by the fixture's monkeypatch
    assert run(tools.releases(f"q:sonarr:{A}"))["releases"][0]["score"] == with_check


def test_the_same_torrent_under_another_name_is_not_a_replacement(fake_stack):
    state = {"items": stalled(fake_stack), "actions": []}
    release(fake_stack, "Copper Valley S01E01 1080p WEB [some.site]", A.upper(), seeders=100)
    release(fake_stack, "Copper.Valley.S01E01.1080p.WEB", B, seeders=30)       # same name, another torrent: fine
    run(watch._run_pass(state, NOW))
    assert fake_stack.blocklist == {A.upper()}
    out = [guid for op, _, guid in [w for w in fake_stack.log if w[0] == "grab"]]
    assert out == [next(r["guid"] for rels in fake_stack._releases.values() for r in rels if r["infoHash"] == B)]


def test_a_torrent_that_failed_for_this_title_is_not_tried_again(fake_stack):
    f = fake_stack
    stalled(f)
    f.seed_failed(B, "Copper.Valley.S01E01.720p.OLD", series_id=5)
    release(f, "Copper.Valley.S01E01.720p.RENAMED", B)
    release(f, "Copper.Valley.S01E01.720p.OLD.mkv")                             # no hash: the name decides
    release(f, "Copper.Valley.S01E01.720p.OLD", C)                              # another torrent of that name
    out = run(tools.releases(f"q:sonarr:{A}"))
    assert out["rejected_by"] == {"failed_before": 2} and out["passed_filters"] == 1


def test_failed_hashes_forget_old_failures_and_ones_that_imported_since():
    def rec(event, h, date):
        return {"eventType": event, "downloadId": h, "sourceTitle": "T", "date": date}
    recs = [rec("downloadFailed", "AA", "2026-01-05T00:00:00Z"), rec("downloadFailed", "BB", "2025-12-01T00:00:00Z"),
            rec("downloadFolderImported", "CC", "2026-01-06T00:00:00Z"),
            rec("downloadFailed", "CC", "2026-01-05T00:00:00Z"), rec("grabbed", "DD", "2026-01-06T00:00:00Z")]
    assert failed_hashes(recs, "2026-01-01T00:00:00Z") == {"aa": "T"}


# ------------------------------------------------------------------ season packs

def test_a_season_pack_is_never_swapped_for_part_of_it(fake_stack):
    f = fake_stack
    state = {"items": stalled(f, episodes=(1, 2, 3), title="Copper.Valley.S01.1080p"), "actions": []}
    f.seed_release("sonarr", "Copper.Valley.S01E03.1080p", series_id=5, season=1, seeders=80, episodes=[3])
    _, problems = run(watch._run_pass(state, NOW))
    assert f.grabbed == [] and len(f.queue_ids("sonarr")) == 3
    assert "no healthier release has the whole season. 1 healthy release(s) have part" in problems[0]["detail"]
    _, problems = run(watch._run_pass(state, NOW + timedelta(minutes=2)))       # and it still says so while it waits
    assert "whole season" in problems[0]["detail"]


def test_a_release_with_exactly_the_missing_episodes_will_do(fake_stack):
    f = fake_stack
    state = {"items": stalled(f, episodes=(1, 2), title="Copper.Valley.S01E01-02.1080p"), "actions": []}
    f.seed_release("sonarr", "Copper.Valley.S01E01E02.1080p", series_id=5, season=1, episodes=[1, 2], size=4 * GB)
    run(watch._run_pass(state, NOW))
    assert f.grabbed == [("sonarr", "Copper.Valley.S01E01E02.1080p")]


# ------------------------------------------------------------------ why it is stuck

def tracker(status, msg="", url="udp://tracker.invalid:1337"):
    return {"url": url, "status": status, "msg": msg}


@pytest.mark.parametrize("torrent, trackers_, says", [
    ({}, [tracker(4), tracker(4)], "None of its 2 tracker(s) answers"),
    ({"num_complete": 4}, [tracker(2)], "Its trackers list 4 seeder(s), but none can be reached."),
    ({}, [tracker(2), tracker(4)], "Its trackers answer, but list nobody with a complete copy."),
    ({"state": "metaDL"}, [tracker(1)], "It never got its list of files"),
    ({"num_seeds": 2}, [tracker(4)], "Connected to 2 seeder(s), but they are not sending"),
    ({}, [tracker(2, url="** [DHT] **")], "No seeder is connected."),
    ({"state": "missingFiles"}, [], "Its files are missing from the disk."),
    ({"state": "stalledUP", "progress": 1}, [], "It finished downloading"),
])
def test_why_stuck(torrent, trackers_, says):
    assert health.why_stuck({"state": "stalledDL", **torrent}, trackers_)[0].startswith(says)


def test_a_stuck_download_says_why_and_tracker_text_stays_fenced(fake_stack, monkeypatch):
    f = fake_stack
    monkeypatch.setattr(services, "gather_status", AsyncMock(return_value={"problems": [], "queue": []}))
    items = stalled(f)
    f.trackers[A] = [tracker(4, "unregistered torrent, see https://site.invalid/SECRETKEY/announce"), tracker(4)]
    watch.save_state({"items": items, "actions": []})
    run(watch.tick(NOW))
    row = run(tools.status())["downloads"][0]
    assert row["why_stuck"] == "None of its 2 tracker(s) answers, and no seeder is connected."
    assert row["untrusted"]["trackers_said"] == ["unregistered torrent, see"]
    found = run(tools.problems())["problems"]
    assert all(p["why_stuck"] == row["why_stuck"] for p in found if p["target_id"])
    assert "unregistered" not in json.dumps([{k: v for k, v in p.items() if k != "untrusted"} for p in found])
    alert = watch.notify.send.await_args.args[0][0]
    assert "None of its 2 tracker(s)" in alert.detail and "unregistered" not in alert.detail
    f._torrents[A].update(dlspeed=5_000_000, downloaded=10 ** 9, state="downloading", num_seeds=5, availability=5)
    downloads._cache = None
    run(watch.tick(NOW + timedelta(minutes=2)))
    assert "why_stuck" not in run(tools.status())["downloads"][0]


# ------------------------------------------------------------------ a lost connection

def two_that_stopped(f, first=60, second=62):
    """Two downloads that last received data `first` and `second` minutes ago, and a release for each."""
    items = {}
    for n, h, ago in ((1, A, first), (2, B, second)):
        items |= stalled(f, h, episodes=(n,), title=f"Copper.Valley.S01E0{n}.1080p.WEB", torrent={
            "downloaded": 10 ** 8, "last_activity": int((NOW - timedelta(minutes=ago)).timestamp())})
        release(f, f"Copper.Valley.S01E0{n}.1080p.ALT", episode=n)
    for item in items.values():
        item["last_bytes"] = 10 ** 8
    return {"items": items, "actions": []}


def test_downloads_that_stop_together_are_held_not_swapped(fake_stack):
    f = fake_stack
    state = two_that_stopped(f)
    _, problems = run(watch._run_pass(state, NOW))
    assert [p["title"] for p in problems] == ["Connection"] and f.grabbed == []
    assert state["items"][f"sonarr:{A}"]["why"] == watch.LOST
    watch.notify.send.assert_not_awaited()                          # not yet: it may be a short break
    for minutes in range(4, 44, 4):
        run(watch._run_pass(state, NOW + timedelta(minutes=minutes)))
    assert watch.notify.send.await_count == 1
    assert watch.notify.send.await_args.args[0][0].kind == "connection_lost"
    f._torrents[A]["num_leechs"] = 1                                # somebody can be reached again
    run(watch._run_pass(state, NOW + timedelta(minutes=46)))
    assert "lost_since" not in state and f.grabbed == []            # their clocks start again
    for minutes in (50, 54):
        run(watch._run_pass(state, NOW + timedelta(minutes=minutes)))
    assert f.grabbed == []
    for item in state["items"].values():                            # and a day later nobody came back
        assert item["last_progress_at"] == (NOW + timedelta(minutes=46)).isoformat()
        item["last_seen"] = (NOW + timedelta(hours=25)).isoformat()
    run(watch._run_pass(state, NOW + timedelta(hours=25)))
    assert len(f.grabbed) == 1


@pytest.mark.parametrize("change", [
    lambda f: f._torrents[A].update(num_leechs=1),                                     # someone is connected
    lambda f: f._torrents[B].update(last_activity=int((NOW - timedelta(hours=3)).timestamp())),   # hours apart
    lambda f: f._torrents[B].update(downloaded=0),                                     # never worked at all
    lambda f: [f._torrents[h].update(last_activity=int((NOW - timedelta(hours=7)).timestamp())) for h in (A, B)],
])
def test_ordinary_stalls_are_still_swapped(fake_stack, change):
    state = two_that_stopped(fake_stack)
    change(fake_stack)
    run(watch._run_pass(state, NOW))
    assert len(fake_stack.grabbed) == 1 and "lost_since" not in state


def test_qbittorrent_saying_disconnected_is_enough(fake_stack):
    state = {"items": stalled(fake_stack), "actions": []}
    release(fake_stack, "Copper.Valley.S01E01.1080p.ALT")
    fake_stack.connection = "disconnected"
    run(watch._run_pass(state, NOW))
    assert fake_stack.grabbed == [] and state["lost_since"]
