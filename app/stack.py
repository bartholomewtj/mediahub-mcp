"""The stack seam: every read and write against Sonarr/Radarr/Prowlarr/qBittorrent/Plex.

Callers write `stack.get_series(5)`, `stack.queue("sonarr")` and so on. Those names are not
module functions: they resolve, at call time, to the methods of the current adapter. In
production that is `HttpStack` (thin async wrappers over the real APIs). Tests swap the whole
adapter with one call, `stack.using(FakeStack())` (tests/fake_stack.py, an in-memory
implementation), instead of patching functions one by one.

services.py builds the read-only dashboard snapshot; this module does single, targeted reads
and every write (including the fix() actions). Nothing here decides anything — policy lives in
tools.py, watch.py and health.py. URLs, API keys, queue paging and the qBittorrent login come
from clients.py. `StackError`, `SEARCH_TIMEOUT` and the pure helper `plex_guids` are plain
module names and do not depend on the adapter.
"""

from __future__ import annotations

import asyncio
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from . import clients, config
from .scope import WHOLE, Scope

SEARCH_TIMEOUT = 90


class StackError(Exception):
    pass


class HttpStack:
    """The production adapter: each method is one call (or a short sequence) against the real
    Sonarr/Radarr/Prowlarr/qBittorrent/Plex APIs. Callers reach it through the module-level swap
    point below (`stack.get_series(...)`), never by holding an instance."""

    def __init__(self) -> None:
        self._history_cache: dict[str, tuple[float, dict[str, tuple[int, int]]]] = {}

    # --------------------------------------------------------------------------
    # *arr
    # --------------------------------------------------------------------------

    async def arr(self, app: str, method: str, path: str, *, params: dict | None = None,
                  json: Any = None, timeout: float | None = None) -> Any:
        """Sonarr or Radarr. 404 -> None; other HTTP errors -> StackError."""
        if app not in ("sonarr", "radarr"):
            raise StackError(f"unknown app {app}")
        if not clients.arr_creds(app)[1]:
            raise StackError(f"{app} has no API key")
        async with httpx.AsyncClient(timeout=timeout or config.TIMEOUT * 2, follow_redirects=True) as c:
            r = await c.request(method, clients.arr_url(app, path), headers=clients.arr_headers(app),
                                params=params, json=json)
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            detail = r.text[:300]
            raise StackError(f"{app} {method} {path} -> HTTP {r.status_code}: {detail}")
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError:
            return None

    async def lookup_movie_tmdb(self, tmdb_id: int) -> dict | None:
        data = await self.arr("radarr", "GET", "movie/lookup/tmdb", params={"tmdbId": tmdb_id})
        return data if isinstance(data, dict) and data.get("tmdbId") else None

    async def lookup(self, app: str, term: str) -> list[dict]:
        path = "movie/lookup" if app == "radarr" else "series/lookup"
        data = await self.arr(app, "GET", path, params={"term": term}, timeout=30)
        return data if isinstance(data, list) else []

    async def lookup_series_tmdb(self, tmdb_id: int) -> dict | None:
        hits = await self.lookup("sonarr", f"tmdb:{tmdb_id}")
        for h in hits:
            if h.get("tmdbId") == tmdb_id or len(hits) == 1:
                return h
        return None

    async def movies(self) -> list[dict]:
        return await self.arr("radarr", "GET", "movie", timeout=30) or []

    async def series_list(self) -> list[dict]:
        return await self.arr("sonarr", "GET", "series", timeout=30) or []

    async def get_movie(self, movie_id: int) -> dict | None:
        return await self.arr("radarr", "GET", f"movie/{movie_id}")

    async def get_series(self, series_id: int) -> dict | None:
        return await self.arr("sonarr", "GET", f"series/{series_id}")

    async def get_episode(self, episode_id: int) -> dict | None:
        return await self.arr("sonarr", "GET", f"episode/{episode_id}")

    async def episodes(self, series_id: int) -> list[dict]:
        return await self.arr("sonarr", "GET", "episode", params={"seriesId": series_id}, timeout=30) or []

    async def episode_files(self, series_id: int) -> list[dict]:
        return await self.arr("sonarr", "GET", "episodefile", params={"seriesId": series_id}, timeout=30) or []

    async def profile_id(self, app: str, name: str) -> int:
        profiles = await self.arr(app, "GET", "qualityprofile") or []
        for p in profiles:
            if p.get("name") == name:
                return int(p["id"])
        if profiles:
            return int(profiles[0]["id"])
        raise StackError(f"{app} has no quality profiles")

    async def root_folder(self, app: str) -> str:
        roots = await self.arr(app, "GET", "rootfolder") or []
        if not roots:
            raise StackError(f"{app} has no root folder")
        return roots[0]["path"]

    async def disk_free_gb(self, app: str = "sonarr") -> float | None:
        """Free space where media lands, from the root folder record (or LOCAL_DISK_PATH).

        Not /diskspace: inside Docker Desktop that also lists the VM's overlay
        filesystem, which has hundreds of GB free while C:\\Media is nearly full.
        When LOCAL_DISK_PATH is set (cloud overlay), measure the real local drive
        holding downloads and cache instead of the merged cloud mount's free space.
        """
        if config.LOCAL_DISK_PATH:
            local = Path(config.LOCAL_DISK_PATH)
            if local.exists():
                return round(shutil.disk_usage(local).free / 1e9, 1)
        roots = await self.arr(app, "GET", "rootfolder") or []
        free = [r.get("freeSpace") for r in roots if isinstance(r.get("freeSpace"), (int, float))]
        return round(min(free) / 1e9, 1) if free else None

    async def add_movie(self, lookup_obj: dict, *, profile: int, root: str, path: str | None = None,
                        search: bool = True) -> dict:
        body = {**lookup_obj, "qualityProfileId": profile, "rootFolderPath": root,
                "monitored": True, "minimumAvailability": "released",
                "addOptions": {"searchForMovie": search}}
        if path:
            body["path"] = path
        return await self.arr("radarr", "POST", "movie", json=body, timeout=60)

    async def add_series(self, lookup_obj: dict, *, seasons: list[int], profile: int, root: str,
                         path: str | None = None) -> dict:
        wanted = set(seasons)
        season_list = [{**s, "monitored": s.get("seasonNumber") in wanted}
                       for s in lookup_obj.get("seasons") or []]
        # monitor "skip" keeps the season flags sent here. "none" made Sonarr unmonitor the whole show
        # once its first refresh finished, so a new show's request never downloaded anything.
        body = {**lookup_obj, "seasons": season_list, "qualityProfileId": profile,
                "rootFolderPath": root, "monitored": True, "seasonFolder": True,
                "addOptions": {"monitor": "skip", "searchForMissingEpisodes": False,
                               "searchForCutoffUnmetEpisodes": False}}
        if path:
            body["path"] = path
        return await self.arr("sonarr", "POST", "series", json=body, timeout=60)

    async def put_series(self, series: dict) -> dict:
        return await self.arr("sonarr", "PUT", f"series/{series['id']}", json=series, timeout=60)

    async def monitor_episodes(self, episode_ids: list[int], monitored: bool = True) -> None:
        if episode_ids:
            await self.arr("sonarr", "PUT", "episode/monitor",
                           json={"episodeIds": episode_ids, "monitored": monitored})

    async def command(self, app: str, name: str, **body: Any) -> dict | None:
        return await self.arr(app, "POST", "command", json={"name": name, **body})

    async def command_status(self, app: str, command_id: int) -> str | None:
        """A Sonarr/Radarr command's status ("queued", "started", "completed", "failed", ...)."""
        row = await self.arr(app, "GET", f"command/{command_id}")
        return (row or {}).get("status")

    async def release_search(self, app: str, *, movie_id: int | None = None, episode_id: int | None = None,
                             series_id: int | None = None, season: int | None = None) -> list[dict]:
        params: dict[str, Any] = {}
        if movie_id:
            params["movieId"] = movie_id
        elif episode_id:
            params["episodeId"] = episode_id
        elif series_id is not None and season is not None:
            params["seriesId"] = series_id
            params["seasonNumber"] = season
        else:
            return []
        data = await self.arr(app, "GET", "release", params=params, timeout=SEARCH_TIMEOUT)
        return data if isinstance(data, list) else []

    async def grab(self, app: str, guid: str, indexer_id: int) -> None:
        await self.arr(app, "POST", "release", json={"guid": guid, "indexerId": indexer_id},
                       timeout=SEARCH_TIMEOUT)

    async def push_release(self, app: str, *, title: str, download_url: str, protocol: str,
                           indexer: str | None, publish_date: str | None) -> list[dict]:
        """Hand a Prowlarr result to Sonarr/Radarr; they parse, decide and grab if approved."""
        body = {"title": title, "downloadUrl": download_url, "protocol": protocol,
                "publishDate": publish_date or datetime.now(timezone.utc).isoformat()}
        if indexer:
            body["indexer"] = indexer
        data = await self.arr(app, "POST", "release/push", json=body, timeout=SEARCH_TIMEOUT)
        if isinstance(data, dict):
            return [data]
        return data if isinstance(data, list) else []

    async def queue(self, app: str) -> list[dict]:
        """Every queue record, with its series/episode (Sonarr) or movie (Radarr) attached."""
        extra = {"includeSeries": True, "includeEpisode": True} if app == "sonarr" else {"includeMovie": True}
        return await clients.queue_pages(
            lambda params: self.arr(app, "GET", "queue", params={**params, **extra}, timeout=30))

    async def sonarr_missing(self) -> list[dict]:
        """Sonarr's wanted/missing: monitored, aired episodes with no file, each with its series
        attached. Every page, at most QUEUE_MAX_PAGES of them."""
        return await clients.queue_pages(
            lambda params: self.arr("sonarr", "GET", "wanted/missing", timeout=30, params={
                "page": params["page"], "pageSize": params["pageSize"], "monitored": "true",
                "includeSeries": "true", "sortKey": "airDateUtc", "sortDirection": "descending"}))

    async def queue_remove_bulk(self, app: str, ids: list[int], *, blocklist: bool, search_again: bool) -> None:
        if not ids:
            return
        await self.arr(app, "DELETE", "queue/bulk", params={
            "removeFromClient": "true", "blocklist": str(blocklist).lower(),
            "skipRedownload": str(not search_again).lower()}, json={"ids": ids})

    async def indexer_track_record(self, app: str, days: int = 90) -> dict[str, tuple[int, int]]:
        """indexer name -> (imported, failed) for grabs in the last `days`. Cached 1h."""
        hit = self._history_cache.get(app)
        if hit and time.monotonic() - hit[0] < 3600:
            return hit[1]
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        recs = await self.arr(app, "GET", "history/since", params={"date": since}, timeout=60) or []
        by_dl: dict[str, set[str]] = {}
        grabs: list[dict] = []
        for r in recs:
            dl = r.get("downloadId")
            if dl:
                by_dl.setdefault(dl, set()).add(r.get("eventType") or "")
            if r.get("eventType") == "grabbed":
                grabs.append(r)
        seen: set[str] = set()
        counts: dict[str, list[int]] = {}
        for g in grabs:
            dl = g.get("downloadId")
            if not dl or dl in seen:
                continue
            seen.add(dl)
            events = by_dl.get(dl, set())
            name = ((g.get("data") or {}).get("indexer") or "?")
            c = counts.setdefault(name, [0, 0])
            if "downloadFolderImported" in events or "movieFileImported" in events:
                c[0] += 1
            elif "downloadFailed" in events:
                c[1] += 1
        out = {k: (v[0], v[1]) for k, v in counts.items()}
        self._history_cache[app] = (time.monotonic(), out)
        return out

    async def failed_downloads(self, app: str, title_id: int, days: int = 14) -> dict[str, str]:
        """Torrent hash (lower case) -> release name of the downloads that failed for a movie or series in
        the last `days`, and did not import since."""
        path, key = ("history/series", "seriesId") if app == "sonarr" else ("history/movie", "movieId")
        recs = await self.arr(app, "GET", path, params={key: title_id}, timeout=60) or []
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return failed_hashes(recs, since)

    async def delete_movie(self, movie_id: int) -> None:
        await self.arr("radarr", "DELETE", f"movie/{movie_id}",
                       params={"deleteFiles": "true", "addImportExclusion": "false"}, timeout=60)

    async def delete_series(self, series_id: int, *, delete_files: bool = True) -> None:
        await self.arr("sonarr", "DELETE", f"series/{series_id}",
                       params={"deleteFiles": "true" if delete_files else "false",
                               "addImportListExclusion": "false"}, timeout=60)

    async def delete_episode_files(self, file_ids: list[int]) -> None:
        for fid in file_ids:
            await self.arr("sonarr", "DELETE", f"episodefile/{fid}", timeout=60)

    async def _arr_run_command(self, client: httpx.AsyncClient, app: str, command: str) -> None:
        r = await client.post(clients.arr_url(app, "command"), headers=clients.arr_headers(app),
                              json={"name": command})
        r.raise_for_status()

    async def arr_queue_refresh(self, app: str) -> str:
        """Ask the *arr app to re-inspect its download client right now."""
        async with httpx.AsyncClient(timeout=config.TIMEOUT) as client:
            await self._arr_run_command(client, app, "RefreshMonitoredDownloads")
        return "Re-checking downloads — give it a few seconds, then refresh."

    async def refresh_all(self) -> str:
        """Kick everything that holds a cached answer, so the next poll is honest.

        Most of the dashboard is already live — disk space, the queue, playback and
        torrents are read fresh from each service on each dashboard poll. The exception is
        Sonarr and Radarr, which cache two things and only redo them on a timer:
        their health checks, and their picture of what the download client is doing.
        So those are the two we tell them to redo now.

        Nothing here changes or deletes anything — both commands are just "look
        again". The caller drops the status cache afterwards.
        """
        targets = [("Sonarr", "sonarr"), ("Radarr", "radarr")]
        commands = ("CheckHealth", "RefreshMonitoredDownloads")

        async with httpx.AsyncClient(timeout=config.TIMEOUT) as client:
            results = await asyncio.gather(
                *(
                    self._arr_run_command(client, app, command)
                    for _, app in targets
                    for command in commands
                ),
                return_exceptions=True,
            )

        # One result per (app, command) pair — an app counts as failed if either
        # of its two commands didn't land.
        failed = []
        for i, (name, _) in enumerate(targets):
            chunk = results[i * len(commands):(i + 1) * len(commands)]
            problem = next((r for r in chunk if isinstance(r, BaseException)), None)
            if problem is not None:
                failed.append(f"{name} ({clients.friendly_error(problem)})")

        if len(failed) == len(targets):
            return "Couldn't reach either app: " + ", ".join(failed)
        if failed:
            return f"Refreshing. Couldn't reach {failed[0]}."
        return "Refreshed. Disks and downloads are current; health results land in a few seconds."

    # --------------------------------------------------------------------------
    # Prowlarr
    # --------------------------------------------------------------------------

    async def prowlarr_search(self, query: str, *, categories: list[int], limit: int = 100) -> list[dict]:
        if not clients.arr_creds("prowlarr")[1]:
            raise StackError("prowlarr has no API key")
        params: list[tuple[str, Any]] = [("query", query), ("type", "search"), ("limit", limit)]
        params += [("categories", c) for c in categories]
        async with httpx.AsyncClient(timeout=SEARCH_TIMEOUT) as c:
            r = await c.get(clients.arr_url("prowlarr", "search"),
                            headers=clients.arr_headers("prowlarr"), params=params)
        if r.status_code >= 400:
            raise StackError(f"prowlarr search -> HTTP {r.status_code}")
        data = r.json()
        return data if isinstance(data, list) else []

    async def _prowlarr_get(self, path: str) -> Any:
        if not clients.arr_creds("prowlarr")[1]:
            raise StackError("prowlarr has no API key")
        async with httpx.AsyncClient(timeout=config.TIMEOUT * 2) as c:
            r = await c.get(clients.arr_url("prowlarr", path), headers=clients.arr_headers("prowlarr"))
        if r.status_code >= 400:
            raise StackError(f"prowlarr GET {path} -> HTTP {r.status_code}")
        return r.json()

    async def prowlarr_indexers(self) -> list[dict]:
        """Prowlarr's indexers (id, name, enable, ...)."""
        data = await self._prowlarr_get("indexer")
        return data if isinstance(data, list) else []

    async def prowlarr_indexer_status(self) -> list[dict]:
        """Prowlarr's failure records: one per indexer that is failing (indexerId, disabledTill,
        mostRecentFailure, initialFailure). An indexer with no record is healthy."""
        data = await self._prowlarr_get("indexerstatus")
        return data if isinstance(data, list) else []

    async def prowlarr_test_indexers(self) -> str:
        """Ask Prowlarr to test every indexer now, and say which ones answered.

        Read-only: this is the same check as the Test button in Prowlarr's own UI.
        It doesn't change settings or disable anything.
        """
        if not clients.arr_creds("prowlarr")[1]:
            return "No Prowlarr API key set — edit secrets.env."
        headers = clients.arr_headers("prowlarr")

        # Testing six indexers over the network is slow; well past the 8s default.
        async with httpx.AsyncClient(timeout=90) as client:
            try:
                r = await client.post(clients.arr_url("prowlarr", "indexer/testall"), headers=headers)
                r.raise_for_status()
                results = r.json() or []
            except httpx.HTTPStatusError:
                indexers = (await client.get(clients.arr_url("prowlarr", "indexer"), headers=headers)).json() or []
                enabled = [i for i in indexers if i.get("enable")]
                if not enabled:
                    return "No enabled indexers to test."
                r = await client.post(clients.arr_url("prowlarr", "indexer/test"), headers=headers, json=enabled)
                r.raise_for_status()
                results = r.json() or []

        if not results:
            return "Prowlarr has no indexers configured."

        failed = [str(i.get("id")) for i in results if not i.get("isValid")]
        if not failed:
            return (f"All {len(results)} indexers responded. Sonarr and Radarr clear their "
                    "own warning within about an hour of the indexer working again.")

        names = await self._prowlarr_indexer_names(failed)
        return f"{len(failed)} of {len(results)} indexers failed: {', '.join(names)}."

    async def _prowlarr_indexer_names(self, ids: list[str]) -> list[str]:
        """Turn indexer ids into names, so the message says "Example" not "9"."""
        try:
            async with httpx.AsyncClient(timeout=config.TIMEOUT) as client:
                r = await client.get(clients.arr_url("prowlarr", "indexer"), headers=clients.arr_headers("prowlarr"))
                r.raise_for_status()
                by_id = {str(i.get("id")): i.get("name") for i in r.json() or []}
            return [by_id.get(i) or f"#{i}" for i in ids]
        except Exception:
            return [f"#{i}" for i in ids]

    # --------------------------------------------------------------------------
    # qBittorrent
    # --------------------------------------------------------------------------

    async def qbit_torrents(self) -> list[dict]:
        """Raw torrents/info (keeps availability, num_seeds, progress, added_on).

        Generous timeout: qBittorrent answers slowly while it rechecks a big torrent.
        """
        async with clients.qbit_session(timeout=max(config.TIMEOUT, 25)) as c:
            r = await c.get(clients.qbit_url("torrents/info"))
            r.raise_for_status()
            data = r.json()
        return data if isinstance(data, list) else []

    async def qbit_trackers(self, torrent_hash: str) -> list[dict]:
        """A torrent's trackers with qBittorrent's view of each (url, status, msg). Unknown hash: []."""
        async with clients.qbit_session(timeout=config.TIMEOUT) as c:
            r = await c.get(clients.qbit_url("torrents/trackers"), params={"hash": torrent_hash})
            if r.status_code == 404:
                return []
            r.raise_for_status()
            data = r.json()
        return data if isinstance(data, list) else []

    async def qbit_connection(self) -> str | None:
        """qBittorrent's own connection status: "connected", "firewalled" or "disconnected"."""
        async with clients.qbit_session(timeout=config.TIMEOUT) as c:
            r = await c.get(clients.qbit_url("transfer/info"))
            r.raise_for_status()
            return (r.json() or {}).get("connection_status")

    async def qbit_delete(self, hashes: list[str], *, delete_files: bool) -> None:
        """Remove torrents. With delete_files, their files in /media/Downloads go too.

        Library files are separate hardlinks, so this never touches the library;
        it is how a delete actually frees space (the seeding copy shares blocks).
        """
        if not hashes:
            return
        async with clients.qbit_session(timeout=config.TIMEOUT * 2) as c:
            r = await c.post(clients.qbit_url("torrents/delete"),
                             data={"hashes": "|".join(hashes), "deleteFiles": str(delete_files).lower()},
                             headers=clients.qbit_referer())
            r.raise_for_status()

    async def _qbit_action(self, path: str, torrent_hash: str, done_message: str) -> str:
        async with clients.qbit_session(timeout=config.TIMEOUT) as c:
            r = await c.post(clients.qbit_url(f"torrents/{path}"), data={"hashes": torrent_hash},
                             headers=clients.qbit_referer())
            r.raise_for_status()
        return done_message

    async def qbit_recheck(self, torrent_hash: str) -> str:
        return await self._qbit_action("recheck", torrent_hash,
                                       "Recheck started — qBittorrent is re-verifying the files on disk.")

    async def qbit_resume(self, torrent_hash: str) -> str:
        """qBittorrent 5 renamed torrents/resume to torrents/start; try the new name first."""
        try:
            return await self._qbit_action("start", torrent_hash, "Resume sent.")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            return await self._qbit_action("resume", torrent_hash, "Resume sent.")

    async def history_download_ids(self, app: str, *, series_id: int | None = None, movie_id: int | None = None,
                                   scope: Scope = WHOLE, episode_ids: set[int] | None = None,
                                   pending: bool = False) -> set[str]:
        """Torrent hashes that grabbed or imported files for a series (within a scope) or a movie
        (see download_ids)."""
        if app == "sonarr":
            recs = await self.arr("sonarr", "GET", "history/series",
                                  params={"seriesId": series_id, "includeEpisode": True}, timeout=60) or []
        else:
            recs = await self.arr("radarr", "GET", "history/movie", params={"movieId": movie_id}, timeout=60) or []
        return download_ids(recs, scope=scope, episode_ids=episode_ids, pending=pending)

    async def recycle_bin(self, app: str) -> str | None:
        cfg = await self.arr(app, "GET", "config/mediamanagement") or {}
        return cfg.get("recycleBin") or None

    # --------------------------------------------------------------------------
    # Plex
    # --------------------------------------------------------------------------

    async def plex(self, path: str, *, method: str = "GET", **params: Any) -> dict:
        if not config.PLEX_TOKEN:
            raise StackError("plex has no token")
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.request(method, f"{config.PLEX_URL}{path}", params=params or None,
                                headers={"X-Plex-Token": config.PLEX_TOKEN, "Accept": "application/json"})
        if r.status_code >= 400:
            raise StackError(f"plex {method} {path} -> HTTP {r.status_code}")
        if not r.content:           # a scan or an empty-trash answers with no body
            return {}
        try:
            return (r.json() or {}).get("MediaContainer") or {}
        except ValueError:
            return {}

    async def plex_sections(self) -> list[dict]:
        return (await self.plex("/library/sections")).get("Directory") or []

    async def plex_library(self, section_key: str, item_type: int) -> list[dict]:
        mc = await self.plex(f"/library/sections/{section_key}/all", type=item_type, includeGuids=1)
        return mc.get("Metadata") or []

    async def plex_in_progress(self, section_key: str, item_type: int) -> list[dict]:
        """Movies (type 1) or episodes (type 4) that are part-way through (viewOffset > 0)."""
        mc = await self.plex(f"/library/sections/{section_key}/all", type=item_type, inProgress=1)
        return mc.get("Metadata") or []

    async def plex_children(self, rating_key: str) -> list[dict]:
        return (await self.plex(f"/library/metadata/{rating_key}/children")).get("Metadata") or []

    async def plex_leaves(self, rating_key: str) -> list[dict]:
        return (await self.plex(f"/library/metadata/{rating_key}/allLeaves")).get("Metadata") or []

    async def plex_scan(self, section_key: str) -> None:
        """Ask Plex to scan one library section now. Files it no longer finds go to the section's trash."""
        await self.plex(f"/library/sections/{section_key}/refresh")

    async def plex_scanning(self) -> bool:
        """True while Plex is running a library scan or refresh."""
        acts = (await self.plex("/activities")).get("Activity") or []
        return any(str(a.get("type") or "").startswith("library.") for a in acts)

    async def plex_empty_trash(self, section_key: str) -> None:
        """Remove the items of one section whose files are gone (Plex's "Empty Trash"). No file is touched."""
        await self.plex(f"/library/sections/{section_key}/emptyTrash", method="PUT")

    async def _plex_items_uri(self, keys: list[str]) -> str:
        machine = (await self.plex("/identity")).get("machineIdentifier")
        return f"server://{machine}/com.plexapp.plugins.library/library/metadata/{','.join(keys)}"

    async def plex_collection_create(self, section_key: str, item_type: int, title: str, summary: str,
                                     keys: list[str]) -> str:
        """Make a collection holding these items and return its rating key."""
        mc = await self.plex("/library/collections", method="POST", type=item_type, title=title, smart=0,
                             sectionId=section_key, uri=await self._plex_items_uri(keys))
        key = str(mc["Metadata"][0]["ratingKey"])
        await self.plex(f"/library/sections/{section_key}/all", method="PUT", type=18, id=key,
                        **{"summary.value": summary, "summary.locked": 1})
        return key

    async def plex_collections(self, section_key: str) -> list[dict]:
        return (await self.plex(f"/library/sections/{section_key}/collections")).get("Metadata") or []

    async def plex_collection_items(self, collection_key: str) -> list[str] | None:
        """The rating keys in a collection, or None when it does not exist (Plex drops an emptied one)."""
        try:
            mc = await self.plex(f"/library/collections/{collection_key}/children")
        except StackError as exc:
            if str(exc).endswith("HTTP 404"):
                return None
            raise
        return [str(i["ratingKey"]) for i in mc.get("Metadata") or []]

    async def plex_collection_add(self, collection_key: str, keys: list[str]) -> None:
        await self.plex(f"/library/collections/{collection_key}/items", method="PUT",
                        uri=await self._plex_items_uri(keys))

    async def plex_collection_remove(self, collection_key: str, key: str) -> None:
        """Take one item out of a collection. The item itself stays in the library."""
        await self.plex(f"/library/collections/{collection_key}/items/{key}", method="DELETE")

    async def plex_collection_delete(self, collection_key: str) -> None:
        """Remove a collection, not the items in it."""
        await self.plex(f"/library/collections/{collection_key}", method="DELETE")

    async def plex_sessions(self) -> list[dict]:
        return (await self.plex("/status/sessions")).get("Metadata") or []

    async def plex_history(self, size: int = 1000) -> list[dict]:
        mc = await self.plex("/status/sessions/history/all", **{
            "X-Plex-Container-Start": 0, "X-Plex-Container-Size": size, "sort": "viewedAt:desc"})
        return mc.get("Metadata") or []


