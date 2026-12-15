"""The weekly Plex audit (app/ghosts.py): shows Plex lists without files behind them."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app import config, ghosts, notify, requests_store, watch

NOW = datetime(2026, 12, 6, 10, 30, tzinfo=timezone.utc)      # a Sunday
WEEK_LATER = NOW + timedelta(days=7)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REQUESTS_PATH", tmp_path / "requests.json")
    monkeypatch.setattr(config, "DISK_GUARD_GB", 50.0)
    monkeypatch.setattr(config, "CLOUD_SENTINEL", "")
    sent: list = []
    monkeypatch.setattr(notify, "send", AsyncMock(side_effect=lambda alerts, status=None: sent.append(alerts) or True))
    return sent


def show(fake, sid, title, *, files=0, plex=True, **kw):
    """A show in Sonarr (with `files` episodes on disk) and, with plex, in Plex under the same tvdb id."""
    fake.seed_show(sid, title, tmdb_id=sid * 10, tvdb_id=sid * 10 + 1, seasons={1: 4},
                   on_disk={1: range(1, files + 1)}, **kw)
    if plex:
        fake.seed_plex_show(sid, title, tvdb_id=sid * 10 + 1, seasons={1: 4})


def plex_titles(fake):
    return [i["title"] for i in fake._plex_items["1"]]


def count(fake, name):
    return sum(1 for e in fake.log if e[0] == name)


class TestHealthyAndWanted:
    def test_healthy_library_is_scanned_and_stays_silent(self, fake_stack, isolated):
        show(fake_stack, 1, "Alpha", files=4)
        report = run(ghosts.audit(NOW))
        assert report["ghosts"] == 0 and report["still_listed"] == []
        assert fake_stack.plex_scans == ["1"] and count(fake_stack, "plex_empty_trash") == 1
        assert ("sonarr", "RescanSeries", {}) in fake_stack.commands
        assert isolated == []                               # an empty week sends nothing
        assert ghosts.load_state()["status"] == "ok"

    def test_wanted_show_is_searched_and_leaves_plex_until_it_downloads(self, fake_stack, isolated):
        show(fake_stack, 1, "Alpha", files=4)
        show(fake_stack, 2, "Beta", files=0)                # monitored, aired, no files: lost
        fake_stack.plex_mark_missing(2)
        report = run(ghosts.audit(NOW))
        assert report["searched"] == ["Beta"]
        assert ("sonarr", "SeriesSearch", {"seriesId": 2}) in fake_stack.commands
        assert plex_titles(fake_stack) == ["Alpha"] and report["still_listed"] == []
        assert fake_stack.show(2) is not None               # Sonarr keeps it: it is wanted
        assert "Beta" in isolated[0][0].detail

    def test_search_held_back_below_the_disk_guard(self, fake_stack):
        fake_stack.free_gb = 10.0
        show(fake_stack, 1, "Alpha", files=4)
        show(fake_stack, 2, "Beta", files=0)
        report = run(ghosts.audit(NOW))
        assert report["searched"] == [] and report["wanted_waiting"] == ["Beta"]
        assert not any(c[1] == "SeriesSearch" for c in fake_stack.commands)

    def test_at_most_three_searches(self, fake_stack):
        show(fake_stack, 1, "Alpha", files=4)
        for i in range(2, 7):
            show(fake_stack, i, f"Wanted {i}", files=0)
        report = run(ghosts.audit(NOW))
        assert len(report["searched"]) == 3 and len(report["wanted_waiting"]) == 2


class TestEmptyShows:
    def make(self, fake):
        show(fake, 1, "Alpha", files=4)
        show(fake, 2, "Gone", files=0, monitored=False, season_monitored=False)
        fake.plex_mark_missing(2)

    def test_first_sighting_only_notes_it(self, fake_stack, isolated):
        self.make(fake_stack)
        report = run(ghosts.audit(NOW))
        assert report["noted_empty"] == ["Gone"] and report["removed"] == []
        assert fake_stack.show(2) is not None
        assert plex_titles(fake_stack) == ["Alpha"]          # already gone from Plex: that part is not deferred
        assert "next audit" in isolated[0][0].detail

    def test_removed_from_sonarr_a_week_later_without_touching_files(self, fake_stack, isolated):
        self.make(fake_stack)
        run(ghosts.audit(NOW))
        report = run(ghosts.audit(WEEK_LATER))
        assert report["removed"] == ["Gone"] and fake_stack.show(2) is None
        assert ("delete_series", 2, "keep_files") in fake_stack.log
        assert fake_stack.recycled == []
        assert "can be requested again" in isolated[1][0].detail
        assert ghosts.load_state()["empty"] == {}

    def test_not_removed_two_days_after_the_first_sighting(self, fake_stack):
        self.make(fake_stack)
        run(ghosts.audit(NOW))
        report = run(ghosts.audit(NOW + timedelta(days=2)))
        assert report["removed"] == [] and fake_stack.show(2) is not None
        assert ghosts.load_state()["empty"]["2"]["first_seen"] == NOW.isoformat()

    def test_a_show_that_got_files_back_loses_its_strike(self, fake_stack):
        self.make(fake_stack)
        run(ghosts.audit(NOW))
        fake_stack.seed_file(2, 1, [1, 2, 3, 4])
        report = run(ghosts.audit(WEEK_LATER))
        assert report["ghosts"] == 0 and fake_stack.show(2) is not None
        assert ghosts.load_state()["empty"] == {}

    def test_not_removed_if_files_appear_between_the_read_and_the_delete(self, fake_stack):
        self.make(fake_stack)
        run(ghosts.audit(NOW))
        real = fake_stack.get_series

        async def late(series_id):
            fake_stack.seed_file(2, 1, [1])                  # an import lands right now
            return await real(series_id)
        fake_stack.get_series = late
        report = run(ghosts.audit(WEEK_LATER))
        assert report["removed"] == [] and fake_stack.show(2) is not None


class TestLeftAlone:
    def test_downloading_and_requested_ghosts_are_not_touched(self, fake_stack):
        show(fake_stack, 1, "Alpha", files=4)
        show(fake_stack, 2, "Coming", files=0, monitored=False, season_monitored=False)
        show(fake_stack, 3, "Asked", files=0, monitored=False, season_monitored=False)
        fake_stack.seed_download("AAAA", series_id=2, season=1, episodes=[1], imported=False, queued=True)
        run(requests_store.add({"type": "tv", "app": "sonarr", "arr_id": 3, "title": "Asked"}, NOW))
        report = run(ghosts.audit(NOW))
        assert report["downloading"] == ["Coming"] and report["requested"] == ["Asked"]
        assert report["noted_empty"] == [] and report["searched"] == []
        assert ghosts.load_state()["empty"] == {}

    def test_plex_only_shows_sonarr_does_not_know_are_not_judged(self, fake_stack):
        show(fake_stack, 1, "Alpha", files=4)
        fake_stack.seed_plex_show(50, "Home Video", seasons={1: 2})      # no guids, not in Sonarr
        report = run(ghosts.audit(NOW))
        assert report["ghosts"] == 0 and "Home Video" in plex_titles(fake_stack)

    def test_unknown_file_count_is_not_zero(self):
        assert ghosts.file_count({"statistics": {}}) is None
        assert ghosts.file_count({}) is None
        assert ghosts.file_count({"statistics": {"episodeFileCount": 0}}) == 0


class TestGuards:
    def test_media_mount_down_touches_nothing(self, fake_stack, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "CLOUD_SENTINEL", str(tmp_path / "not-mounted"))
        show(fake_stack, 1, "Alpha", files=0)
        report = run(ghosts.audit(NOW))
        assert "mount" in report["aborted"]
        assert fake_stack.commands == [] and fake_stack.plex_scans == []
        assert ghosts.load_state()["retry"] is True

    def test_a_disk_problem_is_not_cleaned_up(self, fake_stack, isolated):
        for i in range(1, 13):
            show(fake_stack, i, f"Show {i}", files=0)
        report = run(ghosts.audit(NOW))
        assert "missing disk" in report["aborted"]
        assert fake_stack.plex_scans == [] and not any(c[1] == "SeriesSearch" for c in fake_stack.commands)
        assert "stopped" in isolated[0][0].detail          # a guard stop is alerted at once
        assert ghosts.load_state()["retry"] is False

    def test_a_third_of_the_files_vanishing_stops_it(self, fake_stack):
        for i in range(1, 7):
            show(fake_stack, i, f"Show {i}", files=4)
        run(ghosts.audit(NOW))
        for i in range(1, 5):
            fake_stack._files = {f: v for f, v in fake_stack._files.items() if v["seriesId"] != i}
            for e in fake_stack._episodes.values():
                if e["seriesId"] == i:
                    e["episodeFileId"] = 0
        report = run(ghosts.audit(WEEK_LATER))
        assert "fell" in report["aborted"] and fake_stack.show(1) is not None

    def test_failed_rescan_stops_before_any_change(self, fake_stack):
        show(fake_stack, 1, "Alpha", files=0, monitored=False, season_monitored=False)
        fake_stack.command_states["sonarr"] = "failed"
        report = run(ghosts.audit(NOW))
        assert "rescan" in report["aborted"] and fake_stack.plex_scans == []

    def test_rescan_that_never_finishes_stops(self, fake_stack):
        show(fake_stack, 1, "Alpha", files=4)
        fake_stack.command_states["sonarr"] = "started"
        assert "too long" in run(ghosts.audit(NOW))["aborted"]

    def test_no_tv_library_in_plex(self, fake_stack):
        fake_stack._plex_sections = [{"key": "2", "type": "movie", "title": "Movies"}]
        assert "no TV library" in run(ghosts.audit(NOW))["aborted"]

    def test_plex_down_is_a_passing_stop_that_is_retried(self, fake_stack, monkeypatch):
        async def boom():
            raise RuntimeError("secret text from the server")
        monkeypatch.setattr(fake_stack, "plex_sections", boom)
        report = run(ghosts.audit(NOW))
        assert "RuntimeError" in report["aborted"] and "secret" not in report["aborted"]
        assert not ghosts.retry_due(NOW + timedelta(hours=1))
        assert ghosts.retry_due(NOW + timedelta(hours=3))

    def test_a_scan_that_never_settles_leaves_the_trash_alone(self, fake_stack):
        show(fake_stack, 1, "Alpha", files=4)
        fake_stack.plex_scanning_polls = 10 ** 6
        report = run(ghosts.audit(NOW))
        assert report["plex_cleaned"] == [] and count(fake_stack, "plex_empty_trash") == 0

    def test_mount_lost_during_the_scan_leaves_the_trash_alone(self, fake_stack, monkeypatch):
        show(fake_stack, 1, "Alpha", files=4)
        calls = iter([True, False])                         # up at the start, gone before the trash is emptied
        monkeypatch.setattr(watch, "cloud_mount_ready", lambda: next(calls, False))
        report = run(ghosts.audit(NOW))
        assert report["plex_cleaned"] == [] and count(fake_stack, "plex_empty_trash") == 0

    def test_ghost_plex_cannot_remove_is_reported(self, fake_stack, isolated):
        show(fake_stack, 1, "Alpha", files=4)
        show(fake_stack, 2, "Stuck", files=0)               # Plex does not drop it (not marked missing)
        report = run(ghosts.audit(NOW))
        assert report["still_listed"] == ["Stuck"]
        assert "still listed" in isolated[0][0].detail


class TestSchedule:
    def sunday(self, hour, minute):
        return datetime(2026, 12, 6, hour, minute).astimezone()

    def test_spawned_once_on_sunday_after_the_time(self, monkeypatch):
        monkeypatch.setattr(config, "PLEX_AUDIT", "SUN 10:30")
        spawned = []
        monkeypatch.setattr(ghosts, "spawn", lambda now=None: spawned.append(now))
        state: dict = {}
        run(watch._weekly(state, self.sunday(10, 0)))
        assert spawned == []
        run(watch._weekly(state, self.sunday(10, 31)))
        assert len(spawned) == 1
        run(watch._weekly(state, self.sunday(12, 0)))       # same day again: nothing
        assert len(spawned) == 1

    def test_off_never_runs(self, monkeypatch):
        spawned = []
        monkeypatch.setattr(ghosts, "spawn", lambda now=None: spawned.append(now))
        run(watch._weekly({}, self.sunday(11, 0)))
        assert spawned == []

    def test_spawn_runs_one_audit_at_a_time(self, fake_stack):
        show(fake_stack, 1, "Alpha", files=4)

        async def go():
            first = ghosts.spawn(NOW)
            second = ghosts.spawn(NOW)
            await ghosts._task
            return first, second
        assert run(go()) == (True, False)
        assert ghosts.load_state()["status"] == "ok"
