"""The weekly Plex audit: no show in Plex without files behind it.

Plex keeps listing a show after its files are gone (a season deleted, a disk that failed, a folder
moved) until a library scan trashes the missing items and someone empties the trash. This pass does
both, and fixes the cause first. Every week (config.PLEX_AUDIT, started by the watch loop; one run
at a time, in the background, never blocking its two-minute passes):

1. Guards. The cloud mount is up, Plex and Sonarr answer, Plex has a TV library. Otherwise it stops
   and touches nothing: without the disk every show would look empty.
2. Sonarr rescans every series, so its file counts are what is on disk now (and the run waits for it).
3. Every Plex show is matched to its Sonarr series (tvdb, then tmdb id). One with no episode files
   is a ghost. If more than PLEX_AUDIT_MAX_GHOSTS (and PLEX_AUDIT_MAX_GHOST_PCT of Plex's shows) are
   ghosts at once, or the shows with files fell by a third since the last run, that is a disk
   problem, not clutter: it stops and alerts.
4. Each ghost is sorted:
     downloading   in Sonarr's queue: left alone
     requested     asked for through the MCP in the last 14 days: left to the watch loop's rescue
     wanted        monitored with aired episodes missing: Sonarr is told to search (at most
                   MAX_SEARCHES a run, only above the disk guard), because the files should exist
     empty         nothing wanted: seen once, it is only noted. Seen empty again six or more days
                   later, it is removed from Sonarr with delete_files=False, so no file is ever
                   touched, and with no import-list exclusion, so it can be requested again.
5. Plex scans each TV library, waits for the scan, and empties its trash. Then Plex is read again
   and any ghost still listed is reported.

Nothing written by strangers goes into an alert: only titles from Sonarr/Plex metadata through
`notify.safe_title`, fixed wording and numbers. The state is data/plex-audit.json.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from . import config, jsonstore, notify, requests_store, stack, watch

log = logging.getLogger("mediahub.ghosts")

STATE_PATH = config.ROOT / "data" / "plex-audit.json"
MIN_STRIKE_AGE = timedelta(days=6)    # empty on two audits at least this far apart
MAX_SEARCHES = 3                      # Sonarr searches started per run
MAX_REMOVALS = 10                     # series removed from Sonarr per run
WAIT_SECONDS = 900.0                  # for Sonarr's rescan, and for each Plex scan
POLL_SECONDS = 5.0
SCAN_SETTLE_SECONDS = 10.0            # Plex shows a scan in /activities only a moment after the request
MAX_ATTEMPTS = 3                      # a run that stopped for a passing reason is tried again, 2 h apart
RETRY_AFTER = timedelta(hours=2)
FILES_DROP = 0.67                     # shows with files fell below this share of the last run's: stop
LISTED = 6                            # titles named in one alert line

_lock = asyncio.Lock()
_task: asyncio.Task | None = None


class Abort(Exception):
    """The run stops before changing anything. `transient`: worth trying again in a couple of hours."""

    def __init__(self, reason: str, *, transient: bool = True):
        super().__init__(reason)
        self.reason, self.transient = reason, transient


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_state() -> dict[str, Any]:
    data = jsonstore.load(STATE_PATH, {})
    return data if isinstance(data, dict) else {}


def _save(state: dict[str, Any]) -> None:
    jsonstore.write_json(STATE_PATH, state)


# --------------------------------------------------------------------------
# pure helpers (unit-tested)
# --------------------------------------------------------------------------

def file_count(series: dict[str, Any]) -> int | None:
    """Episode files Sonarr holds for a series; None when it did not say (so unknown never means zero)."""
    n = (series.get("statistics") or {}).get("episodeFileCount")
    return n if isinstance(n, int) and not isinstance(n, bool) else None


def match_series(show: dict[str, Any], by_tvdb: dict[str, dict], by_tmdb: dict[str, dict]) -> dict | None:
    return (by_tvdb.get(show["tvdb"]) if show.get("tvdb") else None) \
        or (by_tmdb.get(show["tmdb"]) if show.get("tmdb") else None)


def too_many(ghosts: int, plex_shows: int) -> bool:
    """A disk problem rather than clutter: over the count limit and over the share of Plex's shows."""
    return ghosts > config.PLEX_AUDIT_MAX_GHOSTS and ghosts * 100 > plex_shows * config.PLEX_AUDIT_MAX_GHOST_PCT


