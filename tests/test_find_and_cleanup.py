"""find() and cleanup_candidates() against the in-memory stack (tests/fake_stack.py)."""

from __future__ import annotations

import asyncio
import time

import pytest

from app import config, stack, tools
from fake_stack import GB

LEDGER = """# plex-recs taste
Last poll: 2026-10-11

## Rated
- 2026-08-26 | tv | tmdb:910001 | Copper Valley (2020) | liked
- 2026-08-26 | tv | tmdb:1000 | Old Finished (2020) | disliked
- 2026-08-26 | tv | tmdb:5000 | Loved (2020) | loved
- 2026-09-01 | movie | tmdb:70000 | Old Movie (2020) | liked

## Unseen

## Skipped

## Not mine
"""


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def ledger(tmp_path, monkeypatch):
    path = tmp_path / "taste.md"
    path.write_text(LEDGER, encoding="utf-8")
    monkeypatch.setattr(config, "TASTE_PATH", path)
    monkeypatch.setattr(tools, "_plex_ids_cache", None)     # find() caches Plex ids for 5 minutes


# ------------------------------------------------------------------ find

@pytest.fixture
def copper(fake_stack):
    f = fake_stack
    f.seed_show(5, "Copper Valley", tmdb_id=910001, tvdb_id=1, seasons={1: 1, 2: 1},
                season_monitored={2: False}, on_disk={1: [1]})
    f.seed_show(6, "Copper Coast", tmdb_id=910005, tvdb_id=2, seasons={0: 2, 1: 6, 2: 8}, on_stack=False)
    f.seed_movie(8, "Copper Mine", tmdb_id=910010, size=4 * GB)
    f.seed_movie(9, "The Copper Age", tmdb_id=910011, on_stack=False)
    f.seed_movie(10, "Glass Orchard", tmdb_id=910002)
    f.seed_plex_show(50, "Copper Valley", tvdb_id=1, seasons={1: 1})
    f.seed_plex_movie(80, "Copper Mine", tmdb_id=910010)
    return f


def test_find_joins_lookup_stack_plex_and_taste(copper):
    out = run(tools.find("copper"))
    assert out["query"] == "copper"
    by = {(r["type"], r["title"]): r for r in out["results"]}
    assert set(by) == {("movie", "Copper Mine"), ("movie", "The Copper Age"),
                       ("tv", "Copper Valley"), ("tv", "Copper Coast")}
    mine = by[("movie", "Copper Mine")]
    assert (mine["tmdb_id"], mine["in_plex"], mine["seasons"]) == (910010, True, None)
    assert mine["on_stack"] == {"monitored": True, "has_file": True, "size_on_disk_gb": 4.0,
                                "monitored_seasons": None, "episodes_on_disk": None}
    age = by[("movie", "The Copper Age")]
    assert (age["on_stack"], age["in_plex"], age["taste"]) == (None, False, None)
    valley = by[("tv", "Copper Valley")]
    assert (valley["tvdb_id"], valley["in_plex"]) == (1, True)
    assert valley["seasons"] == [{"season": 1, "episodes": 1}, {"season": 2, "episodes": 1}]
    assert valley["on_stack"] == {"monitored": True, "has_file": None, "size_on_disk_gb": 1.0,
                                  "monitored_seasons": [1], "episodes_on_disk": 1}
    assert valley["taste"] == {"section": "Rated", "verdict": "liked"}
    coast = by[("tv", "Copper Coast")]
    assert coast["seasons"] == [{"season": 1, "episodes": 6}, {"season": 2, "episodes": 8}]   # no specials
    assert (coast["on_stack"], coast["in_plex"]) == (None, False)
    assert coast["network_or_studio"] == "Net"


def test_find_type_filter_and_empty_query(copper):
    out = run(tools.find("copper", "tv"))
    assert {r["type"] for r in out["results"]} == {"tv"}
    with pytest.raises(tools.ToolError):
        run(tools.find("   "))


def test_find_reports_a_broken_app_and_keeps_the_other(copper):
    real = copper.lookup

    async def lookup(app, term):
        if app == "radarr":
            raise stack.StackError("radarr has no API key")
        return await real(app, term)
    copper.lookup = lookup
    out = run(tools.find("copper"))
    assert out["results"][0] == {"type": "movie", "error": "radarr has no API key"}
    assert {r["title"] for r in out["results"][1:]} == {"Copper Valley", "Copper Coast"}


def test_find_without_plex_still_answers(copper):
    async def down():
        raise stack.StackError("plex has no token")
    copper.plex_sections = down
    out = run(tools.find("copper mine", "movie"))
    assert [(r["title"], r["in_plex"]) for r in out["results"]] == [("Copper Mine", False)]


# ------------------------------------------------------------------ cleanup_candidates

