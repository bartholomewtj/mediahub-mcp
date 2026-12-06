"""The stack seam (app/stack.py's swap point) and the in-memory adapter the other tests rely on.

If FakeStack drifts from HttpStack or stops modelling Sonarr's behaviours, every test built on it
would pass for the wrong reason, so those behaviours are pinned here."""

from __future__ import annotations

import asyncio
import inspect
from unittest.mock import AsyncMock, patch

import pytest

from app import stack
from fake_stack import GB, FakeStack, ep_id


def run(coro):
    return asyncio.run(coro)


def test_every_fake_method_matches_the_http_adapter():
    fake_methods = {n: m for n, m in inspect.getmembers(FakeStack, inspect.iscoroutinefunction)
                    if not n.startswith("_")}
    assert {"get_series", "put_series", "delete_series", "qbit_delete", "plex_sessions"} <= set(fake_methods)
    for name, method in fake_methods.items():
        real = getattr(stack.HttpStack, name, None)
        assert real is not None, f"FakeStack.{name} is not an HttpStack method"
        want = [(p.name, p.kind) for p in inspect.signature(real).parameters.values()]
        got = [(p.name, p.kind) for p in inspect.signature(method).parameters.values()]
        assert got == want, name


def test_using_swaps_the_whole_adapter_and_puts_it_back():
    before = stack.current()
    assert isinstance(before, stack.HttpStack)
    with stack.using(FakeStack()) as fake:
        assert stack.current() is fake
        assert stack.get_series.__self__ is fake
        assert run(stack.get_series(1)) is None
        assert stack.plex_guids({"Guid": [{"id": "tmdb://5"}]}) == {"tmdb": "5"}   # module helpers stay
        assert stack.StackError is not None
    assert stack.current() is before


def test_patching_one_name_still_wins_over_the_adapter(fake_stack):
    with patch.object(stack, "get_series", AsyncMock(return_value={"id": 1})):
        assert run(stack.get_series(1)) == {"id": 1}
    assert run(stack.get_series(1)) is None                 # the patch is gone, the adapter answers again


def test_unknown_names_fail_loudly(fake_stack):
    with pytest.raises(AttributeError, match="refresh_all"):
        stack.refresh_all                                    # not modelled by the fake
    with pytest.raises(AttributeError):
        stack._current_adapter_internals                     # private names never reach the adapter


def test_reads_are_fresh_copies_and_missing_ids_are_none(fake_stack):
    fake_stack.seed_show(7, "Outlander", tmdb_id=56570, seasons={7: 2})
    s = run(stack.get_series(7))
    s["monitored"] = False
    s["seasons"][0]["monitored"] = False
    assert run(stack.get_series(7))["monitored"] is True
    assert run(stack.get_series(8)) is None and run(stack.get_movie(8)) is None
    assert run(stack.put_series({"id": 8, "seasons": []})) is None
    run(stack.delete_series(8))
    run(stack.delete_movie(8))
    assert fake_stack.log == []


def test_put_series_cascades_a_changed_season_flag_onto_its_episodes(fake_stack):
    fake_stack.seed_show(7, "Outlander", tmdb_id=56570, seasons={6: 2, 7: 2}, season_monitored={7: False})
    run(stack.monitor_episodes([ep_id(7, 6, 2)], False))   # an episode the owner unmonitored in season 6
    s = run(stack.get_series(7))
    for x in s["seasons"]:
        x["monitored"] = True
    run(stack.put_series(s))
    assert fake_stack.monitored(7, 7) == [1, 2]            # flag changed: cascaded
    assert fake_stack.monitored(7, 6) == [1]               # flag unchanged: episodes left alone


def test_file_deletes_update_episodes_and_statistics(fake_stack):
    fake_stack.seed_show(7, "Outlander", tmdb_id=56570, seasons={7: 3}, on_disk={7: [1]})
    shared = fake_stack.seed_file(7, 7, [2, 3], size=2 * GB)   # one file, two episodes
    assert run(stack.get_series(7))["statistics"]["sizeOnDisk"] == 3 * GB
    run(stack.delete_episode_files([shared]))
    eps = {e["episodeNumber"]: e for e in run(stack.episodes(7))}
    assert (eps[2]["hasFile"], eps[3]["hasFile"], eps[1]["hasFile"]) == (False, False, True)
    s = run(stack.get_series(7))
    assert (s["statistics"]["sizeOnDisk"], s["seasons"][0]["statistics"]["episodeFileCount"]) == (GB, 1)
    run(stack.delete_series(7))
    assert run(stack.series_list()) == [] and run(stack.episode_files(7)) == []
    assert len(fake_stack.recycled) == 2


def test_new_show_rows_appear_after_the_refresh(fake_stack):
    lk = fake_stack.seed_show(7, "Outlander", tmdb_id=56570, seasons={7: 2}, on_stack=False, rows_after=2)
    assert "id" not in lk and run(stack.series_list()) == []
    added = run(stack.add_series(lk, seasons=[7], profile=1, root="/media/TV"))
    assert added["id"] == 7 and added["seasons"][0]["monitored"] is True
    assert run(stack.episodes(7)) == [] and run(stack.episodes(7)) == []
    assert [e["monitored"] for e in run(stack.episodes(7))] == [True, True]   # rows follow the season flag
    with pytest.raises(stack.StackError, match="already been added"):
        run(stack.add_series(lk, seasons=[7], profile=1, root="/media/TV"))


def test_queue_remove_and_qbit_delete(fake_stack):
    fake_stack.seed_show(7, "Outlander", tmdb_id=56570, seasons={7: 2})
    fake_stack.seed_download("aaa", series_id=7, season=7, episodes=[1, 2], imported=False, queued=True)
    fake_stack.seed_download("bbb", series_id=7, season=7, episodes=[1])
    ids = fake_stack.queue_ids("sonarr")
    assert len(ids) == 2                                   # a pack: one queue record per episode
    run(stack.queue_remove_bulk("sonarr", ids, blocklist=True, search_again=False))
    assert run(stack.queue("sonarr")) == [] and fake_stack.blocklist == {"AAA"}
    assert fake_stack.torrent_hashes() == {"bbb"}
    assert run(stack.history_download_ids("sonarr", series_id=7, episode_ids={ep_id(7, 7, 1)})) == {"bbb"}
    run(stack.qbit_delete(["bbb"], delete_files=True))
    assert run(stack.qbit_torrents()) == []