def files_fell(previous: Any, now_count: int) -> bool:
    return isinstance(previous, int) and previous >= 5 and now_count < previous * FILES_DROP


def sort_ghost(series: dict[str, Any], *, queued: set[int], requested: set[int],
               missing_aired: bool) -> str:
    """downloading | requested | wanted | empty (see the module docstring)."""
    sid = series.get("id")
    if sid in queued:
        return "downloading"
    if sid in requested:
        return "requested"
    if series.get("monitored") and missing_aired:
        return "wanted"
    return "empty"


def removal_due(entry: dict[str, Any] | None, now: datetime) -> bool:
    """Seen empty on an earlier audit, and long enough ago."""
    seen = _parse((entry or {}).get("first_seen"))
    return bool(seen and now - seen >= MIN_STRIKE_AGE)


def retry_due(now: datetime | None = None) -> bool:
    st = load_state()
    last = _parse(st.get("last_run"))
    return bool(st.get("status") == "aborted" and st.get("retry") and int(st.get("attempts") or 0) < MAX_ATTEMPTS
                and last and (now or _now()) - last >= RETRY_AFTER)


# --------------------------------------------------------------------------
# reads
# --------------------------------------------------------------------------

async def _plex_shows(sections: list[dict]) -> list[dict[str, Any]]:
    out = []
    for sec in sections:
        for item in await stack.plex_library(sec["key"], 2):
            g = stack.plex_guids(item)
            out.append({"key": item.get("ratingKey"), "title": item.get("title") or "a show",
                        "section": sec["key"], "tvdb": g.get("tvdb"), "tmdb": g.get("tmdb")})
    return out


async def _wait_rescan(command: dict | None) -> None:
    cid = (command or {}).get("id")
    if cid is None:
        raise Abort("Sonarr did not start a rescan")
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        status = await stack.command_status("sonarr", cid)
        if status == "completed":
            return
        if status in ("failed", "aborted", "cancelled", "orphaned"):
            raise Abort("Sonarr's rescan did not finish")
        if time.monotonic() >= deadline:
            raise Abort("Sonarr's rescan took too long")
        await asyncio.sleep(POLL_SECONDS)


async def _scan_and_empty(section_key: str) -> bool:
    """Scan one library, wait for it, empty its trash. False when the scan never settled (the trash is
    then left alone: an unfinished scan has not looked at every folder)."""
    await stack.plex_scan(section_key)
    await asyncio.sleep(SCAN_SETTLE_SECONDS)
    deadline = time.monotonic() + WAIT_SECONDS
    while await stack.plex_scanning():
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(POLL_SECONDS)
    if not await asyncio.to_thread(watch.cloud_mount_ready):
        return False
    await stack.plex_empty_trash(section_key)
    return True


# --------------------------------------------------------------------------
# the audit
# --------------------------------------------------------------------------

