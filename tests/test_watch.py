"""Pure-function tests for download watch (and the health rules it uses). No running stack required."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from app.health import (
    STALL, GRACE,
    classify_download,
    cutoff_only,
    is_healthier,
    is_junk,
    quality_allowed,
    resolution_of,
)
from app.watch import missing_episodes


NOW = datetime(2026, 8, 27, 12, 0, tzinfo=timezone.utc)


class JunkAndQuality(unittest.TestCase):
    def test_junk_titles(self):
        self.assertTrue(is_junk("Movie.2024.CAM.mkv"))
        self.assertTrue(is_junk("Show.S01E01.TELESYNC.x264"))
        self.assertTrue(is_junk("Film.SCREENER.1080p"))
        self.assertFalse(is_junk("Movie.2024.1080p.WEB.H264"))
        self.assertFalse(is_junk("The.Script.2024.1080p"))  # SCR as a substring of Script? \bSCR\b no

    def test_resolution_from_arr_object(self):
        self.assertEqual(resolution_of({"quality": {"name": "HDTV-1080p", "resolution": 1080}}), 1080)
        self.assertEqual(resolution_of({"quality": {"name": "Bluray-2160p"}}), 2160)
        self.assertIsNone(resolution_of({}))

    def test_one_step_down_only(self):
        self.assertTrue(quality_allowed(2160, 2160))
        self.assertTrue(quality_allowed(2160, 1080))
        self.assertFalse(quality_allowed(2160, 720))
        self.assertTrue(quality_allowed(1080, 2160))
        self.assertTrue(quality_allowed(1080, 720))
        self.assertFalse(quality_allowed(1080, 480))
        self.assertTrue(quality_allowed(None, 720))
        self.assertFalse(quality_allowed(1080, None))

    def test_cutoff_only_rejections(self):
        self.assertTrue(cutoff_only(["Cutoff not met: WEBDL-1080p"]))
        self.assertFalse(cutoff_only(["Cutoff not met", "Wrong language"]))
        self.assertTrue(cutoff_only([]))


class Scoring(unittest.TestCase):
    def test_dead_needs_one_seeder(self):
        self.assertTrue(is_healthier(0, 1, True))
        self.assertTrue(is_healthier(10, 1, True))    # in error: its seeders do not help it
        self.assertFalse(is_healthier(0, 0, True))

    def test_nothing_to_replace_needs_three_seeders(self):
        self.assertTrue(is_healthier(0, 3, False))
        self.assertFalse(is_healthier(0, 2, False))

    def test_a_live_download_needs_three_even_when_two_is_double(self):
        self.assertFalse(is_healthier(1, 2, False))
        self.assertTrue(is_healthier(1, 3, False))

    def test_stalled_needs_double_seeders(self):
        self.assertTrue(is_healthier(5, 10, False))
        self.assertFalse(is_healthier(5, 9, False))


class Classify(unittest.TestCase):
    def test_paused_left_alone(self):
        self.assertEqual(classify_download(
            qbit_state="pausedDL", tracked_status="ok", tracked_state="downloadPaused",
            dlspeed=0, percent=10, added_at=NOW - timedelta(hours=3),
            last_progress_at=NOW - timedelta(hours=3), now=NOW,
        ), "paused")

    def test_qbit5_stopped_is_paused(self):
        self.assertEqual(classify_download(
            qbit_state="stoppedDL", tracked_status="ok", tracked_state="downloading",
            dlspeed=0, percent=10, added_at=NOW - timedelta(hours=3),
            last_progress_at=NOW - timedelta(hours=3), now=NOW,
        ), "paused")

    def test_queued_is_waiting_not_stalled(self):
        self.assertEqual(classify_download(
            qbit_state="queuedDL", tracked_status="ok", tracked_state="downloading",
            dlspeed=0, percent=0, added_at=NOW - timedelta(hours=3),
            last_progress_at=NOW - timedelta(hours=3), now=NOW,
        ), "waiting")

    def test_grace_on_new_torrent(self):
        self.assertEqual(classify_download(
            qbit_state="stalledDL", tracked_status="ok", tracked_state="downloading",
            dlspeed=0, percent=0, added_at=NOW - timedelta(minutes=10),
            last_progress_at=NOW - timedelta(minutes=10), now=NOW,
        ), "grace")
        self.assertEqual(GRACE, timedelta(minutes=30))

    def test_error_skips_grace(self):
        self.assertEqual(classify_download(
            qbit_state="error", tracked_status="error", tracked_state="downloadFailed",
            dlspeed=0, percent=0, added_at=NOW - timedelta(minutes=2),
            last_progress_at=NOW - timedelta(minutes=2), now=NOW,
        ), "error")

    def test_stall_after_forty_minutes(self):
        self.assertEqual(STALL, timedelta(minutes=40))
        self.assertEqual(classify_download(
            qbit_state="stalledDL", tracked_status="ok", tracked_state="downloading",
            dlspeed=0, percent=10, added_at=NOW - timedelta(hours=2),
            last_progress_at=NOW - timedelta(minutes=39), now=NOW,
        ), "progressing")
        self.assertEqual(classify_download(
            qbit_state="stalledDL", tracked_status="ok", tracked_state="downloading",
            dlspeed=0, percent=10, added_at=NOW - timedelta(hours=2),
            last_progress_at=NOW - timedelta(minutes=40), now=NOW,
        ), "stalled")

    def test_almost_done_stall(self):
        self.assertEqual(classify_download(
            qbit_state="stalledDL", tracked_status="ok", tracked_state="downloading",
            dlspeed=0, percent=85, added_at=NOW - timedelta(hours=2),
            last_progress_at=NOW - timedelta(minutes=40), now=NOW,
        ), "almost_done_stalled")

    def test_slow_but_moving_is_progressing(self):
        self.assertEqual(classify_download(
            qbit_state="downloading", tracked_status="ok", tracked_state="downloading",
            dlspeed=50_000, percent=10, added_at=NOW - timedelta(hours=2),
            last_progress_at=NOW - timedelta(hours=1), now=NOW,
        ), "progressing")


class Episodes(unittest.TestCase):
    def test_missing_skips_future_and_owned(self):
        eps = [
            {"id": 1, "seasonNumber": 1, "episodeNumber": 1, "monitored": True, "hasFile": True,
             "airDateUtc": "2020-01-01T00:00:00Z"},
            {"id": 2, "seasonNumber": 1, "episodeNumber": 2, "monitored": True, "hasFile": False,
             "airDateUtc": "2020-01-08T00:00:00Z"},
            {"id": 3, "seasonNumber": 1, "episodeNumber": 3, "monitored": True, "hasFile": False,
             "airDateUtc": "2099-01-01T00:00:00Z"},
        ]
        got = missing_episodes(eps, seasons=[1], queued_ids=set(), now=NOW)
        self.assertEqual([e["id"] for e in got], [2])
        self.assertEqual(missing_episodes(eps, seasons=[1], queued_ids={2}, now=NOW), [])


if __name__ == "__main__":
    unittest.main()