def download_ids(recs: list[dict], *, scope: Scope = WHOLE,
                 episode_ids: set[int] | None = None, pending: bool = False) -> set[str]:
    """Torrent hashes (lower case) in *arr history records that grabbed or imported something.

    Only records the scope covers (Whole: all of them). With episode_ids (the Sonarr ids of the
    episodes an Episodes delete takes), only torrents whose every imported episode is in that set:
    a season pack that also holds episodes being kept is not returned, so deleting some episodes
    never drops it. With pending, only torrents grabbed for the scope that never imported anything
    in it."""
    out: set[str] = set()
    imported: set[str] = set()
    held: dict[str, set[Any]] = {}
    for r in recs:
        event = r.get("eventType")
        if event not in ("grabbed", "downloadFolderImported", "movieFileImported"):
            continue
        if r.get("downloadId") and episode_ids is not None:
            held.setdefault(r["downloadId"].lower(), set()).add(r.get("episodeId"))
        ep = r.get("episode") or {}
        if not scope.covers(ep.get("seasonNumber"), ep.get("episodeNumber")):
            continue
        if r.get("downloadId"):
            out.add(r["downloadId"].lower())
            if event != "grabbed":
                imported.add(r["downloadId"].lower())
    if pending:
        return out - imported
    if episode_ids is not None:
        return {h for h, eps in held.items() if eps <= episode_ids}
    return out


