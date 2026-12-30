"""The watch loop is patient: it keeps a stalled download and its progress for a day, swaps a title at most
twice a week whatever torrents it goes through, and sends one alert about it."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app import config, watch
from fake_stack import GB

NOW = datetime(2026, 11, 4, 12, 0, tzinfo=timezone.utc)
START = NOW - timedelta(days=30)
STEP = timedelta(minutes=6)          # the longest gap that does not count as "the loop was off"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def f(fake_stack, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REQUESTS_PATH", tmp_path / "requests.json")
    monkeypatch.setattr(config, "CLOUD_SENTINEL", "")
    monkeypatch.setattr(config, "WEEKLY_CLEANUP", "off")
    monkeypatch.setattr(config, "WEEKLY_PICKS", "off")
    monkeypatch.setattr(config, "PLEX_AUDIT", "off")
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "watch-state.json")
    monkeypatch.setattr(watch.notify, "send", AsyncMock(return_value=True))
    watch._ALERTS.clear()
    fake_stack.seed_show(5, "Copper Valley", tmdb_id=500, seasons={1: 3})
    yield fake_stack
    watch._ALERTS.clear()


def pack(f, h, **torrent):
    f.seed_download(h * 40, series_id=5, season=1, episodes=(1, 2, 3), imported=False, queued=True,
                    title=f"Copper.Valley.S01.1080p.{h}", resolution=1080, size=6 * GB, torrent={
                        "state": "stalledDL", "num_seeds": 0, "availability": 0.3, "progress": 0.2,
                        "downloaded": 10 ** 9, "added_on": int(START.timestamp()), **torrent})


def offer(f, h, seeders=40):
    f.seed_release("sonarr", f"Copper.Valley.S01.1080p.{h}", series_id=5, season=1, seeders=seeders, size=6 * GB,
                   full_season=True, info_hash=h * 40)


def passes(state, start, hours):
    """The loop's passes over `hours`; the time after them."""
    async def go():
        t, end = start, start + timedelta(hours=hours)
        while t < end:
            await watch._run_pass(state, t)
            t += STEP
        return t
    return run(go())


def alerts():
    return [a for call in watch.notify.send.await_args_list for a in call.args[0]]


def fresh():
    return {"items": {}, "actions": []}


@pytest.mark.parametrize("downloaded, kept, swapped", [(10 ** 9, 23.5, 25), (0, 5.5, 7)])
def test_a_stall_is_kept_first_and_swapped_later(f, downloaded, kept, swapped):
    pack(f, "a", downloaded=downloaded)
    offer(f, "b")
    state = fresh()
    t = passes(state, NOW, kept)
    item = state["items"]["sonarr:" + "a" * 40]
    assert f.grabbed == [] and item["verdict"] == "stalled" and "nothing to do" in item["why"]
    passes(state, t, swapped - kept)
    assert f.grabbed == [("sonarr", "Copper.Valley.S01.1080p.b")] and alerts() == []


def test_a_sharer_who_comes_by_now_and_then_keeps_the_download(f):
    pack(f, "a")
    offer(f, "b")
    state, t = fresh(), NOW
    for n in range(6):                   # some data every 20 hours, for five days
        f._torrents["a" * 40]["downloaded"] += 10 ** 8
        t = passes(state, t, 20)
    assert f.grabbed == [] and alerts() == []


def test_waiting_in_the_queue_is_not_a_stall(f):
    pack(f, "a", state="queuedDL")
    offer(f, "b")
    state = fresh()
    t = passes(state, NOW, 40)
    f._torrents["a" * 40]["state"] = "stalledDL"
    passes(state, t, 20)
    assert f.grabbed == []


def test_two_swaps_a_week_per_title_whatever_the_torrent_then_one_alert(f):
    state, t = fresh(), NOW
    pack(f, "a")
    for h, new in ("ab", "bc"):
        offer(f, new)
        t = passes(state, t, 25)
        pack(f, new)                     # the replacement stalls as well
    offer(f, "d")
    assert len(f.grabbed) == 2
    t = passes(state, t, 71)
    assert len(f.grabbed) == 2 and alerts() == []        # three days before anybody is asked
    t = passes(state, t, 24)
    assert len(f.grabbed) == 2 and [(a.kind, a.title) for a in alerts()] == [("stuck_download", "Copper Valley season 1")]
    passes(state, t, 48)                 # a week after the first swap it may be swapped again
    assert len(f.grabbed) == 3 and len(alerts()) == 1


def test_a_copy_hardly_anyone_shares_is_not_worth_a_swap(f):
    pack(f, "a")
    offer(f, "b", seeders=4)
    state = fresh()
    passes(state, NOW, 30)
    assert f.grabbed == [] and alerts() == [] and f.queue_ids("sonarr")
    offer(f, "c", seeders=5)
    passes(state, NOW + timedelta(hours=30), 20)
    assert f.grabbed == [("sonarr", "Copper.Valley.S01.1080p.c")]


def test_a_broken_download_does_not_wait(f):
    pack(f, "a", state="error")
    offer(f, "b", seeders=1)
    run(watch._run_pass(fresh(), NOW))
    assert f.grabbed == [("sonarr", "Copper.Valley.S01.1080p.b")]