async def _run(state: dict[str, Any], now: datetime) -> dict[str, Any]:
    if not await asyncio.to_thread(watch.cloud_mount_ready):
        raise Abort("the media mount is not ready")
    try:
        sections = [s for s in await stack.plex_sections() if s.get("type") == "show"]
    except Exception as exc:
        raise Abort(f"Plex is unreadable ({exc.__class__.__name__})") from exc
    if not sections:
        raise Abort("Plex has no TV library", transient=False)
    try:
        await _wait_rescan(await stack.command("sonarr", "RescanSeries"))
        shows = await _plex_shows(sections)
        series = await stack.series_list()
        queue = await stack.queue("sonarr")
    except Abort:
        raise
    except Exception as exc:
        raise Abort(f"Sonarr or Plex is unreadable ({exc.__class__.__name__})") from exc

    by_tvdb = {str(s["tvdbId"]): s for s in series if s.get("tvdbId")}
    by_tmdb = {str(s["tmdbId"]): s for s in series if s.get("tmdbId")}
    ghosts: dict[int, dict[str, Any]] = {}      # series id -> series
    with_files = 0
    matched: set[int] = set()
    for show in shows:
        s = match_series(show, by_tvdb, by_tmdb)
        count = file_count(s) if s else None
        if s is None or count is None or s["id"] in matched:
            continue
        matched.add(s["id"])
        if count == 0:
            ghosts[s["id"]] = s
        else:
            with_files += 1

    if too_many(len(ghosts), len(shows)):
        raise Abort(f"{len(ghosts)} of {len(shows)} Plex shows look empty at once; "
                    "that is a missing disk, not clutter. Nothing was changed", transient=False)
    if files_fell(state.get("with_files"), with_files):
        raise Abort(f"shows with files fell from {state.get('with_files')} to {with_files} since the last audit. "
                    "Nothing was changed", transient=False)

    queued = {r.get("seriesId") or (r.get("series") or {}).get("id") for r in queue}
    requested = {r.get("arr_id") for r in await requests_store.snapshot(now)
                 if r.get("app") == "sonarr" and r.get("type") == "tv"}

    async def sort(s: dict[str, Any]) -> str:
        missing = False
        if s.get("monitored") and s["id"] not in queued and s["id"] not in requested:
            eps = await stack.episodes(s["id"])
            missing = bool(watch.missing_episodes(eps, seasons=None, queued_ids=set(), now=now))
        return sort_ghost(s, queued=queued, requested=requested, missing_aired=missing)

    kinds: dict[str, list[dict]] = {"downloading": [], "requested": [], "wanted": [], "empty": []}
    for s in ghosts.values():
        kinds[await sort(s)].append(s)
    # A show that was empty last time is followed in Sonarr itself: once Plex's trash is emptied it no
    # longer shows up in Plex, so Plex alone would never give it its second sighting.
    by_id = {s["id"]: s for s in series}
    for key in (state.get("empty") or {}):
        s = by_id.get(int(key))
        if s is not None and s["id"] not in ghosts and file_count(s) == 0 and await sort(s) == "empty":
            kinds["empty"].append(s)

    report: dict[str, Any] = {
        "plex_shows": len(shows), "ghosts": len(ghosts), "searched": [], "wanted_waiting": [],
        "removed": [], "noted_empty": [], "downloading": [s["title"] for s in kinds["downloading"]],
        "requested": [s["title"] for s in kinds["requested"]], "plex_cleaned": [], "still_listed": []}

    # wanted: the files should exist, so look for them
    free = await stack.disk_free_gb()
    for s in kinds["wanted"]:
        if len(report["searched"]) < MAX_SEARCHES and free is not None and free >= config.DISK_GUARD_GB:
            await stack.command("sonarr", "SeriesSearch", seriesId=s["id"])
            report["searched"].append(s["title"])
        else:
            report["wanted_waiting"].append(s["title"])

    # empty: noted, then removed from Sonarr the next time (files are never touched)
    previous = state.get("empty") or {}
    empty: dict[str, Any] = {}
    for s in kinds["empty"]:
        key = str(s["id"])
        entry = previous.get(key) or {"first_seen": _iso(now)}
        entry["title"] = s["title"]
        if removal_due(previous.get(key), now) and len(report["removed"]) < MAX_REMOVALS:
            fresh = await stack.get_series(s["id"])
            stats = (fresh or {}).get("statistics") or {}
            if fresh and file_count(fresh) == 0 and not stats.get("sizeOnDisk"):
                await stack.delete_series(s["id"], delete_files=False)
                report["removed"].append(s["title"])
                continue
        empty[key] = entry
        if not previous.get(key):
            report["noted_empty"].append(s["title"])
    state["empty"] = empty

    # Plex: scan, empty the trash, then look again
    for sec in sections:
        try:
            if await _scan_and_empty(sec["key"]):
                report["plex_cleaned"].append(sec.get("title") or "TV")
        except Exception as exc:
            log.warning("plex audit: scan of a library failed: %s", exc.__class__.__name__)
    ids = {(g.get("tvdbId"), g.get("tmdbId")) for g in ghosts.values()}
    tvdb = {str(a) for a, _ in ids if a}
    tmdb = {str(b) for _, b in ids if b}
    try:
        for show in await _plex_shows(sections):
            if (show.get("tvdb") in tvdb) or (show.get("tmdb") in tmdb):
                report["still_listed"].append(show["title"])
    except Exception as exc:
        log.warning("plex audit: re-read failed: %s", exc.__class__.__name__)
    state["with_files"] = with_files
    return report


