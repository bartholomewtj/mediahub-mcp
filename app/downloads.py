"""The downloads view: the Sonarr/Radarr queues joined with qBittorrent once, one row per download,
each with its download verdict.

A download is one torrent. A season pack is many *arr queue records (one per episode) but one
torrent, so records are grouped by download id; every record of a pack carries the whole torrent's
size, so a download's size is one record's size, never their sum.

The verdict is the watch loop's: each pass it classifies every download (`health.classify_download`)
and publishes the result in its snapshot, keyed like `Download.key` ("sonarr:<hash>"). This module
reads that snapshot, so `status()`, `library()`, `problems()` and the status page all show the same
verdict. A download the loop has not judged yet is "waiting". With the loop off (WATCH_ENABLED=false)
the verdict falls back to the instant qBittorrent rule (error, missingFiles and stalledDL are
"stalled") and says so with `verdict_source: "qbittorrent"`.

qBittorrent problems come from here too: error and missingFiles always, stalledDL only when the
verdict is stalled (or, with the loop off, always). A paused download is "paused", not a problem.
A torrent in no Sonarr/Radarr queue (an orphan) is never judged by the loop, so the instant rule
decides its problems (`verdict_source: "qbittorrent"`).

The readers' join is cached for the status snapshot's window (services.STATUS_CACHE_SECONDS) and
dropped with it (services.invalidate_status_cache(), which deletes, fixes and grabs call), so the
page, status() and problems() add no reads to the stack. Only the join is cached: verdicts are read
from the watch snapshot on every call. The watch loop reads live (`read()`).

Interface: `read()` (the join, live, used by the watch loop), `view(watch_snapshot, fresh=False)`
(the join plus the verdicts and qBittorrent problems, used by the readers), and the pure helpers
`group_queue`, `display_title` and `pack_title`. This module does not import the watch loop:
callers pass its snapshot, so watch can import this module at top level.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from . import health, ids, services, stack

APPS = ("sonarr", "radarr")
VERDICTS = ("waiting", "grace", "progressing", "stalled", "almost_done_stalled", "paused", "error",
            "importing", "done")
STALLED = frozenset({"stalled", "almost_done_stalled"})
INSTANT_STALLED = frozenset({"error", "missingFiles", "stalledDL"})  # the rule without the watch loop

# qBittorrent states that become a problem, and the problem's wording.
_TORRENT_PROBLEMS = {
    "error": "Torrent is in an error state",
    "missingFiles": "Files are missing from disk",
    "stalledDL": "Downloading but no peers are sending data",
}
_ALWAYS = frozenset({"error", "missingFiles"})


# --------------------------------------------------------------------------
# pure helpers
# --------------------------------------------------------------------------

def group_queue(records: list[dict[str, Any]], app: str) -> dict[str, list[dict[str, Any]]]:
    """Queue records by download: "<app>:<lower-case download id>" (or "rec<id>" without one)."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        dl = (r.get("downloadId") or f"rec{r.get('id')}").lower()
        groups.setdefault(f"{app}:{dl}", []).append(r)
    return groups


def display_title(rec: dict[str, Any]) -> str:
    """A title from *arr metadata for alerts, never the release name."""
    if rec.get("movie"):
        m = rec["movie"]
        return f"{m.get('title')} ({m.get('year')})" if m.get("year") else str(m.get("title"))
    series = (rec.get("series") or {}).get("title")
    ep = rec.get("episode") or {}
    if series and ep:
        return f"{series} S{int(ep.get('seasonNumber') or 0):02d}E{int(ep.get('episodeNumber') or 0):02d}"
    return series or "a download"


def pack_title(records: list[dict[str, Any]]) -> str:
    """What one download is for, from *arr metadata: one episode or movie, or "<show> season N"."""
    r0 = records[0]
    if len(records) == 1:
        return display_title(r0)
    return (f"{(r0.get('series') or {}).get('title') or 'a show'} season "
            f"{(r0.get('episode') or {}).get('seasonNumber', '?')}")


# --------------------------------------------------------------------------
# the join
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Download:
    """One download: its queue records, its torrent (None when qBittorrent has none or was not
    read) and its verdict."""

    key: str                       # "<app>:<download id>", the watch loop's key
    app: str
    download_id: str               # lower-case torrent hash, or "rec<id>" for a record without one
    records: list[dict[str, Any]]
    torrent: dict[str, Any] | None
    verdict: str = "waiting"
    verdict_source: str = "watch"  # "watch", or "qbittorrent" with the loop off
    why: str | None = None         # why it is stuck, in our own words (health.why_stuck); None when it is not
    trackers_said: tuple[str, ...] = ()   # its trackers' own messages: written by strangers

    @property
    def first(self) -> dict[str, Any]:
        return self.records[0]

    @property
    def has_hash(self) -> bool:
        return bool(self.first.get("downloadId"))

    @property
    def target_id(self) -> str:
        return ids.make("q", self.app, self.download_id)

    @property
    def title(self) -> str:
        return pack_title(self.records)

    @property
    def release_title(self) -> Any:
        return self.first.get("title")

    @property
    def size(self) -> int:
        return int(self.first.get("size") or 0)

    @property
    def sizeleft(self) -> int:
        return int(self.first.get("sizeleft") or 0)

    @property
    def tracked_status(self) -> Any:
        """Sonarr/Radarr's tracked status, "error" when the record failed."""
        r0 = self.first
        return "error" if (r0.get("status") or "").lower() == "failed" else r0.get("trackedDownloadStatus")

    @property
    def stalled(self) -> bool:
        return self.verdict in STALLED