def failed_hashes(recs: list[dict], since: str) -> dict[str, str]:
    """Hash -> release name of the downloads whose last word in *arr history, since that UTC time, is
    downloadFailed. An import after the failure clears it."""
    out: dict[str, str] = {}
    for r in sorted(recs, key=lambda r: str(r.get("date") or "")):
        h, event = (r.get("downloadId") or "").lower(), r.get("eventType")
        if not h:
            continue
        if event == "downloadFailed" and str(r.get("date") or "") >= since:
            out[h] = str(r.get("sourceTitle") or "")
        elif event in ("downloadFolderImported", "movieFileImported"):
            out.pop(h, None)
    return out


def plex_guids(item: dict) -> dict[str, str]:
    """{'tmdb': '115', 'tvdb': '659', 'imdb': 'tt..'} from an includeGuids item."""
    out: dict[str, str] = {}
    for g in item.get("Guid") or []:
        gid = g.get("id") or ""
        if "://" in gid:
            scheme, val = gid.split("://", 1)
            out[scheme] = val
    return out


# --------------------------------------------------------------------------
# The swap point
# --------------------------------------------------------------------------

_current: Any = HttpStack()


def current() -> Any:
    """The adapter `stack.<name>` resolves to right now."""
    return _current


def use(adapter: Any) -> Any:
    """Make `adapter` the one every `stack.<name>` call reaches. Returns the previous adapter."""
    global _current
    previous, _current = _current, adapter
    return previous


@contextmanager
def using(adapter: Any) -> Iterator[Any]:
    """`with stack.using(FakeStack()) as fake:` swaps the adapter for the block, then restores the old one."""
    previous = use(adapter)
    try:
        yield adapter
    finally:
        use(previous)


def __getattr__(name: str) -> Any:
    """`stack.get_series` and friends: the current adapter's method of that name (PEP 562).

    Only names the module does not define itself reach this, so a test that patches one module
    attribute (patch.object(stack, "get_series", ...)) still wins over the adapter."""
    if not name.startswith("_"):
        try:
            return getattr(_current, name)
        except AttributeError:
            pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r} "
                         f"(nor has the current {type(_current).__name__} adapter)")
