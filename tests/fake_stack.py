"""FakeStack: an in-memory adapter for app.stack, for tests only.

Swap it in with one call and the code under test talks to it instead of HTTP:

    fake = self.enterContext(stack.using(FakeStack()))      # unittest
    def test_x(fake_stack): ...                               # pytest (fixture in conftest.py)

It keeps state (Sonarr series, episodes, episode files; Radarr movies; *arr history and queues;
qBittorrent torrents; Plex sections, items, seasons, episodes, sessions and play history) and
models the real behaviours MediaHub relies on:

- every read returns a fresh deep copy, like a new HTTP response;
- a missing id reads as None and a delete of a missing id does nothing (the adapter maps 404 to None);
- PUT series cascades a season's monitored flag onto that season's episodes when the flag changes
  (Sonarr's SeriesService.UpdateSeries), and new episode rows follow their season's flag;
- series and season statistics (sizeOnDisk, episodeFileCount, totalEpisodeCount) are computed from
  the episodes and files, so deleting files changes them;
- delete_episode_files removes the files (episodes sharing a file all lose it), delete_series and
  delete_movie remove the title with its files, qbit_delete removes torrents, queue_remove_bulk
  removes the records (and their torrent) and blocklists the release; qbit_resume puts a paused
  torrent back to downloading and qbit_recheck sets it checking;
- a new show's episode rows can appear only after a few reads (`rows_after`), like Sonarr's
  background refresh after an add.

Release search: seed_release() gives Sonarr/Radarr's release search results for a movie, an episode or
a season, seed_prowlarr() Prowlarr's, `track` the indexer track records. grab() accepts only a seeded
guid; grab() and an accepted push_release() append (app, title) to `grabbed`; `push_rejections` makes a
pushed title rejected, `search_errors` makes an app's release search raise. seed_indexer() gives
Prowlarr's indexers and their failure records (the health check reads them).

Every write is appended to `log`; `commands` lists the commands sent; `reads` counts the targeted reads
(get_series, get_movie, get_episode, episodes, episode_files). Methods it does not model
(the other fix actions: refresh_all, arr_queue_refresh, prowlarr_test_indexers) are absent, so a test that reaches one fails loudly.
To make one call misbehave, replace it on the instance (fake.delete_movie = AsyncMock(side_effect=...)).

Seed state with the seed_* helpers. Ids are predictable: episode n of season s of series k has id
k * 10000 + s * 100 + n (ep_id()); Plex keys follow the same pattern from the show's key.
"""

from __future__ import annotations

import copy
import itertools
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from collections.abc import Iterable
from typing import Any

from app import stack
from app.scope import WHOLE, Scope

GB = 1_000_000_000
OLD = 1_700_000_000          # a Plex timestamp long past any cleanup window (2023-11)
EPISODE_MS = 3_000_000       # Plex duration of a seeded episode or movie


def ep_id(series_id: int, season: int, episode: int) -> int:
    return series_id * 10000 + season * 100 + episode