@dataclass(frozen=True)
class Joined:
    """One read of both queues and qBittorrent."""

    queues: dict[str, list[dict[str, Any]]]   # only the apps whose queue was readable
    queue_errors: dict[str, Exception]
    torrents: dict[str, dict[str, Any]] | None  # by lower-case hash; None when qBittorrent was unreadable
    torrent_error: Exception | None
    downloads: list[Download]                 # downloads of the readable queues


def _result(value: Any) -> Any:
    if isinstance(value, BaseException) and not isinstance(value, Exception):
        raise value
    return value


async def read() -> Joined:
    """Read both queues and qBittorrent's torrents and join them. Never raises for an unreadable
    service: it is left out and its error kept."""
    *queue_results, torrent_result = await asyncio.gather(
        *(stack.queue(app) for app in APPS), stack.qbit_torrents(), return_exceptions=True)
    queues: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, Exception] = {}
    for app, res in zip(APPS, queue_results):
        res = _result(res)
        if isinstance(res, Exception):
            errors[app] = res
        else:
            queues[app] = res
    torrent_result = _result(torrent_result)
    torrents = None
    torrent_error = None
    if isinstance(torrent_result, Exception):
        torrent_error = torrent_result
    else:
        torrents = {(t.get("hash") or "").lower(): t for t in torrent_result}
    downloads = []
    for app, records in queues.items():
        for key, group in group_queue(records, app).items():
            dl = key.split(":", 1)[1]
            torrent = (torrents or {}).get(dl) if group[0].get("downloadId") else None
            downloads.append(Download(key, app, dl, group, torrent))
    return Joined(queues, errors, torrents, torrent_error, downloads)


# --------------------------------------------------------------------------
# verdicts and problems
# --------------------------------------------------------------------------

def instant_verdict(d: Download) -> str:
    """The verdict without the watch loop: error, missingFiles and stalledDL are stalled; otherwise
    what the states alone say (done, paused, waiting, importing, error), else progressing."""
    state = (d.torrent or {}).get("state")
    if state in INSTANT_STALLED:
        return "stalled"
    return health.state_status(qbit_state=state, tracked_status=d.tracked_status,
                               tracked_state=d.first.get("trackedDownloadState")) or "progressing"


@dataclass(frozen=True)
class View:
    downloads: list[Download]
    problems: list[dict[str, Any]]           # qBittorrent problems, in the status snapshot's problem shape
    queue_errors: dict[str, Exception]
    torrents_readable: bool

    def by_hash(self, torrent_hash: str) -> Download | None:
        h = (torrent_hash or "").lower()
        return next((d for d in self.downloads if d.has_hash and d.download_id == h), None)

    def by_key(self) -> dict[str, Download]:
        return {d.key: d for d in self.downloads}


def _torrent_problem(t: dict[str, Any], verdict_source: str) -> dict[str, Any]:
    state = t.get("state") or ""
    return {
        "id": f"qbittorrent:torrent:{t.get('hash')}",
        "service": "qBittorrent",
        "kind": "torrent",
        "severity": "error" if state in _ALWAYS else "warning",
        "title": t.get("name") or "(unnamed torrent)",
        "detail": f"{_TORRENT_PROBLEMS[state]} (state: {state}, {round((t.get('progress') or 0) * 100)}% done).",
        "link": None,
        "actions": [
            {"label": "Force recheck", "action": "qbit_recheck", "params": {"hash": t.get("hash")}},
            {"label": "Resume", "action": "qbit_resume", "params": {"hash": t.get("hash")}},
        ],
        "verdict_source": verdict_source,
    }


def judge(joined: Joined, watch: Mapping[str, Any]) -> View:
    """Give each download its verdict from the watch snapshot (or the instant rule with the loop
    off) and list qBittorrent's problems. A torrent in no queue (an orphan) gets the instant rule."""
    enabled = bool(watch.get("enabled"))
    verdicts = watch.get("verdicts") or {}
    downloads = []
    for d in joined.downloads:
        if enabled:
            v = verdicts.get(d.key) or {}
            downloads.append(replace(d, verdict=v.get("verdict") or "waiting", verdict_source="watch",
                                     why=v.get("why"), trackers_said=tuple(v.get("trackers_said") or ())))
        else:
            downloads.append(replace(d, verdict=instant_verdict(d), verdict_source="qbittorrent"))
    tracked = {d.download_id: d for d in downloads if d.has_hash}
    problems = []
    for h, t in (joined.torrents or {}).items():
        state = t.get("state")
        d = tracked.get(h)
        if d is None:          # an orphan: the instant rule, as with the loop off
            stalled, source = state in INSTANT_STALLED, "qbittorrent"
        else:
            stalled, source = d.stalled, d.verdict_source
        if state in _ALWAYS or (state == "stalledDL" and stalled):
            problems.append(_torrent_problem(t, source))
    return View(downloads, problems, dict(joined.queue_errors), joined.torrents is not None)


# The readers' join: (joined, monotonic time, services cache generation).
_cache: tuple[Joined, float, int] | None = None


async def view(watch: Mapping[str, Any], *, fresh: bool = False) -> View:
    """The downloads as status(), library(), problems() and the page show them. `watch` is the
    watch loop's snapshot (`watch.snapshot()`). The join is reused for the status snapshot's window
    unless `fresh` (a live read, which then refreshes the cache)."""
    global _cache
    gen = services.cache_generation()
    if (not fresh and _cache is not None and _cache[2] == gen
            and time.monotonic() - _cache[1] < services.STATUS_CACHE_SECONDS):
        joined = _cache[0]
    else:
        joined = await read()
        _cache = (joined, time.monotonic(), gen)
    return judge(joined, watch)