def _names(titles: list[str]) -> str:
    shown = ", ".join(notify.safe_title(t) for t in titles[:LISTED])
    return shown + (f" and {len(titles) - LISTED} more" if len(titles) > LISTED else "")


def alert_for(report: dict[str, Any]) -> notify.Alert | None:
    """One alert line, or None when the audit found nothing to say (an empty week is silent)."""
    parts = []
    if report["searched"]:
        parts.append(f"searching for missing files: {_names(report['searched'])}")
    if report["wanted_waiting"]:
        parts.append(f"missing files, search held back (disk guard or weekly limit): {_names(report['wanted_waiting'])}")
    if report["removed"]:
        parts.append(f"removed from Sonarr (no files, nothing wanted; can be requested again): {_names(report['removed'])}")
    if report["noted_empty"]:
        parts.append(f"empty, will be removed from Sonarr next audit: {_names(report['noted_empty'])}")
    if report["still_listed"]:
        parts.append(f"still listed in Plex without files, check Plex: {_names(report['still_listed'])}")
    if not parts:
        return None
    return notify.Alert("plex_audit", "Plex audit", "; ".join(parts) + ".")


async def audit(now: datetime | None = None) -> dict[str, Any]:
    """One audit. Never raises; returns the report (or {"aborted": reason}) and saves the state."""
    now = now or _now()
    async with _lock:
        state = load_state()
        state["last_run"] = _iso(now)
        try:
            report = await _run(state, now)
        except Abort as stop:
            state.update(status="aborted", reason=stop.reason, retry=stop.transient,
                         attempts=int(state.get("attempts") or 0) + 1)
            _save(state)
            log.warning("plex audit stopped: %s", stop.reason)
            if not stop.transient or state["attempts"] >= MAX_ATTEMPTS:
                await notify.send([notify.Alert("plex_audit", "Plex audit",
                                                f"stopped: {stop.reason}.")])
            return {"aborted": stop.reason}
        except Exception as exc:
            state.update(status="aborted", reason=f"crashed ({exc.__class__.__name__})", retry=True,
                         attempts=int(state.get("attempts") or 0) + 1)
            _save(state)
            log.exception("plex audit crashed")
            return {"aborted": state["reason"]}
        state.update(status="ok", reason=None, retry=False, attempts=0, last_ok=_iso(now),
                     last={k: (v if isinstance(v, int) else len(v)) for k, v in report.items()})
        _save(state)
        alert = alert_for(report)
        if alert:
            await notify.send([alert])
        return report


def spawn(now: datetime | None = None) -> bool:
    """Start an audit in the background unless one is running. Returns whether it started."""
    global _task
    if _task is not None and not _task.done():
        return False
    _task = asyncio.get_running_loop().create_task(audit(now))
    return True