class FakeStack:
    def __init__(self, *, free_gb: float | None = 500.0) -> None:
        self.free_gb = free_gb
        self.roots = {"sonarr": "/media/TV", "radarr": "/media/Movies"}
        self.bin_path: str | None = "/media/.recyclebin"   # what recycle_bin() reports (None: no recycle bin)
        self.log: list[tuple] = []                  # every write, in order
        self.reads: Counter[str] = Counter()        # targeted reads: get_series, get_movie, episodes, episode_files
        self.recycled: list[dict] = []              # files removed by deletes (Sonarr/Radarr recycle bin)
        self.blocklist: set[str] = set()            # download ids removed with blocklist=True
        self.sessions: list[dict] = []              # Plex "playing now"
        self.plays: list[dict] = []                 # Plex play history, newest first
        self._ids = itertools.count(900)
        self._series: dict[int, dict] = {}
        self._episodes: dict[int, dict] = {}
        self._files: dict[int, dict] = {}
        self._movies: dict[int, dict] = {}
        self._hidden_rows: dict[int, int] = {}      # series id -> episodes() reads that still return []
        self._catalog_tv: dict[int, dict] = {}      # tmdb id -> what a Sonarr lookup knows
        self._catalog_movies: dict[int, dict] = {}  # tmdb id -> what a Radarr lookup knows
        self._history: list[dict] = []
        self._queue: dict[str, list[dict]] = {"sonarr": [], "radarr": []}
        self._torrents: dict[str, dict] = {}
        self.trackers: dict[str, list[dict]] = {}   # torrent hash -> what qbit_trackers returns
        self.connection = "connected"               # what qbit_connection returns
        self.collections: dict[str, dict] = {}      # Plex collections: key -> {section, title, summary, items}
        self.files_back: set[str] = set()           # missingFiles hashes whose files qbit_resume finds again
        self._plex_sections = [{"key": "1", "type": "show", "title": "TV Shows"},
                               {"key": "2", "type": "movie", "title": "Movies"}]
        self._plex_items: dict[str, list[dict]] = {"1": [], "2": []}
        self._plex_kids: dict[str, list[dict]] = {}
        self._plex_leaves: dict[str, list[dict]] = {}
        self._releases: dict[tuple, list[dict]] = {}   # (app, search key) -> release search results
        self._prowlarr: list[dict] = []
        self._indexer_ids: dict[str, int] = {}
        self.indexers: list[dict] = []                 # Prowlarr's indexers (seed_indexer)
        self.indexer_status: list[dict] = []           # Prowlarr's failure records (seed_indexer)
        self.track: dict[str, dict[str, tuple[int, int]]] = {}   # app -> indexer -> (imported, failed)
        self.search_errors: dict[str, Exception] = {}  # app -> what its release search raises
        self.push_rejections: dict[str, list[str]] = {}  # pushed title -> Sonarr/Radarr's rejections
        self.grabbed: list[tuple[str, str]] = []        # (app, release title) grabbed or pushed and accepted
        self.command_states: dict[str, str] = {}        # app -> what command_status reports (default "completed")
        self.plex_missing: set[int] = set()             # Plex rating keys whose files are gone (plex_mark_missing)
        self.plex_scans: list[str] = []                 # section keys scanned, in order
        self.plex_scanning_polls = 0                    # plex_scanning() answers True this many times, then False
        self.plex_errors: dict[str, Exception] = {}     # "scan" | "empty_trash" -> raised by that call

    # ------------------------------------------------------------------ seeding

    def seed_show(self, series_id: int, title: str, *, tmdb_id: int, tvdb_id: int | None = None,
                  year: int = 2020, runtime: int = 50, seasons: dict[int, int],
                  on_disk: dict[int, Iterable[int]] | None = None, file_size: int = GB,
                  monitored: bool = True, season_monitored: bool | dict[int, bool] = True,
                  episodes_monitored: bool | dict[int, bool] | None = None, on_stack: bool = True,
                  rows_after: int = 0, path: str | None = None) -> dict:
        """A show Sonarr can look up; with on_stack, also added (episodes, files on disk).

        seasons={7: 16} is season 7 with 16 episodes. on_disk={7: range(1, 9)} gives those episodes
        a file of file_size bytes. episodes_monitored defaults to the season flag. rows_after: after
        add_series, that many episodes() reads return no rows (Sonarr's refresh)."""
        self._catalog_tv[tmdb_id] = {"id": series_id, "title": title, "tmdbId": tmdb_id,
                                     "tvdbId": tvdb_id or tmdb_id + 1, "year": year, "runtime": runtime,
                                     "overview": f"{title} overview", "network": "Net",
                                     "seasons": dict(seasons), "rows_after": rows_after}
        if not on_stack:
            return self._lookup_show(tmdb_id)
        flags = {n: season_monitored.get(n, True) if isinstance(season_monitored, dict) else season_monitored
                 for n in seasons}
        self._add_show_record(self._catalog_tv[tmdb_id], flags, monitored=monitored,
                              path=path or f"{self.roots['sonarr']}/{title}")
        for n in seasons:
            want = (episodes_monitored.get(n, flags[n]) if isinstance(episodes_monitored, dict)
                    else flags[n] if episodes_monitored is None else episodes_monitored)
            for e in self._season_eps(series_id, n):
                e["monitored"] = want
            for e in (on_disk or {}).get(n, ()):
                self.seed_file(series_id, n, [e], size=file_size)
        return self._series_view(series_id)

    def seed_indexer(self, indexer_id: int, name: str, *, enable: bool = True,
                     disabled_till: str | None = None) -> None:
        """One Prowlarr indexer; disabled_till (ISO time) adds a failure record, as Prowlarr keeps for
        an indexer it disabled for failures."""
        self.indexers.append({"id": indexer_id, "name": name, "enable": enable})
        if disabled_till:
            self.indexer_status.append({"indexerId": indexer_id, "disabledTill": disabled_till,
                                        "mostRecentFailure": disabled_till, "initialFailure": disabled_till})

    def seed_file(self, series_id: int, season: int, episodes: list[int], *, size: int = GB,
                  added: str | None = None) -> int:
        """One file on disk holding these episodes (more than one: a multi-episode file). Returns its id."""
        fid = next(self._ids)
        s = self._series[series_id]
        first = min(episodes)
        self._files[fid] = {"id": fid, "seriesId": series_id, "seasonNumber": season, "size": size,
                            "path": f"{s['path']}/Season {season:02d}/{s['title']} - S{season:02d}E{first:02d}.mkv"}
        if added:
            self._files[fid]["dateAdded"] = added
        for n in episodes:
            self._episodes[ep_id(series_id, season, n)]["episodeFileId"] = fid
        held = {e["episodeFileId"] for e in self._episodes.values()}
        for old in [f for f in self._files if f not in held]:    # files no episode points at any more
            del self._files[old]
        return fid

    def seed_movie(self, movie_id: int, title: str, *, tmdb_id: int, year: int = 2020, runtime: int = 110,
                   size: int | None = 8 * GB, file_path: str | None = None, monitored: bool = True,
                   on_stack: bool = True, path: str | None = None, added: str | None = None,
                   file_added: str | None = None) -> dict:
        """A movie Radarr can look up; with on_stack, also added, with a file of `size` bytes (None: no file).
        added / file_added (ISO times) are Radarr's `added` and the file's `dateAdded`."""
        self._catalog_movies[tmdb_id] = {"id": movie_id, "title": title, "tmdbId": tmdb_id, "year": year,
                                         "runtime": runtime, "overview": f"{title} overview", "studio": "Studio"}
        if not on_stack:
            return self._lookup_movie(tmdb_id)
        folder = path or f"{self.roots['radarr']}/{title} ({year})"
        self._movies[movie_id] = {"id": movie_id, "title": title, "year": year, "tmdbId": tmdb_id,
                                  "runtime": runtime, "monitored": monitored, "path": folder,
                                  "isAvailable": True, "movieFile": None}
        if added:
            self._movies[movie_id]["added"] = added
        if size is not None:
            self._movies[movie_id]["movieFile"] = {"id": next(self._ids), "size": size,
                                                   "path": file_path or f"{folder}/{title}.mkv"}
            if file_added:
                self._movies[movie_id]["movieFile"]["dateAdded"] = file_added
        return self._movie_view(movie_id)

    def seed_download(self, download_id: str, *, series_id: int | None = None, season: int | None = None,
                      episodes: Iterable[int] = (), movie_id: int | None = None, imported: bool = True,
                      queued: bool = False, torrent: dict | bool = True, title: str | None = None,
                      size: int = GB, sizeleft: int | None = None, resolution: int | None = None,
                      status: str = "downloading", tracked_status: str = "ok") -> None:
        """One torrent: *arr history (grabbed, plus imported when imported), optionally queue records
        (one per episode, like a season pack; resolution, status and tracked_status fill their quality,
        status and trackedDownloadStatus) and a qBittorrent torrent (a dict overrides its fields)."""
        app = "radarr" if movie_id is not None else "sonarr"
        dl = download_id.upper()
        title = title or f"Release.{download_id}"
        events = ["grabbed"] + (["movieFileImported" if app == "radarr" else "downloadFolderImported"]
                                if imported else [])
        targets = [None] if app == "radarr" else [ep_id(series_id, season, n) for n in episodes]
        for ev in events:
            for eid in targets:
                rec = {"eventType": ev, "downloadId": dl, "sourceTitle": title,
                       "data": {"indexer": "IndexerA"}}
                if app == "radarr":
                    rec["movieId"] = movie_id
                else:
                    rec.update(seriesId=series_id, episodeId=eid,
                               episode={"seasonNumber": season, "episodeNumber": eid % 100})
                self._history.append(rec)
        if queued:
            for eid in targets:
                rec = {"id": next(self._ids), "downloadId": dl, "title": title, "size": size,
                       "sizeleft": size if sizeleft is None else sizeleft, "status": status,
                       "trackedDownloadStatus": tracked_status, "protocol": "torrent"}
                if resolution:
                    rec["quality"] = {"quality": {"name": f"WEBDL-{resolution}p", "resolution": resolution}}
                if app == "radarr":
                    m = self._movies.get(movie_id) or {}
                    rec.update(movieId=movie_id, movie={"title": m.get("title"), "year": m.get("year"),
                                                        "runtime": m.get("runtime")})
                else:
                    s = self._series.get(series_id) or {}
                    rec.update(seriesId=series_id, episodeId=eid,
                               series={"title": s.get("title"), "runtime": s.get("runtime")},
                               episode={"seasonNumber": season, "episodeNumber": eid % 100})
                self._queue[app].append(rec)
        if torrent:
            t = {"hash": download_id.lower(), "name": title, "state": "uploading" if imported else "downloading",
                 "progress": 1.0 if imported else 0.0, "dlspeed": 0, "num_seeds": 10, "size": size}
            t.update(torrent if isinstance(torrent, dict) else {})
            self._torrents[t["hash"]] = t

    def seed_release(self, app: str, title: str, *, movie_id: int | None = None, episode_id: int | None = None,
                     series_id: int | None = None, season: int | None = None, seeders: int = 20,
                     leechers: int = 2, size: int = 2 * GB, resolution: int = 1080, indexer: str = "IndexerA",
                     full_season: bool = False, rejections: Iterable[str] = (),
                     info_hash: str | None = None, episodes: Iterable[int] = ()) -> str:
        """One result of Sonarr/Radarr's release search for a movie, an episode, or a season
        (series_id + season). Returns its guid, which grab() then accepts."""
        if movie_id:
            key: tuple = ("movie", movie_id)
        elif episode_id:
            key = ("episode", episode_id)
        else:
            key = ("season", series_id, season)
        guid, rejections = f"guid-{next(self._ids)}", list(rejections)
        self._releases.setdefault((app, key), []).append({
            "guid": guid, "indexerId": self._indexer_ids.setdefault(indexer, len(self._indexer_ids) + 1),
            "indexer": indexer, "title": title, "protocol": "torrent", "seeders": seeders,
            "leechers": leechers, "size": size, "fullSeason": full_season,
            "quality": {"quality": {"name": f"WEBDL-{resolution}p", "resolution": resolution}},
            "rejected": bool(rejections), "rejections": rejections, "infoHash": info_hash,
            "episodeNumbers": list(episodes), "mappedEpisodeNumbers": list(episodes)})
        return guid

    def seed_failed(self, download_id: str, title: str, *, series_id: int | None = None, movie_id: int | None = None,
                    date: str | None = None) -> None:
        """A download that failed (or was removed and blocklisted), as *arr history keeps it."""
        self._history.append({"eventType": "downloadFailed", "downloadId": download_id.upper(), "sourceTitle": title,
                              "seriesId": series_id, "movieId": movie_id,
                              "date": date or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")})

    def seed_prowlarr(self, title: str, *, category: int = 5000, seeders: int = 20, leechers: int = 2,
                      size: int = 2 * GB, indexer: str = "IndexerA (Prowlarr)") -> None:
        """One Prowlarr search result (category 2000 movies, 5000 TV); no parsed quality, like the real one."""
        self._prowlarr.append({"title": title, "categoryId": category, "seeders": seeders, "leechers": leechers,
                               "size": size, "indexer": indexer, "protocol": "torrent",
                               "magnetUrl": f"magnet:?xt=urn:btih:{len(self._prowlarr):040d}",
                               "publishDate": "2026-11-01T00:00:00Z"})

    def seed_plex_show(self, key: int, title: str, *, tvdb_id: int | None = None, tmdb_id: int | None = None,
                       year: int = 2020, seasons: dict[int, int], watched: dict[int, int] | None = None,
                       last_viewed: int | None = OLD, in_progress: dict[tuple[int, int], int] | None = None,
                       section: str = "1") -> None:
        """A show in Plex. watched={1: 8} means episodes 1-8 of season 1 were played (at last_viewed);
        in_progress={(2, 4): 50} leaves season 2 episode 4 half-way."""
        watched, in_progress = watched or {}, in_progress or {}
        guids = ([{"id": f"tvdb://{tvdb_id}"}] if tvdb_id else []) + ([{"id": f"tmdb://{tmdb_id}"}] if tmdb_id else [])
        all_leaves: list[dict] = []
        kids: list[dict] = []
        for n, count in sorted(seasons.items()):
            skey = key * 100 + n
            leaves = []
            for i in range(1, count + 1):
                played = i <= watched.get(n, 0)
                leaf = {"ratingKey": skey * 100 + i, "type": "episode", "title": f"Episode {i}",
                        "grandparentRatingKey": key, "grandparentTitle": title, "parentRatingKey": skey,
                        "parentIndex": n, "index": i, "duration": EPISODE_MS,
                        "viewCount": 1 if played else 0, "lastViewedAt": last_viewed if played else None}
                if (n, i) in in_progress:
                    leaf["viewOffset"] = EPISODE_MS * in_progress[(n, i)] // 100
                leaves.append(leaf)
            seen = sum(1 for x in leaves if x["viewCount"])
            kids.append({"ratingKey": skey, "type": "season", "index": n, "parentRatingKey": key,
                         "title": f"Season {n}", "leafCount": count, "viewedLeafCount": seen,
                         "lastViewedAt": last_viewed if seen else None})
            self._plex_leaves[str(skey)] = leaves
            all_leaves += leaves
        seen = sum(1 for x in all_leaves if x["viewCount"])
        self._plex_items.setdefault(section, []).append({
            "ratingKey": key, "type": "show", "title": title, "year": year, "Guid": guids,
            "leafCount": len(all_leaves), "viewedLeafCount": seen, "lastViewedAt": last_viewed if seen else None})
        self._plex_kids[str(key)] = kids
        self._plex_leaves[str(key)] = all_leaves

    def seed_plex_movie(self, key: int, title: str, *, tmdb_id: int | None = None, year: int = 2020,
                        viewed: bool = False, last_viewed: int | None = OLD, in_progress: int | None = None,
                        section: str = "2") -> None:
        """A movie in Plex; in_progress=40 leaves it 40% watched."""
        item = {"ratingKey": key, "type": "movie", "title": title, "year": year, "duration": EPISODE_MS,
                "Guid": [{"id": f"tmdb://{tmdb_id}"}] if tmdb_id else [],
                "viewCount": 1 if viewed else 0, "lastViewedAt": last_viewed if viewed else None}
        if in_progress:
            item["viewOffset"] = EPISODE_MS * in_progress // 100
        self._plex_items.setdefault(section, []).append(item)
        self._plex_leaves[str(key)] = [item]

    # ------------------------------------------------------------------ inspecting state

    @property
    def commands(self) -> list[tuple[str, str, dict]]:
        """(app, name, body) for every command sent, in order."""
        return [(e[1], e[2], e[3]) for e in self.log if e[0] == "command"]

    def writes(self) -> list[str]:
        """The kinds of write made so far, e.g. ["add_series", "monitor_episodes", "command"]."""
        return [e[0] for e in self.log]

    def show(self, series_id: int) -> dict | None:
        return self._series_view(series_id) if series_id in self._series else None

    def movie(self, movie_id: int) -> dict | None:
        return self._movie_view(movie_id) if movie_id in self._movies else None

    def find_movie(self, tmdb_id: int) -> dict | None:
        return next((self._movie_view(i) for i, m in self._movies.items() if m["tmdbId"] == tmdb_id), None)

    def monitored(self, series_id: int, season: int | None = None) -> list[int]:
        """Episode numbers Sonarr monitors (in one season, or across the show)."""
        return sorted(e["episodeNumber"] for e in self._show_eps(series_id)
                      if e["monitored"] and (season is None or e["seasonNumber"] == season))

    def on_disk(self, series_id: int, season: int | None = None) -> list[int]:
        """Episode numbers that have a file."""
        return sorted(e["episodeNumber"] for e in self._show_eps(series_id)
                      if e["episodeFileId"] in self._files and (season is None or e["seasonNumber"] == season))

    def torrent_hashes(self) -> set[str]:
        return set(self._torrents)

    def queue_ids(self, app: str) -> list[int]:
        return [r["id"] for r in self._queue[app]]

    # ------------------------------------------------------------------ *arr: reads

    async def arr(self, app: str, method: str, path: str, *, params: dict | None = None,
                  json: Any = None, timeout: float | None = None) -> Any:
        """The one raw call tools.py makes directly: PUT movie/{id}."""
        parts = path.split("/")
        if app == "radarr" and method == "PUT" and parts[0] == "movie" and len(parts) == 2:
            mid = int(parts[1])
            if mid not in self._movies:
                return None
            self.log.append(("put_movie", mid))
            self._movies[mid].update({k: copy.deepcopy(v) for k, v in (json or {}).items()
                                      if k in ("monitored", "path", "qualityProfileId", "minimumAvailability")})
            return self._movie_view(mid)
        raise NotImplementedError(f"FakeStack.arr does not model {app} {method} {path}")

    async def lookup_movie_tmdb(self, tmdb_id: int) -> dict | None:
        return self._lookup_movie(tmdb_id) if tmdb_id in self._catalog_movies else None

    async def lookup(self, app: str, term: str) -> list[dict]:
        catalog = self._catalog_movies if app == "radarr" else self._catalog_tv
        view = self._lookup_movie if app == "radarr" else self._lookup_show
        if term.startswith("tmdb:"):
            hits = [t for t in catalog if str(t) == term[5:]]
        else:
            hits = [t for t, c in catalog.items() if term.lower() in c["title"].lower()]
        return [view(t) for t in hits]

    async def lookup_series_tmdb(self, tmdb_id: int) -> dict | None:
        return self._lookup_show(tmdb_id) if tmdb_id in self._catalog_tv else None

    async def movies(self) -> list[dict]:
        return [self._movie_view(i) for i in self._movies]

    async def series_list(self) -> list[dict]:
        return [self._series_view(i) for i in self._series]

    async def get_movie(self, movie_id: int) -> dict | None:
        self.reads["get_movie"] += 1
        return self.movie(movie_id)

    async def get_series(self, series_id: int) -> dict | None:
        self.reads["get_series"] += 1
        return self.show(series_id)

    async def get_episode(self, episode_id: int) -> dict | None:
        self.reads["get_episode"] += 1
        e = self._episodes.get(episode_id)
        return self._episode_view(e) if e else None

    async def episodes(self, series_id: int) -> list[dict]:
        self.reads["episodes"] += 1
        if self._hidden_rows.get(series_id, 0) > 0:
            self._hidden_rows[series_id] -= 1
            return []
        return [self._episode_view(e) for e in self._show_eps(series_id)]

    async def episode_files(self, series_id: int) -> list[dict]:
        self.reads["episode_files"] += 1
        return [copy.deepcopy(f) for f in self._files.values() if f["seriesId"] == series_id]

    async def profile_id(self, app: str, name: str) -> int:
        return 1

    async def root_folder(self, app: str) -> str:
        return self.roots[app]

    async def disk_free_gb(self, app: str = "sonarr") -> float | None:
        return self.free_gb

    async def queue(self, app: str) -> list[dict]:
        return copy.deepcopy(self._queue[app])

    async def sonarr_missing(self) -> list[dict]:
        """wanted/missing: monitored episodes of monitored shows, aired, no file, with the series attached."""
        out, aired_by = [], datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for sid, s in self._series.items():
            if not s["monitored"]:
                continue
            for e in self._show_eps(sid):
                view = self._episode_view(e)
                if view["monitored"] and not view["hasFile"] and e.get("airDateUtc", "") <= aired_by:
                    out.append({**view, "series": {k: copy.deepcopy(v) for k, v in s.items() if k != "seasons"}})
        return out

    async def release_search(self, app: str, *, movie_id: int | None = None, episode_id: int | None = None,
                             series_id: int | None = None, season: int | None = None) -> list[dict]:
        """What Sonarr/Radarr's release search returns, by the same parameter priority as HttpStack."""
        if movie_id:
            key: tuple = ("movie", movie_id)
        elif episode_id:
            key = ("episode", episode_id)
        elif series_id is not None and season is not None:
            key = ("season", series_id, season)
        else:
            return []
        if app in self.search_errors:
            raise self.search_errors[app]
        return copy.deepcopy(self._releases.get((app, key), []))

    async def indexer_track_record(self, app: str, days: int = 90) -> dict[str, tuple[int, int]]:
        return dict(self.track.get(app, {}))

    async def history_download_ids(self, app: str, *, series_id: int | None = None, movie_id: int | None = None,
                                   scope: Scope = WHOLE, episode_ids: set[int] | None = None,
                                   pending: bool = False) -> set[str]:
        key, want = ("seriesId", series_id) if app == "sonarr" else ("movieId", movie_id)
        recs = [r for r in self._history if r.get(key) == want]
        return stack.download_ids(copy.deepcopy(recs), scope=scope, episode_ids=episode_ids, pending=pending)

    async def failed_downloads(self, app: str, title_id: int, days: int = 14) -> dict[str, str]:
        key = "seriesId" if app == "sonarr" else "movieId"
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return stack.failed_hashes(copy.deepcopy([r for r in self._history if r.get(key) == title_id]), since)

    async def recycle_bin(self, app: str) -> str | None:
        return self.bin_path

    # ------------------------------------------------------------------ *arr: writes

    async def add_movie(self, lookup_obj: dict, *, profile: int, root: str, path: str | None = None,
                        search: bool = True) -> dict:
        tmdb = lookup_obj["tmdbId"]
        if self.find_movie(tmdb):
            raise stack.StackError("radarr POST movie -> HTTP 400: This movie has already been added")
        cat = self._catalog_movies.get(tmdb) or {"id": next(self._ids), **lookup_obj}
        mid = cat["id"] if cat["id"] not in self._movies else next(self._ids)
        self._movies[mid] = {"id": mid, "title": cat["title"], "year": cat.get("year"), "tmdbId": tmdb,
                             "runtime": cat.get("runtime"), "monitored": True, "qualityProfileId": profile,
                             "path": path or f"{root}/{cat['title']} ({cat.get('year')})", "isAvailable": True,
                             "movieFile": None, "addOptions": {"searchForMovie": search}}
        self.log.append(("add_movie", mid))
        return self._movie_view(mid)

    async def add_series(self, lookup_obj: dict, *, seasons: list[int], profile: int, root: str,
                         path: str | None = None) -> dict:
        tmdb = lookup_obj["tmdbId"]
        if any(s["tmdbId"] == tmdb for s in self._series.values()):
            raise stack.StackError("sonarr POST series -> HTTP 400: This series has already been added")
        cat = self._catalog_tv[tmdb]
        flags = {n: n in set(seasons) for n in cat["seasons"]}
        sid = self._add_show_record(cat, flags, monitored=True, path=path or f"{root}/{cat['title']}",
                                    profile=profile)
        self._hidden_rows[sid] = cat.get("rows_after", 0)
        self.log.append(("add_series", sid, sorted(seasons)))
        return self._series_view(sid)

    async def put_series(self, series: dict) -> dict | None:
        sid = series["id"]
        stored = self._series.get(sid)
        if stored is None:
            return None
        self.log.append(("put_series", sid))
        old = {x["seasonNumber"]: x["monitored"] for x in stored["seasons"]}
        for x in series.get("seasons") or []:
            n, flag = x.get("seasonNumber"), bool(x.get("monitored"))
            if n in old and old[n] != flag:          # Sonarr cascades a changed season flag
                for e in self._season_eps(sid, n):
                    e["monitored"] = flag
        stored["monitored"] = bool(series.get("monitored"))
        stored["seasons"] = [{"seasonNumber": x["seasonNumber"], "monitored": bool(x.get("monitored"))}
                             for x in series.get("seasons") or stored["seasons"]]
        return self._series_view(sid)

    async def monitor_episodes(self, episode_ids: list[int], monitored: bool = True) -> None:
        if not episode_ids:
            return
        self.log.append(("monitor_episodes", sorted(episode_ids), monitored))
        for i in episode_ids:
            if i in self._episodes:
                self._episodes[i]["monitored"] = monitored

    async def command(self, app: str, name: str, **body: Any) -> dict | None:
        self.log.append(("command", app, name, copy.deepcopy(body)))
        return {"id": next(self._ids), "name": name, "status": "queued"}

    async def command_status(self, app: str, command_id: int) -> str | None:
        return self.command_states.get(app, "completed")

    async def grab(self, app: str, guid: str, indexer_id: int) -> None:
        rel = next((r for (a, _), rels in self._releases.items() if a == app for r in rels
                    if r["guid"] == guid and r["indexerId"] == indexer_id), None)
        if rel is None:
            raise stack.StackError(f"{app} POST release -> HTTP 404: release not in the cache")
        self.log.append(("grab", app, guid))
        self.grabbed.append((app, rel["title"]))

    async def push_release(self, app: str, *, title: str, download_url: str, protocol: str,
                           indexer: str | None, publish_date: str | None) -> list[dict]:
        """Sonarr/Radarr parse the pushed release and grab it, unless push_rejections names it."""
        self.log.append(("push_release", app, title))
        reasons = self.push_rejections.get(title)
        if reasons:
            return [{"approved": False, "rejections": list(reasons)}]
        self.grabbed.append((app, title))
        return [{"approved": True, "rejections": []}]

    async def queue_remove_bulk(self, app: str, ids: list[int], *, blocklist: bool, search_again: bool) -> None:
        if not ids:
            return
        self.log.append(("queue_remove_bulk", app, sorted(ids), blocklist, search_again))
        gone = [r for r in self._queue[app] if r["id"] in ids]
        self._queue[app] = [r for r in self._queue[app] if r["id"] not in ids]
        for r in gone:                               # removeFromClient=true
            self._torrents.pop((r.get("downloadId") or "").lower(), None)
            if blocklist:
                self.blocklist.add(r.get("downloadId") or "")

    async def delete_movie(self, movie_id: int) -> None:
        m = self._movies.pop(movie_id, None)
        if m is None:
            return
        self.log.append(("delete_movie", movie_id))
        if m.get("movieFile"):
            self.recycled.append(m["movieFile"])

    async def delete_series(self, series_id: int, *, delete_files: bool = True) -> None:
        if self._series.pop(series_id, None) is None:
            return
        self.log.append(("delete_series", series_id) if delete_files else ("delete_series", series_id, "keep_files"))
        for fid in [f for f, v in self._files.items() if v["seriesId"] == series_id]:
            gone = self._files.pop(fid)
            if delete_files:
                self.recycled.append(gone)
        for eid in [e for e, v in self._episodes.items() if v["seriesId"] == series_id]:
            del self._episodes[eid]

    async def delete_episode_files(self, file_ids: list[int]) -> None:
        self.log.append(("delete_episode_files", list(file_ids)))
        for fid in file_ids:
            if fid in self._files:
                self.recycled.append(self._files.pop(fid))

    # ------------------------------------------------------------------ Prowlarr

    async def prowlarr_search(self, query: str, *, categories: list[int], limit: int = 100) -> list[dict]:
        """Seeded Prowlarr results in one of the categories whose title contains every word of the query."""
        words = re.findall(r"[a-z0-9]+", query.lower())
        hits = [r for r in self._prowlarr if r["categoryId"] in categories
                and all(w in r["title"].lower() for w in words)]
        return [{k: v for k, v in copy.deepcopy(r).items() if k != "categoryId"} for r in hits[:limit]]

    async def prowlarr_indexers(self) -> list[dict]:
        return copy.deepcopy(self.indexers)

    async def prowlarr_indexer_status(self) -> list[dict]:
        return copy.deepcopy(self.indexer_status)

    # ------------------------------------------------------------------ qBittorrent

    async def qbit_torrents(self) -> list[dict]:
        return copy.deepcopy(list(self._torrents.values()))

    async def qbit_resume(self, torrent_hash: str) -> str:
        """Resume a torrent: a paused one goes back to downloading. A missingFiles one compares its files
        with its saved state (qBittorrent 5.2.3): it recovers if its hash is in `files_back`, else stays."""
        self.log.append(("qbit_resume", torrent_hash.lower()))
        t = self._torrents.get(torrent_hash.lower())
        if t and (t.get("state") in ("pausedDL", "stoppedDL")
                  or (t.get("state") == "missingFiles" and torrent_hash.lower() in self.files_back)):
            t["state"] = "downloading"
        return "Resume sent."

    async def qbit_recheck(self, torrent_hash: str) -> str:
        """Force a recheck: qBittorrent re-verifies the files (state checkingDL until it is done)."""
        self.log.append(("qbit_recheck", torrent_hash.lower()))
        t = self._torrents.get(torrent_hash.lower())
        if t:
            t["state"] = "checkingDL"
        return "Recheck started — qBittorrent is re-verifying the files on disk."

    async def qbit_trackers(self, torrent_hash: str) -> list[dict]:
        return copy.deepcopy(self.trackers.get(torrent_hash.lower(), []))

    async def qbit_connection(self) -> str | None:
        return self.connection

    async def qbit_delete(self, hashes: list[str], *, delete_files: bool) -> None:
        if not hashes:
            return
        self.log.append(("qbit_delete", sorted(hashes), delete_files))
        for h in hashes:
            self._torrents.pop(h.lower(), None)

    # ------------------------------------------------------------------ Plex

    async def plex_sections(self) -> list[dict]:
        return copy.deepcopy(self._plex_sections)

    async def plex_library(self, section_key: str, item_type: int) -> list[dict]:
        kind = {1: "movie", 2: "show"}.get(item_type)
        return [copy.deepcopy(i) for i in self._plex_items.get(str(section_key), []) if i["type"] == kind]

    async def plex_in_progress(self, section_key: str, item_type: int) -> list[dict]:
        items = self._plex_items.get(str(section_key), [])
        if item_type == 1:
            pool = [i for i in items if i["type"] == "movie"]
        else:
            pool = [leaf for i in items if i["type"] == "show" for leaf in self._plex_leaves[str(i["ratingKey"])]]
        return [copy.deepcopy(x) for x in pool if (x.get("viewOffset") or 0) > 0]

    async def plex_children(self, rating_key: str) -> list[dict]:
        if str(rating_key) not in self._plex_kids:
            raise stack.StackError(f"plex /library/metadata/{rating_key}/children -> HTTP 404")
        return copy.deepcopy(self._plex_kids[str(rating_key)])

    async def plex_leaves(self, rating_key: str) -> list[dict]:
        if str(rating_key) not in self._plex_leaves:
            raise stack.StackError(f"plex /library/metadata/{rating_key}/allLeaves -> HTTP 404")
        return copy.deepcopy(self._plex_leaves[str(rating_key)])

    def plex_mark_missing(self, key: int) -> None:
        """Plex lists this show, but its files are gone: a scan trashes it, empty-trash removes it."""
        self.plex_missing.add(key)

    async def plex_scan(self, section_key: str) -> None:
        if "scan" in self.plex_errors:
            raise self.plex_errors["scan"]
        self.log.append(("plex_scan", str(section_key)))
        self.plex_scans.append(str(section_key))

    async def plex_scanning(self) -> bool:
        if self.plex_scanning_polls > 0:
            self.plex_scanning_polls -= 1
            return True
        return False

    async def plex_empty_trash(self, section_key: str) -> None:
        if "empty_trash" in self.plex_errors:
            raise self.plex_errors["empty_trash"]
        self.log.append(("plex_empty_trash", str(section_key)))
        if str(section_key) in self.plex_scans:     # only what a scan found missing is in the trash
            self._plex_items[str(section_key)] = [
                i for i in self._plex_items.get(str(section_key), []) if i["ratingKey"] not in self.plex_missing]

    async def plex_collections(self, section_key: str) -> list[dict]:
        return [{"ratingKey": k, "title": c["title"]} for k, c in self.collections.items()
                if c["section"] == str(section_key)]

    async def plex_collection_create(self, section_key: str, item_type: int, title: str, summary: str,
                                     keys: list[str]) -> str:
        key = str(next(self._ids))
        self.collections[key] = {"section": str(section_key), "title": title, "summary": summary, "items": list(keys)}
        return key

    async def plex_collection_items(self, collection_key: str) -> list[str] | None:
        c = self.collections.get(collection_key)
        return list(c["items"]) if c else None

    async def plex_collection_add(self, collection_key: str, keys: list[str]) -> None:
        self.collections[collection_key]["items"] += [str(k) for k in keys]

    async def plex_collection_remove(self, collection_key: str, key: str) -> None:
        self.collections[collection_key]["items"].remove(key)

    async def plex_collection_delete(self, collection_key: str) -> None:
        del self.collections[collection_key]

    async def plex_sessions(self) -> list[dict]:
        return copy.deepcopy(self.sessions)

    async def plex_history(self, size: int = 1000) -> list[dict]:
        return copy.deepcopy(self.plays[:size])

    # ------------------------------------------------------------------ internals

    def _add_show_record(self, cat: dict, flags: dict[int, bool], *, monitored: bool, path: str,
                         profile: int = 1) -> int:
        sid = cat["id"] if cat["id"] not in self._series else next(self._ids)
        self._series[sid] = {"id": sid, "title": cat["title"], "tmdbId": cat["tmdbId"], "tvdbId": cat["tvdbId"],
                             "year": cat["year"], "runtime": cat["runtime"], "status": "continuing",
                             "monitored": monitored, "path": path, "qualityProfileId": profile,
                             "seasons": [{"seasonNumber": n, "monitored": flags[n]} for n in sorted(cat["seasons"])]}
        for n, count in cat["seasons"].items():
            for i in range(1, count + 1):
                eid = ep_id(sid, n, i)
                self._episodes[eid] = {"id": eid, "seriesId": sid, "seasonNumber": n, "episodeNumber": i,
                                       "title": f"Episode {i}", "monitored": flags[n], "episodeFileId": 0,
                                       "airDateUtc": "2024-11-01T00:00:00Z"}
        return sid

    def _show_eps(self, series_id: int) -> list[dict]:
        return sorted((e for e in self._episodes.values() if e["seriesId"] == series_id),
                      key=lambda e: (e["seasonNumber"], e["episodeNumber"]))

    def _season_eps(self, series_id: int, season: int) -> list[dict]:
        return [e for e in self._show_eps(series_id) if e["seasonNumber"] == season]

    def _episode_view(self, e: dict) -> dict:
        out = copy.deepcopy(e)
        if e["episodeFileId"] not in self._files:
            out["episodeFileId"] = 0
        out["hasFile"] = out["episodeFileId"] != 0
        return out

    def _stats(self, eps: list[dict]) -> dict:
        fids = {e["episodeFileId"] for e in eps if e["episodeFileId"] in self._files}
        return {"episodeFileCount": len(fids), "episodeCount": len(eps), "totalEpisodeCount": len(eps),
                "sizeOnDisk": sum(self._files[f]["size"] for f in fids)}

    def _series_view(self, series_id: int) -> dict:
        out = copy.deepcopy(self._series[series_id])
        eps = self._show_eps(series_id)
        for x in out["seasons"]:
            x["statistics"] = self._stats([e for e in eps if e["seasonNumber"] == x["seasonNumber"]])
        out["statistics"] = self._stats(eps)
        return out

    def _movie_view(self, movie_id: int) -> dict:
        out = copy.deepcopy(self._movies[movie_id])
        f = out.pop("movieFile", None)
        out["hasFile"] = bool(f)
        out["sizeOnDisk"] = (f or {}).get("size") or 0
        if f:
            out["movieFile"] = f
        return out

    def _lookup_show(self, tmdb_id: int) -> dict:
        on = next((s for s in self._series.values() if s["tmdbId"] == tmdb_id), None)
        if on:
            return self._series_view(on["id"])
        cat = self._catalog_tv[tmdb_id]
        return {"title": cat["title"], "year": cat["year"], "tmdbId": tmdb_id, "tvdbId": cat["tvdbId"],
                "runtime": cat["runtime"], "overview": cat["overview"], "network": cat["network"],
                "seasons": [{"seasonNumber": n, "monitored": False, "statistics": {"totalEpisodeCount": c}}
                            for n, c in sorted(cat["seasons"].items())]}

    def _lookup_movie(self, tmdb_id: int) -> dict:
        on = self.find_movie(tmdb_id)
        if on:
            return on
        cat = self._catalog_movies[tmdb_id]
        return {k: v for k, v in cat.items() if k != "id"}
