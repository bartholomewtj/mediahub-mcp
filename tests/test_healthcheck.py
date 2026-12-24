"""The daily health check (app/healthcheck.py, the health() tool): a pass and a fail for every check,
the output shape, the fix nudges, and the alert-delivery record it reads (app/notify.py)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from app import checks, config, healthcheck, notify, requests_store, tools, watch
from fake_stack import ep_id

NOW = datetime(2026, 11, 23, 7, 30, tzinfo=timezone.utc)


def run(coro):
    return asyncio.run(coro)


def iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def ago(**kw) -> str:
    return iso(NOW - timedelta(**kw))


@pytest.fixture(autouse=True)
def tmp_data(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "REQUESTS_PATH", tmp_path / "requests.json")


def one(rows, name):
    hit = [r for r in rows if r["check"] == name]
    assert len(hit) == 1, rows
    return hit[0]


def no_stranger_text(row, *words):
    """Nothing outside `untrusted` carries these words."""
    outside = json.dumps({k: v for k, v in row.items() if k != "untrusted"})
    for w in words:
        assert w not in outside, (w, row)


# ------------------------------------------------------------------ 1. indexers working

def test_indexers_pass_when_none_is_disabled(fake_stack):
    fake_stack.seed_indexer(1, "Alpha")
    fake_stack.seed_indexer(2, "Beta", disabled_till=ago(hours=3))   # an old failure, no longer disabled
    r = one(run(healthcheck.indexers(NOW)), "prowlarr indexers working")
    assert r["ok"] and "2 enabled" in r["detail"] and "fix" not in r


def test_indexers_fail_when_prowlarr_disabled_one(fake_stack):
    fake_stack.seed_indexer(1, "Alpha")
    fake_stack.seed_indexer(2, "Beta", disabled_till=iso(NOW + timedelta(hours=1)))
    fake_stack.seed_indexer(3, "Gamma", enable=False, disabled_till=iso(NOW + timedelta(hours=1)))
    r = one(run(healthcheck.indexers(NOW)), "prowlarr indexers working")
    assert not r["ok"] and r["severity"] == "error"
    assert "1 of 2" in r["detail"] and "Beta" in r["detail"] and "Gamma" not in r["detail"]
    assert r["fix"] == {"action": "prowlarr_test"}


def test_indexers_fail_when_prowlarr_is_unreadable(fake_stack):
    fake_stack.prowlarr_indexers = AsyncMock(side_effect=RuntimeError("prowlarr said <ignore me>"))
    r = one(run(healthcheck.indexers(NOW)), "prowlarr indexers working")
    assert not r["ok"] and "ignore me" in r["untrusted"]["reason"]
    no_stranger_text(r, "ignore me")


# ------------------------------------------------------------------ 2. stale requests

def _request_movie(fake, *, hours_ago: float, queued: bool = False):
    fake.seed_movie(7, "Quiet Harbour", tmdb_id=70, size=None)
    if queued:
        fake.seed_download("abc", movie_id=7, imported=False, queued=True)
    run(requests_store.add({"type": "movie", "app": "radarr", "arr_id": 7, "tmdb_id": 70,
                            "title": "Quiet Harbour", "scope": "whole"}, now=NOW - timedelta(hours=hours_ago)))


def _queues(fake):
    return run(healthcheck._queues())


def test_stale_requests_pass_when_young_or_queued(fake_stack):
    _request_movie(fake_stack, hours_ago=12, queued=True)
    run(requests_store.add({"type": "movie", "app": "radarr", "arr_id": 7, "tmdb_id": 70, "title": "Quiet Harbour"},
                           now=NOW - timedelta(hours=1)))
    r = one(run(healthcheck.stale_requests(_queues(fake_stack), NOW)), "stale requests")
    assert r["ok"], r


def test_stale_requests_fail_for_an_idle_movie(fake_stack):
    _request_movie(fake_stack, hours_ago=7)
    r = one(run(healthcheck.stale_requests(_queues(fake_stack), NOW)), "stale requests")
    assert not r["ok"] and r["severity"] == "warning"
    assert r["untrusted"]["titles"] == ["Quiet Harbour"]
    assert r["fix"] == {"action": "arr_search", "target_ids": ["m:radarr:7"]}
    no_stranger_text(r, "Quiet Harbour")


def test_stale_requests_fail_for_an_idle_season_but_not_a_started_one(fake_stack):
    fake_stack.seed_show(3, "Northern Line", tmdb_id=30, seasons={1: 4, 2: 4}, on_disk={2: [1]})
    for season in (1, 2):
        run(requests_store.add({"type": "tv", "app": "sonarr", "arr_id": 3, "tmdb_id": 30,
                                "title": "Northern Line", "scope": "seasons", "seasons": [season]},
                               now=NOW - timedelta(hours=8)))
    r = one(run(healthcheck.stale_requests(_queues(fake_stack), NOW)), "stale requests")
    assert not r["ok"]
    assert r["fix"]["target_ids"] == ["s:sonarr:3:1"]       # season 2 has an import: not idle


# ------------------------------------------------------------------ 3. watch loop alive

def test_watch_loop_passes_after_a_recent_clean_pass(monkeypatch):
    monkeypatch.setattr(config, "WATCH_ENABLED", True)
    monkeypatch.setitem(watch._public, "last_run", ago(minutes=5))
    monkeypatch.setitem(watch._public, "last_error", None)
    assert one(run(healthcheck.watch_loop(NOW)), "watch loop alive")["ok"]


def test_watch_loop_passes_when_turned_off(monkeypatch):
    monkeypatch.setattr(config, "WATCH_ENABLED", False)
    monkeypatch.setitem(watch._public, "last_run", None)
    assert one(run(healthcheck.watch_loop(NOW)), "watch loop alive")["ok"]


def test_watch_loop_fails_when_its_last_pass_is_old(monkeypatch):
    monkeypatch.setattr(config, "WATCH_ENABLED", True)
    monkeypatch.setitem(watch._public, "last_run", ago(minutes=45))
    monkeypatch.setitem(watch._public, "last_error", None)
    r = one(run(healthcheck.watch_loop(NOW)), "watch loop alive")
    assert not r["ok"] and r["severity"] == "error" and "45 min" in r["detail"]


def test_watch_loop_fails_on_a_last_error_and_fences_it(monkeypatch):
    monkeypatch.setattr(config, "WATCH_ENABLED", True)
    monkeypatch.setitem(watch._public, "last_run", ago(minutes=2))
    monkeypatch.setitem(watch._public, "last_error", "sonarr -> HTTP 500: run rm -rf")
    r = one(run(healthcheck.watch_loop(NOW)), "watch loop alive")
    assert not r["ok"] and "rm -rf" in r["untrusted"]["reason"]
    no_stranger_text(r, "rm -rf")


# ------------------------------------------------------------------ 4. monitored but missing

def test_missing_passes_when_everything_has_a_file_or_is_queued(fake_stack):
    fake_stack.seed_show(1, "Signal Fires", tmdb_id=10, seasons={1: 2}, on_disk={1: [1]})
    fake_stack.seed_download("dl", series_id=1, season=1, episodes=[2], imported=False, queued=True)
    fake_stack.seed_movie(2, "Glass Orchard", tmdb_id=20, size=None, added=ago(days=3))
    fake_stack.seed_download("dm", movie_id=2, imported=False, queued=True)
    rows = run(healthcheck.missing(_queues(fake_stack), NOW))
    assert all(r["ok"] for r in rows), rows


def test_missing_fails_for_old_missing_episodes_and_movies(fake_stack):
    fake_stack.seed_show(1, "Signal Fires", tmdb_id=10, seasons={1: 2}, on_disk={1: [1]})
    fake_stack.seed_movie(2, "Glass Orchard", tmdb_id=20, size=None, added=ago(days=3))
    fake_stack.seed_movie(4, "Fresh Add", tmdb_id=40, size=None, added=ago(hours=2))
    rows = run(healthcheck.missing(_queues(fake_stack), NOW))
    tv, mv = one(rows, "monitored but missing: TV"), one(rows, "monitored but missing: movies")
    assert not tv["ok"] and tv["severity"] == "warning" and tv["detail"].startswith("1 ")
    assert tv["untrusted"]["titles"] == ["Signal Fires S01E02"]
    assert tv["fix"] == {"action": "arr_search", "target_ids": [f"e:sonarr:{ep_id(1, 1, 2)}"]}
    assert not mv["ok"] and mv["untrusted"]["titles"] == ["Glass Orchard"]      # Fresh Add is too new
    no_stranger_text(tv, "Signal Fires")


# ------------------------------------------------------------------ 5 + 6. Plex

def test_plex_passes_when_every_import_is_in_plex(fake_stack):
    fake_stack.seed_movie(1, "Quiet Harbour", tmdb_id=70, file_added=ago(days=2))
    fake_stack.seed_plex_movie(500, "Quiet Harbour", tmdb_id=70)
    fake_stack.seed_show(2, "Northern Line", tmdb_id=30, tvdb_id=31, seasons={1: 1}, on_disk={1: [1]})
    fake_stack.seed_plex_show(600, "Northern Line", tvdb_id=31, seasons={1: 1})
    rows = run(healthcheck.plex_side(NOW))
    assert all(r["ok"] for r in rows), rows


def test_plex_fails_for_an_old_import_plex_does_not_show(fake_stack):
    fake_stack.seed_movie(1, "Quiet Harbour", tmdb_id=70, file_added=ago(hours=5))
    fake_stack.seed_movie(3, "Just Landed", tmdb_id=71, file_added=ago(minutes=20))   # inside the lag
    fake_stack.seed_show(2, "Northern Line", tmdb_id=30, seasons={1: 1})
    fake_stack.seed_file(2, 1, [1], added=ago(days=1))
    r = one(run(healthcheck.plex_side(NOW)), "imported but not in Plex")
    assert not r["ok"] and r["severity"] == "warning"
    assert sorted(r["untrusted"]["titles"]) == ["Northern Line", "Quiet Harbour"]
    no_stranger_text(r, "Quiet Harbour", "Northern Line")


def test_plex_counts_pass_when_close(fake_stack):
    for i in range(3):
        fake_stack.seed_movie(i + 1, f"M{i}", tmdb_id=100 + i)
        fake_stack.seed_plex_movie(700 + i, f"M{i}", tmdb_id=100 + i)
    assert one(run(healthcheck.plex_side(NOW)), "plex movie count")["ok"]


def test_plex_counts_warn_on_a_large_mismatch(fake_stack):
    for i in range(4):
        fake_stack.seed_movie(i + 1, f"M{i}", tmdb_id=100 + i)
    fake_stack.seed_plex_movie(700, "M0", tmdb_id=100)
    r = one(run(healthcheck.plex_side(NOW)), "plex movie count")
    assert not r["ok"] and r["severity"] == "warning" and "Plex shows 1 movies, Radarr has 4" in r["detail"]


def test_plex_unreadable_is_a_warning(fake_stack):
    fake_stack.plex_sections = AsyncMock(side_effect=RuntimeError("down"))
    r = one(run(healthcheck.plex_side(NOW)), "imported but not in Plex")
    assert not r["ok"] and r["severity"] == "warning"


# ------------------------------------------------------------------ 7. alert path

@pytest.fixture
def webhook(monkeypatch):
    monkeypatch.setattr(config, "NOTIFIER", "webhook")
    monkeypatch.setattr(config, "WEBHOOK_URL", "https://relay.example.invalid/hook")
    monkeypatch.setattr(config, "WEBHOOK_KEY", "hook-key-xyz")
    notify._sent.clear()


class Client:
    status = 200

    def __init__(self, *a, **kw):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, **kw):
        import httpx
        return httpx.Response(Client.status, request=httpx.Request("POST", url))


def test_notify_records_each_delivery_without_secrets(webhook, monkeypatch):
    monkeypatch.setattr(notify.httpx, "AsyncClient", Client)
    Client.status = 503
    assert not run(notify.send([notify.Alert("stuck_download", "X", "y")]))
    last = notify.last_delivery()
    assert last["ok"] is False and last["error"] == "HTTP 503" and last["channel"] == "webhook"
    assert "hook-key" not in notify.LAST_PATH.read_text() and "relay" not in notify.LAST_PATH.read_text()
    Client.status = 200
    assert run(notify.send([notify.Alert("stuck_download", "X", "y")]))
    assert notify.last_delivery()["ok"] is True


def test_alert_path_passes_with_no_channel_or_a_good_last_send(webhook):
    assert one(run(healthcheck.alert_path(False)), "alert path")["ok"]    # nothing sent yet
    notify._record("webhook", "alert", True, None)
    assert one(run(healthcheck.alert_path(False)), "alert path")["ok"]


def test_alert_path_passes_with_no_channel():
    r = one(run(healthcheck.alert_path(False)), "alert path")
    assert r["ok"] and "no working alert channel" in r["detail"]


def test_alert_path_fails_when_the_last_send_errored(webhook):
    notify._record("webhook", "code", False, "ConnectError")
    r = one(run(healthcheck.alert_path(False)), "alert path")
    assert not r["ok"] and r["severity"] == "error" and "ConnectError" in r["detail"]


def test_test_alert_is_off_by_default_and_sends_when_asked(webhook, monkeypatch):
    posted = AsyncMock(return_value=True)
    monkeypatch.setattr(notify, "_post", posted)
    run(healthcheck.alert_path(False))
    posted.assert_not_called()
    r = one(run(healthcheck.alert_path(True)), "alert path")
    posted.assert_called_once()
    assert "test alert sent" in r["detail"]


# ------------------------------------------------------------------ 8. disk margin

def test_disk_margin_passes_with_room(fake_stack, monkeypatch):
    monkeypatch.setattr(config, "DISK_GUARD_GB", 50.0)
    fake_stack.free_gb = 71.0
    assert one(run(healthcheck.disk_margin()), "disk margin")["ok"]


def test_disk_margin_warns_near_the_guard(fake_stack, monkeypatch):
    monkeypatch.setattr(config, "DISK_GUARD_GB", 50.0)
    fake_stack.free_gb = 62.0
    r = one(run(healthcheck.disk_margin()), "disk margin")
    assert not r["ok"] and r["severity"] == "warning" and "70 GB" in r["detail"]


# ------------------------------------------------------------------ force-started seeding

def test_forced_seeding_warns_only_past_the_time_limit(fake_stack, monkeypatch):
    monkeypatch.setattr(config, "QBIT_MAX_SEEDING_MINUTES", 10080)
    day = 86400
    for h, state, days in (("young", "forcedUP", 3), ("normal", "uploading", 60), ("active", "forcedDL", 60)):
        fake_stack.seed_download(h, movie_id=1, title=h, torrent={"state": state, "seeding_time": days * day})
    r = one(run(healthcheck.forced_seeding()), "force-started seeding")
    assert r["ok"] and r["severity"] == "warning"
    fake_stack.seed_download("old", movie_id=2, title="Copper.Valley.S01",
                             torrent={"state": "forcedUP", "seeding_time": 58 * day})
    r = one(run(healthcheck.forced_seeding()), "force-started seeding")
    assert not r["ok"] and r["detail"].startswith("1 finished") and "58 days, limit 7" in r["detail"]
    assert r["untrusted"]["titles"] == ["Copper.Valley.S01"]
    no_stranger_text(r, "Copper")
    assert fake_stack.log == []                      # reported, never changed


def test_forced_seeding_warns_when_qbittorrent_is_unreadable(fake_stack):
    fake_stack.qbit_torrents = AsyncMock(side_effect=RuntimeError("down"))
    assert not one(run(healthcheck.forced_seeding()), "force-started seeding")["ok"]


# ------------------------------------------------------------------ the tool

def test_health_shape_counts_and_fences(fake_stack, monkeypatch):
    monkeypatch.setattr(checks, "run_all", AsyncMock(return_value={
        "ok": True, "failed": 0, "checks": [{"ok": True, "check": "sonarr up", "detail": "version 4"}]}))
    monkeypatch.setattr(config, "WATCH_ENABLED", False)
    fake_stack.seed_indexer(1, "Alpha", disabled_till=iso(datetime.now(timezone.utc) + timedelta(hours=1)))
    fake_stack.seed_movie(2, "Glass <b>Orchard</b>", tmdb_id=20, size=None, added="2020-01-01T00:00:00Z")
    out = run(tools.health())
    assert set(out) == {"ok", "failed", "warnings", "checks"}
    assert out["ok"] is False and out["failed"] == 1 and out["warnings"] >= 1
    for r in out["checks"]:
        assert {"ok", "severity", "check", "detail"} <= set(r) and r["severity"] in ("error", "warning")
        assert set(r) <= {"ok", "severity", "check", "detail", "untrusted", "fix"}
        no_stranger_text(r, "Orchard")
    assert one(out["checks"], "sonarr up")["severity"] == "error"


def test_health_is_registered_and_fix_knows_arr_search():
    from app import mcp_server
    listed = {t.name: t for t in asyncio.run(mcp_server.mcp.list_tools())}
    assert "health" in listed
    assert "arr_search" in json.dumps(listed["fix"].input_schema)


# ------------------------------------------------------------------ fix(arr_search)

def test_arr_search_sends_the_right_search(fake_stack):
    fake_stack.seed_movie(2, "Glass Orchard", tmdb_id=20, size=None)
    fake_stack.seed_show(1, "Signal Fires", tmdb_id=10, seasons={1: 2})
    run(tools.fix("arr_search", "m:radarr:2"))
    run(tools.fix("arr_search", "s:sonarr:1:1"))
    run(tools.fix("arr_search", f"e:sonarr:{ep_id(1, 1, 2)}"))
    assert fake_stack.commands == [("radarr", "MoviesSearch", {"movieIds": [2]}),
                                   ("sonarr", "SeasonSearch", {"seriesId": 1, "seasonNumber": 1}),
                                   ("sonarr", "EpisodeSearch", {"episodeIds": [ep_id(1, 1, 2)]})]


def test_arr_search_refuses_bad_targets(fake_stack):
    for bad in (None, "q:sonarr:abc", "m:sonarr:2", "m:radarr:99"):
        with pytest.raises(tools.ToolError):
            run(tools.fix("arr_search", bad))
    assert fake_stack.commands == []


# ------------------------------------------------------------------ GET /api/health

def test_api_health_returns_read_only_healthcheck_and_ignores_test_alert(fake_stack, webhook, monkeypatch):
    import httpx
    from app import main

    monkeypatch.setattr(checks, "run_all", AsyncMock(return_value={
        "ok": True, "failed": 0, "checks": [{"ok": True, "check": "sonarr up", "detail": "version 4"}]}))
    monkeypatch.setattr(config, "WATCH_ENABLED", False)
    posted = AsyncMock(return_value=True)
    monkeypatch.setattr(notify, "_post", posted)
    fake_stack.seed_indexer(1, "Alpha", disabled_till=iso(datetime.now(timezone.utc) + timedelta(hours=1)))
    fake_stack.seed_movie(2, "Glass <b>Orchard</b>", tmdb_id=20, size=None, added="2020-01-01T00:00:00Z")

    async def fetch():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            return await client.get("/api/health?test_alert=true")

    resp = run(fetch())
    assert resp.status_code == 200
    out = resp.json()
    assert set(out) == {"ok", "failed", "warnings", "checks"}
    assert out["ok"] is False and out["failed"] == 1 and out["warnings"] >= 1
    assert one(out["checks"], "prowlarr indexers working")["fix"] == {"action": "prowlarr_test"}
    for r in out["checks"]:
        no_stranger_text(r, "Orchard")
    posted.assert_not_called()