def watched_show(f, sid, title, *, seasons=None, watched=None, last_viewed=None, in_progress=None,
                 on_sonarr=True):
    """Show `sid` on Sonarr (every episode a 1 GB file) and in Plex (key sid*10); fully watched by default."""
    seasons = seasons or {1: 2}
    if on_sonarr:
        f.seed_show(sid, title, tmdb_id=sid * 1000, tvdb_id=sid * 1000 + 1, seasons=seasons,
                    on_disk={n: range(1, c + 1) for n, c in seasons.items()})
    kw = {} if last_viewed is None else {"last_viewed": last_viewed}
    f.seed_plex_show(sid * 10, title, tvdb_id=sid * 1000 + 1, tmdb_id=sid * 1000, seasons=seasons,
                     watched=watched if watched is not None else dict(seasons), in_progress=in_progress, **kw)


@pytest.fixture
def house(fake_stack):
    f = fake_stack
    now = int(time.time())
    watched_show(f, 1, "Old Finished")                                         # disliked
    watched_show(f, 2, "Half Way", seasons={1: 2, 2: 2}, watched={1: 2, 2: 1})
    watched_show(f, 3, "Playing")
    watched_show(f, 4, "Shared")
    watched_show(f, 5, "Loved")
    watched_show(f, 6, "Rewatching", in_progress={(1, 1): 30})
    watched_show(f, 7, "Recent", last_viewed=now - 3600)
    watched_show(f, 8, "Plex Only", on_sonarr=False)
    f.sessions = [{"grandparentRatingKey": 30, "grandparentTitle": "Playing"}]
    f.plays = [{"accountID": 2, "viewedAt": now - 86400, "grandparentKey": "/library/metadata/40"},
               {"accountID": 1, "viewedAt": now - 86400, "grandparentKey": "/library/metadata/10"}]
    for mid, title, kw, size in ((70, "Old Movie", {"viewed": True}, 8 * GB),
                                 (71, "Unwatched Movie", {}, 6 * GB),
                                 (72, "Fresh Movie", {"viewed": True, "last_viewed": now - 3600}, 5 * GB),
                                 (73, "No File", {"viewed": True}, None)):
        f.seed_movie(mid, title, tmdb_id=mid * 1000, size=size)
        f.seed_plex_movie(mid * 10, title, tmdb_id=mid * 1000, **kw)
    return f


def test_cleanup_candidates_picks_watched_titles_and_says_why_not(house):
    out = run(tools.cleanup_candidates())
    got = [(c["candidate_id"], c["scope"], c["size_gb"], c["verdict"]) for c in out["candidates"]]
    assert got == [("t:sonarr:1", "delete_title", 2.0, "disliked"),          # disliked first
                   ("w:sonarr:2:1", "delete_watched_seasons", 2.0, None),
                   ("t:radarr:70", "delete_title", 8.0, "liked")]            # liked last
    assert out["candidates"][1]["seasons"] == [1]
    assert out["total_gb"] == 12.0
    assert out["disk_free_gb"] == house.free_gb
    assert {(b["title"], b["why"]) for b in out["blocked"]} == {
        ("Playing", "playing now"), ("Shared", "another account watched it recently"), ("Loved", "rated loved")}


def test_cleanup_candidates_stops_once_enough_is_freed(house):
    out = run(tools.cleanup_candidates(free_gb=3))
    assert [c["candidate_id"] for c in out["candidates"]] == ["t:sonarr:1", "w:sonarr:2:1"]
    assert out["total_gb"] == 4.0


def test_cleanup_candidates_treat_unreadable_progress_as_in_progress(house):
    async def broken(rating_key):
        raise stack.StackError("plex down")
    house.plex_leaves = broken
    assert run(tools.cleanup_candidates())["candidates"] == []


@pytest.mark.parametrize("require_code, channel, says", [
    (True, True, "delete_any (a title that is not a candidate) needs a one-time code sent to"),
    (False, False, "delete_any (a title that is not a candidate) needs no code."),
    (True, False, "delete_any (a title that is not a candidate) is disabled: it needs a code and there is "
                  "no alert channel to send one."),
])
def test_cleanup_note_describes_how_deleting_is_confirmed(house, monkeypatch, require_code, channel, says):
    """A candidate's delete() never needs a code; delete_any follows its mode (code / no_code / disabled)."""
    monkeypatch.setattr(config, "DELETE_ANY_REQUIRE_CODE", require_code)
    if channel:
        monkeypatch.setattr(config, "WEBHOOK_URL", "http://relay.invalid/hook")
        monkeypatch.setattr(config, "WEBHOOK_KEY", "k")
    note = run(tools.cleanup_candidates())["note"]
    assert note.startswith(config.personalise("Watched on {owner}'s account — may be someone else in the house. "))
    assert "delete() of a candidate needs no code" in note
    assert says in note
    assert "phone" not in note and "{owner}" not in note
