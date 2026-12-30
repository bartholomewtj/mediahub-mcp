"""The leaving-soon collection in Plex (app/leaving.py) against the in-memory stack."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from app import config, leaving, stack, tools, watch
from fake_stack import GB

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
NAME = "Leaving soon"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def house(fake_stack, tmp_path, monkeypatch):
    """Two watched movies and a watched show (candidates), and an unwatched movie."""
    monkeypatch.setattr(config, "LEAVING_SOON", NAME)
    monkeypatch.setattr(config, "TASTE_PATH", tmp_path / "taste.md")
    f = fake_stack
    for n, title, viewed in ((70, "Old Movie", True), (71, "Older Movie", True), (72, "Unseen", False)):
        f.seed_movie(n, title, tmdb_id=n * 1000, size=GB)
        f.seed_plex_movie(n * 10, title, tmdb_id=n * 1000, viewed=viewed)
    f.seed_show(1, "Old Show", tmdb_id=1000, tvdb_id=1001, seasons={1: 2}, on_disk={1: [1, 2]})
    f.seed_plex_show(10, "Old Show", tvdb_id=1001, seasons={1: 2}, watched={1: 2})
    return f


def shown(f):
    return {c["section"]: sorted(c["items"]) for c in f.collections.values()}


def candidates():
    return sorted(c["title"] for c in run(tools.cleanup_candidates())["candidates"])


def movies(f):
    return next(c for c in f.collections.values() if c["section"] == "2")


def test_the_collection_follows_the_candidates_and_deletes_nothing(house):
    assert run(leaving.sync()) == {"added": 3, "removed": 0}
    assert shown(house) == {"1": ["10"], "2": ["700", "710"]}
    assert run(leaving.sync()) == {"added": 0, "removed": 0}
    house._plex_items["2"][0]["viewOffset"] = 1000                 # someone started Old Movie again
    house._plex_items["1"][0]["viewedLeafCount"] = 1               # and there is a new episode
    assert run(leaving.sync()) == {"added": 0, "removed": 2}
    assert shown(house) == {"2": ["710"]}                          # an empty collection goes away
    assert house.log == []
    assert all("plex" not in c for c in run(tools.cleanup_candidates())["candidates"])


def test_taking_a_title_out_keeps_it_and_putting_it_back_undoes_that(house):
    run(leaving.sync())
    movies(house)["items"].remove("700")
    out = run(tools.cleanup_candidates())                          # at once, not at the next daily sync
    assert {c["title"] for c in out["candidates"]} == {"Older Movie", "Old Show"}
    assert out["blocked"] == [{"title": "Old Movie", "why": "taken out of the leaving-soon collection in Plex"}]
    run(leaving.sync())
    assert shown(house)["2"] == ["710"]
    movies(house)["items"].append("700")
    assert "Old Movie" in candidates()


def test_a_deleted_title_is_not_a_kept_one(house):
    run(leaving.sync())
    movies(house)["items"].remove("700")
    house._plex_items["2"] = [i for i in house._plex_items["2"] if i["ratingKey"] != 700]
    assert run(leaving.kept()) == set()


def test_a_title_added_by_hand_is_left_there(house):
    run(leaving.sync())
    movies(house)["items"].append("720")
    run(leaving.sync())
    assert shown(house)["2"] == ["700", "710", "720"]


def test_someone_elses_collection_of_that_name_is_never_touched(house):
    house.collections["55"] = {"section": "2", "title": "Leaving Soon", "summary": "mine", "items": ["720"]}
    run(leaving.sync())
    assert house.collections["55"]["items"] == ["720"] and shown(house)["1"] == ["10"]
    assert "Movies" in run(tools.cleanup_candidates())["leaving_soon_problem"]


def test_turning_it_off_or_renaming_it_removes_only_what_was_made(house, monkeypatch):
    house.collections["55"] = {"section": "2", "title": "Mine", "summary": "", "items": ["720"]}
    run(leaving.sync())
    monkeypatch.setattr(config, "LEAVING_SOON", "Going")
    run(leaving.sync())
    assert sorted(c["title"] for c in house.collections.values()) == ["Going", "Going", "Mine"]
    monkeypatch.setattr(config, "LEAVING_SOON", "")
    assert leaving.active()
    run(leaving.sync())
    assert list(house.collections) == ["55"] and not leaving.active()


def test_the_watch_loop_syncs_daily_and_retries_after_a_failure(house):
    state: dict = {}
    real = house.plex_sections

    async def down():
        raise stack.StackError("plex down")
    house.plex_sections = down
    run(watch._leaving_soon(state, NOW))
    assert house.collections == {}
    house.plex_sections = real
    run(watch._leaving_soon(state, NOW + timedelta(minutes=30)))
    assert house.collections == {}
    run(watch._leaving_soon(state, NOW + timedelta(minutes=61)))
    assert len(house.collections) == 2 and state["actions"][0]["action"] == "plex-collection"
    house.collections.clear()
    run(watch._leaving_soon(state, NOW + timedelta(hours=20)))
    assert house.collections == {}
