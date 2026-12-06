"""Episode-level request, delete_any and undo: a mid-season "part 2" without touching the rest.

Runs against the in-memory stack (tests/fake_stack.py) and checks the state it ends in."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import config, confirm, deletions, stack, tools, watch
from app.scope import Scope
from fake_stack import GB, FakeStack, ep_id

NOW = datetime(2026, 11, 21, tzinfo=timezone.utc)
PART1 = [1, 2, 3, 4, 5, 6, 7, 8]
PART2 = [9, 10, 11, 12, 13, 14, 15, 16]
REASON = "the owner said part one is not wanted"


def run(coro):
    return asyncio.run(coro)


def episodes(season=7, count=16):
    """Plain episode rows for the watch-loop rules (no stack involved)."""
    return [{"id": 1000 + n, "seasonNumber": season, "episodeNumber": n, "monitored": True,
             "hasFile": False, "episodeFileId": 0, "airDateUtc": "2024-11-01T00:00:00Z"}
            for n in range(1, count + 1)]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        for p in (patch.object(config, "REQUESTS_PATH", self.dir / "requests.json"),
                  patch.object(config, "TASTE_PATH", self.dir / "taste.md"),
                  patch.object(config, "DELETE_ANY_REQUIRE_CODE", False),
                  patch.object(tools.notify, "send", AsyncMock(return_value=True)),
                  patch.object(tools.asyncio, "sleep", AsyncMock())):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.fake = self.enterContext(stack.using(FakeStack(free_gb=96.0)))

    def log(self, name):
        return json.loads((self.dir / name).read_text(encoding="utf-8"))

    def outlander(self, **kw):
        """Season 7 of Outlander, 16 episodes (series id 7)."""
        kw.setdefault("monitored", False)
        kw.setdefault("season_monitored", False)
        return self.fake.seed_show(7, "Outlander", tmdb_id=56570, runtime=59, seasons={7: 16}, **kw)


class RequestEpisodes(Base):
    def request(self, seasons=(7,), eps=PART2):
        return run(tools.request("tv", 56570, list(seasons), list(eps) if eps else None))

    def test_only_those_episodes_are_monitored_and_searched(self):
        self.outlander()
        out = self.request()
        self.assertEqual(out["episodes"], PART2)
        self.assertEqual(self.fake.monitored(7), PART2)       # the season cascade was undone for part 1
        show = self.fake.show(7)
        self.assertTrue(show["monitored"] and show["seasons"][0]["monitored"])
        self.assertEqual(self.fake.commands,
                         [("sonarr", "EpisodeSearch", {"episodeIds": [ep_id(7, 7, n) for n in PART2]})])
        self.assertAlmostEqual(out["estimated_gb"], tools._estimate_gb("tv", 59, 8))
        row = self.log("requests.json")[0]
        self.assertEqual((row["seasons"], row["episodes"]), ([7], PART2))

    def test_missing_episodes_outside_the_request_are_unmonitored(self):
        """The Outlander follow-up: part 1 was left monitored by an earlier request and got grabbed."""
        self.outlander(monitored=True, season_monitored=True)   # every episode monitored, none on disk
        self.request()
        self.assertEqual(self.fake.monitored(7), PART2)

    def test_episodes_on_disk_keep_their_monitoring(self):
        self.outlander(monitored=True, episodes_monitored={7: False}, on_disk={7: [1, 2]})
        run(stack.monitor_episodes([ep_id(7, 7, 1)]))        # episode 1 is on disk and monitored
        self.request()
        self.assertEqual(self.fake.monitored(7), [1] + PART2)   # 2 stays unmonitored, as it was

    def test_new_show_waits_for_episode_rows_then_monitors(self):
        """The Outlander bug: a new show was left unmonitored and nothing was searched."""
        self.outlander(on_stack=False, rows_after=3)
        out = self.request()
        self.assertEqual(out["status"], "added")
        self.assertEqual(self.fake.log[0], ("add_series", 7, [7]))
        self.assertEqual(self.fake.monitored(7), PART2)
        self.assertTrue(self.fake.show(7)["monitored"])
        self.assertEqual([c[1] for c in self.fake.commands], ["EpisodeSearch"])

    def test_new_show_whole_season(self):
        self.outlander(on_stack=False, rows_after=1)
        out = self.request(eps=None)
        self.assertNotIn("episodes", out)
        self.assertEqual(self.fake.monitored(7), list(range(1, 17)))
        self.assertEqual(self.fake.commands, [("sonarr", "SeasonSearch", {"seriesId": 7, "seasonNumber": 7})])

    def test_episode_rows_never_appear(self):
        self.outlander(on_stack=False, rows_after=99)
        with self.assertRaises(tools.ToolError) as cm:
            self.request()
        self.assertIn("30 seconds", str(cm.exception))
        self.assertEqual(self.fake.commands, [])

    def test_monitoring_that_does_not_stick_is_an_error_and_nothing_is_searched(self):
        self.outlander()
        self.fake.monitor_episodes = AsyncMock()           # Sonarr silently drops the episode change
        with self.assertRaises(tools.ToolError) as cm:     # part 1 is still monitored from the cascade
            self.request()
        self.assertIn("did not keep", str(cm.exception))
        self.assertEqual(self.fake.commands, [])

    def test_show_left_unmonitored_is_an_error(self):
        self.outlander()
        self.fake.put_series = AsyncMock(side_effect=lambda s: s)   # Sonarr ignores the series update
        with self.assertRaises(tools.ToolError) as cm:
            self.request()
        self.assertIn("show monitored: False", str(cm.exception))
        self.assertEqual(self.fake.commands, [])

    def test_needs_exactly_one_season(self):
        self.outlander()
        for seasons in ([7, 8], []):
            with self.assertRaises(tools.ToolError):
                self.request(seasons=seasons)
        self.assertEqual(self.fake.log, [])

    def test_movies_have_no_episodes(self):
        with self.assertRaises(tools.ToolError):
            run(tools.request("movie", 1, None, [1]))

    def test_episode_past_the_end_is_refused_before_anything_is_added(self):
        self.outlander(on_stack=False)
        with self.assertRaises(tools.ToolError) as cm:
            self.request(eps=[16, 17])
        self.assertIn("17", str(cm.exception))
        self.assertEqual(self.fake.log, [])
        self.assertIsNone(self.fake.show(7))

    def test_skips_episodes_already_on_disk(self):
        self.outlander(on_disk={7: (9, 10)})
        out = self.request()
        self.assertEqual(out["episodes"], [11, 12, 13, 14, 15, 16])
        self.assertEqual(out["already_on_disk"], [9, 10])
        self.assertEqual(self.fake.commands[0][2]["episodeIds"], [ep_id(7, 7, n) for n in range(11, 17)])

    def test_nothing_to_do_is_an_error(self):
        self.outlander(on_disk={7: PART2})
        with self.assertRaises(tools.ToolError):
            self.request()
        self.assertEqual(self.fake.commands, [])

    def test_season_request_on_an_existing_show(self):
        self.outlander()
        out = self.request(eps=None)
        self.assertNotIn("episodes", out)
        self.assertEqual(self.fake.monitored(7), list(range(1, 17)))
        self.assertEqual(self.fake.commands, [("sonarr", "SeasonSearch", {"seriesId": 7, "seasonNumber": 7})])


class WatchLoop(unittest.TestCase):
    def test_episode_request_never_becomes_a_season_pack(self):
        req = {"type": "tv", "arr_id": 7, "seasons": [7], "episodes": [9, 10]}
        targets = watch.rescue_targets(req, movie=None, episodes=episodes(), queued_movies=set(),
                                       queued_episodes=set(), now=NOW)
        self.assertEqual(targets, ["e:sonarr:1009", "e:sonarr:1010"])

    def test_season_request_still_searches_the_pack(self):
        req = {"type": "tv", "arr_id": 7, "seasons": [7]}
        targets = watch.rescue_targets(req, movie=None, episodes=episodes(), queued_movies=set(),
                                       queued_episodes=set(), now=NOW)
        self.assertEqual(targets, ["s:sonarr:7:7"])


class DeleteEpisodes(Base):
    def setUp(self):
        super().setUp()
        self.fake.free_gb = 120.0
        self.outlander(monitored=True, season_monitored=True, on_disk={7: range(1, 17)})
        # Part 1 came as one torrent, episode 9 as another; both still seed.
        self.fake.seed_download("parthash", series_id=7, season=7, episodes=PART1)
        self.fake.seed_download("e09hash", series_id=7, season=7, episodes=[9])

    def delete(self, seasons=(7,), eps=tuple(PART1)):
        return run(confirm.delete_any("t:sonarr:7", REASON, list(seasons), None, list(eps) if eps else None))

    def test_deletes_only_part_one_and_keeps_the_season(self):
        out = self.delete()
        self.assertEqual(out["status"], "done")
        self.assertEqual(self.fake.on_disk(7), PART2)
        self.assertEqual(self.fake.monitored(7), PART2)            # part 1 unmonitored, so not fetched again
        show = self.fake.show(7)
        self.assertTrue(show["seasons"][0]["monitored"])            # the season stays monitored
        self.assertEqual(show["statistics"]["sizeOnDisk"], 8 * GB)
        self.assertEqual(self.fake.torrent_hashes(), {"e09hash"})   # only the torrent wholly inside part 1
        self.assertEqual(len(self.fake.recycled), 8)
        row = self.log("deletions.json")[0]
        self.assertEqual((row["seasons"], row["episodes"]), ([7], PART1))
        self.assertEqual([f["path"] for f in row["files"]][:2],
                         ["/media/TV/Outlander/Season 07/Outlander - S07E01.mkv",
                          "/media/TV/Outlander/Season 07/Outlander - S07E02.mkv"])
        self.assertEqual(len(row["files"]), 8)
        self.assertAlmostEqual(row["size_gb"], 8.0)

    def test_needs_one_season(self):
        for seasons in ((7, 8), ()):
            with self.assertRaises(tools.ToolError):
                self.delete(seasons=seasons)
        self.assertEqual(self.fake.on_disk(7), list(range(1, 17)))

    def test_unknown_episode_is_refused(self):
        with self.assertRaises(tools.ToolError):
            self.delete(eps=(16, 17))
        self.assertEqual(self.fake.log, [])

    def test_episodes_with_no_files_are_refused(self):
        run(stack.delete_episode_files([f["id"] for f in run(stack.episode_files(7))]))
        self.fake.log.clear()
        with self.assertRaises(tools.ToolError):
            self.delete(eps=(9, 10))
        self.assertEqual(self.fake.log, [])

    def test_shared_file_is_refused(self):
        self.fake.seed_file(7, 7, [8, 9])                 # episode 9 lives in episode 8's file
        with self.assertRaises(tools.ToolError) as cm:
            self.delete()
        self.assertIn("9", str(cm.exception))
        self.assertEqual(self.fake.on_disk(7), list(range(1, 17)))
        self.assertEqual(self.fake.log, [])

    def test_movie_has_no_episodes(self):
        self.fake.seed_movie(7, "Part One", tmdb_id=1)
        with self.assertRaises(tools.ToolError):
            run(confirm.delete_any("t:radarr:7", REASON, None, None, [1]))
        self.assertIsNotNone(self.fake.movie(7))

    def test_undo_remonitors_only_those_episodes(self):
        self.delete()
        undo_id = self.log("deletions.json")[0]["id"]
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        self.fake.bin_path = str(bin_dir)
        res = {"restored": ["a"], "missing": [], "already_there": [], "refused": []}
        with patch.object(deletions, "_restore_files", return_value=res):
            out = run(deletions.undo(undo_id))
        self.assertEqual(out["status"], "restored")
        self.assertEqual(self.fake.monitored(7), list(range(1, 17)))
        self.assertEqual(self.fake.commands[-1], ("sonarr", "RescanSeries", {"seriesId": 7}))

    def test_deleted_lists_the_episodes(self):
        self.delete()
        out = run(deletions.history())
        self.assertEqual(out["deletes"][0]["episodes"], PART1)


class HistoryDownloadIds(unittest.TestCase):
    def test_only_torrents_wholly_inside_the_deleted_set(self):
        recs = [{"eventType": "downloadFolderImported", "downloadId": "PACK", "episodeId": 1001,
                 "episode": {"seasonNumber": 7}},
                {"eventType": "downloadFolderImported", "downloadId": "PACK", "episodeId": 1009,
                 "episode": {"seasonNumber": 7}},
                {"eventType": "downloadFolderImported", "downloadId": "ONE", "episodeId": 1002,
                 "episode": {"seasonNumber": 7}}]
        got = stack.download_ids(recs, scope=Scope.parse([7], [1, 2]), episode_ids={1001, 1002})
        self.assertEqual(got, {"one"})   # the pack also holds episode 9, which is kept

    def test_http_adapter_reads_series_history(self):
        http = stack.HttpStack()
        rec = {"eventType": "grabbed", "downloadId": "ABC", "episodeId": 1, "episode": {"seasonNumber": 2}}
        with patch.object(http, "arr", AsyncMock(return_value=[rec])) as arr:
            self.assertEqual(run(http.history_download_ids("sonarr", series_id=7, scope=Scope.parse([2], None))), {"abc"})
            self.assertEqual(run(http.history_download_ids("sonarr", series_id=7, scope=Scope.parse([1], None))), set())
        self.assertEqual(arr.await_args.args[:3], ("sonarr", "GET", "history/series"))


if __name__ == "__main__":
    unittest.main()
