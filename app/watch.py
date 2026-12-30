"""Background loop that keeps downloads and requests moving. Fixed rules; never calls an LLM.

Every two minutes it:

1. Reads the downloads (app/downloads.py: the Sonarr/Radarr queues grouped by
   download, since a season pack is one torrent but many queue records, joined
   with qBittorrent) and classifies each one. That download verdict is kept in
   the state file and published in snapshot()["verdicts"], where status(),
   library() and problems() read it.
2. Rechecks a nearly-finished stall once. A stalled download is otherwise left alone, with its progress,
   for health.SWAP_AFTER (less if it never received anything): sharers come and go. Only then, or when it is
   in error, is it swapped for a healthier release (season search for packs), at most MAX_SWAPS times per
   title in TITLE_WINDOW, however many torrents that title goes through.
   A torrent in missingFiles whose files are on disk (qBittorrent started before the media
   mount was up) is started again first, then rechecked, before it counts as dead.
3. Rescues requests made through the MCP (data/requests.json) that never
   grabbed anything: one search per pass, attempts per movie/season/episode
   with backoff, then escalation. Only once that app's queue and qBittorrent were both loaded
   on the previous pass too, and never for a target whose grab is still in qBittorrent.
4. Escalates what it cannot fix, a stall only after ALERT_AFTER: a problem the agent can see, and one alert
   per title in TITLE_WINDOW on the configured channel.
   A download that crawls (under 0.1 MB/s on average for 12 hours) is flagged the same way, once, and
   otherwise left alone.
5. Holds everything when it is the connection that is down: downloads that all stopped together are not
   each swapped for another release. One problem, one alert, and their stall clocks start again afterwards.
6. Says why each stuck download is stuck (health.why_stuck), and once a day brings the leaving-soon
   collection in Plex up to date (app/leaving.py).

Release choice (swap and rescue) goes through releases.find_releases, the same search and
ranking the releases/search tools use: health.py's filters (junk, size, archives, language) and a
score weighted by each indexer's import/fail track record. With a TypeSafe key, a classifier (app/jev.py)
can also refuse a release whose name is something else.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Collection
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import config, downloads, health, ids, jsonstore, leaving, notify, releases, requests_store, stack
from .scope import Episodes, Scope, Seasons

log = logging.getLogger("mediahub.watch")

POLL_SECONDS = 120
UNGRABBED = timedelta(minutes=60)        # let *arr's own search on add run first
EMPTY_SEARCH_WAIT = timedelta(hours=24)  # after a swap search found nothing better
SEARCH_COOLDOWN = timedelta(seconds=60)
MAX_SWAPS = 2                            # per title (a movie, a season pack, an episode) in TITLE_WINDOW
TITLE_WINDOW = timedelta(days=7)
ALERT_AFTER = timedelta(hours=72)        # a stall that can't be swapped is worth an alert after this long
MAX_ACTIONS = 20
BACKOFF = [timedelta(hours=1), timedelta(hours=6), timedelta(hours=24)]
MAX_ATTEMPTS = len(BACKOFF)
LOST_ALERT = timedelta(minutes=30)       # a connection lost for this long is worth an alert
LEAVING_EVERY = timedelta(hours=24)
LEAVING_RETRY = timedelta(hours=1)

STATE_PATH = config.ROOT / "data" / "watch-state.json"
MEDIA_ROOT = Path("/media")
TRYING = frozenset({"downloading", "forcedDL", "stalledDL", "metaDL", "forcedMetaDL"})   # wants data now
STUCK = frozenset({"stalled", "error", "almost_done_stalled"})
LOST = "The internet or VPN connection seems to be down."
MISSING_STEPS = ("resume", "recheck")    # for a missingFiles torrent: in this order, one per pass


# --------------------------------------------------------------------------
# the media mount
# --------------------------------------------------------------------------

def cloud_mount_ready() -> bool:
    """False only when CLOUD_SENTINEL is set (compose/cloud.yml) and the merged mount is not there."""
    if not config.CLOUD_SENTINEL:
        return True
    try:
        return Path(config.CLOUD_SENTINEL).is_file()
    except OSError:  # a dead FUSE mount: "transport endpoint is not connected"
        return False


def torrent_files_exist(torrent: dict[str, Any]) -> bool:
    """True when this torrent's content is on disk (the file, or a folder that is not empty).

    The path holds a name written by a stranger, so one that does not resolve to a place strictly
    inside MEDIA_ROOT is False. Also False when qBittorrent's paths are not ours (your own apps,
    MEDIAHUB_STACK=core)."""
    raw = str(torrent.get("content_path") or "").strip()
    if not raw:
        return False
    try:
        root = MEDIA_ROOT.resolve()
        path = Path(raw).resolve()
        if root not in path.parents:
            return False
        if path.is_dir():
            return any(path.iterdir())
        return path.is_file() or path.with_name(path.name + ".!qB").is_file()
    except OSError:
        return False


# --------------------------------------------------------------------------
# pure helpers (unit-tested)
# --------------------------------------------------------------------------

def _aired(ep: dict[str, Any], now: datetime) -> bool:
    air = ep.get("airDateUtc") or ep.get("airDate")
    if not air:
        return False
    try:
        when = datetime.fromisoformat(str(air).replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when <= now


def missing_episodes(episodes: list[dict[str, Any]], *, seasons: list[int] | None,
                     queued_ids: set[int], now: datetime) -> list[dict[str, Any]]:
    wanted = set(seasons) if seasons else None
    found = []
    for ep in episodes:
        if not ep.get("monitored") or ep.get("hasFile") or ep.get("id") in queued_ids:
            continue
        season = ep.get("seasonNumber")
        if wanted is not None and season not in wanted:
            continue
        if season == 0 and (wanted is None or 0 not in wanted):
            continue
        if not _aired(ep, now):
            continue
        found.append(ep)
    found.sort(key=lambda e: (e.get("seasonNumber") or 0, e.get("episodeNumber") or 0))
    return found


def rescue_targets(request: dict[str, Any], *, movie: dict | None, episodes: list[dict],
                   queued_movies: set[int], queued_episodes: set[int],
                   now: datetime) -> list[str]:
    """Target ids still needing a grab for one request, in search order.

    A season with nothing on disk and nothing queued is one season target
    (pack search); otherwise each missing aired episode is its own target.
    """
    if request.get("type") == "movie":
        if not movie or movie.get("hasFile") or movie.get("id") in queued_movies:
            return []
        available = movie.get("isAvailable") or movie.get("status") in ("inCinemas", "released")
        return [ids.make("m", "radarr", movie["id"])] if available else []
    out: list[str] = []
    sid = request.get("arr_id")
    scope = Scope.from_row(request)
    for season in scope.seasons:
        in_season = [e for e in episodes if e.get("seasonNumber") == season]
        if isinstance(scope, Episodes):  # an episode-level request never becomes a season pack search
            wanted = [e for e in in_season if scope.covers(season, e.get("episodeNumber"))]
            out.extend(ids.make("e", "sonarr", e["id"])
                       for e in missing_episodes(wanted, seasons=[season], queued_ids=queued_episodes, now=now))
            continue
        missing = missing_episodes(in_season, seasons=[season], queued_ids=queued_episodes, now=now)
        if not missing:
            continue
        untouched = all(not e.get("hasFile") and e.get("id") not in queued_episodes
                        for e in in_season if _aired(e, now))
        if untouched and len(missing) > 1:
            out.append(ids.make("s", "sonarr", sid, season))
        else:
            out.extend(ids.make("e", "sonarr", e["id"]) for e in missing)
    return out


def attempt_due(att: dict[str, Any] | None, now: datetime) -> str:
    """'go', 'wait' or 'exhausted' for one rescue target."""
    if not att:
        return "go"
    if int(att.get("count") or 0) >= MAX_ATTEMPTS:
        return "exhausted"
    nxt = _parse_iso(att.get("next_at"))
    return "wait" if nxt and nxt > now else "go"


def record_attempt(att: dict[str, Any] | None, now: datetime) -> dict[str, Any]:
    """An empty search: count it and schedule the next try."""
    att = dict(att or {})
    n = int(att.get("count") or 0) + 1
    att["count"] = n
    att["last_at"] = _iso(now)
    if n < MAX_ATTEMPTS:
        att["next_at"] = _iso(now + BACKOFF[n - 1])
    else:
        att["next_at"] = None
    return att


# --------------------------------------------------------------------------
# state (written only by the loop)
# --------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _parse_iso(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def load_state() -> dict[str, Any]:
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("items", {})
            data.setdefault("actions", [])
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"items": {}, "last_search_at": None, "actions": [], "last_run": None, "last_error": None}


def save_state(state: dict[str, Any]) -> None:
    jsonstore.write_json(STATE_PATH, state)


def _log_action(state: dict[str, Any], title: str, action: str, detail: str) -> None:
    state.setdefault("actions", []).insert(0, {"at": _iso(_now()), "title": title,
                                                "action": action, "detail": detail})
    del state["actions"][MAX_ACTIONS:]
    log.info("%s %s — %s", action, title, detail)


def _problem(target_id: str | None, title: str, detail: str, severity: str = "warning") -> dict[str, Any]:
    return {"id": f"watch:{target_id or title}", "service": "Watch", "kind": "watch",
            "severity": severity, "title": title, "detail": detail, "link": None,
            "actions": [], "target_id": target_id}


def _title_key(d: downloads.Download) -> str:
    """What a download is for, the same for every torrent tried for it. Swaps and alerts are counted by it."""
    r0 = d.first
    if d.app == "radarr":
        return f"radarr:{r0['movieId']}" if r0.get("movieId") else d.key
    if len(d.records) > 1 and r0.get("seriesId"):
        return f"sonarr:{r0['seriesId']}:s{(r0.get('episode') or {}).get('seasonNumber')}"
    return f"sonarr:e{r0['episodeId']}" if r0.get("episodeId") else d.key


def _title_log(state: dict[str, Any], key: str) -> dict[str, Any]:
    return state.setdefault("titles", {}).setdefault(key, {"swaps": [], "alerted_at": None})


def _prune_titles(state: dict[str, Any], now: datetime) -> None:
    """Forget swaps and alerts older than TITLE_WINDOW, so a title gets its swaps back."""
    def recent(value: Any) -> bool:
        at = _parse_iso(value)
        return bool(at and now - at < TITLE_WINDOW)

    keep = {}
    for key, row in (state.get("titles") or {}).items():
        row = {"swaps": [s for s in row.get("swaps") or [] if recent(s)],
               "alerted_at": row.get("alerted_at") if recent(row.get("alerted_at")) else None}
        if row["swaps"] or row["alerted_at"]:
            keep[key] = row
    state["titles"] = keep


def _pause_clock(item: dict[str, Any], away: timedelta, now: datetime) -> None:
    """Leave `away` out of the time since the download last received data."""
    last = _parse_iso(item.get("last_progress_at")) or now
    item["last_progress_at"] = _iso(min(now, last + away))


def _alert_once(log_row: dict[str, Any], alert: notify.Alert, now: datetime) -> None:
    """One alert per title in TITLE_WINDOW, whichever torrent it is about."""
    if not log_row.get("alerted_at"):
        log_row["alerted_at"] = _iso(now)
        _ALERTS.append(alert)


def _prune_items(state: dict[str, Any], seen: set[str], now: datetime) -> None:
    keep = {}
    for key, row in (state.get("items") or {}).items():
        last = _parse_iso(row.get("last_seen")) or _parse_iso(row.get("first_seen")) or now
        if key in seen or now - last < timedelta(days=3):
            keep[key] = row
    state["items"] = keep


# --------------------------------------------------------------------------
# snapshot for the page and the MCP
# --------------------------------------------------------------------------

_lock = asyncio.Lock()          # guards one pass and its state file
_public: dict[str, Any] = {"enabled": False, "last_run": None, "last_error": None,
                           "actions": [], "counts": {}, "problems": [], "verdicts": {}}
_public_lock = asyncio.Lock()   # short; never held across network I/O


def verdicts(state: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Each judged download's latest verdict, when it was given and why it is stuck if it is, keyed "<app>:<download id>"
    (downloads.Download.key). The downloads view reads them from the snapshot."""
    return {key: {"verdict": row["verdict"], "at": row.get("verdict_at"),
                  **{k: row[k] for k in ("why", "trackers_said") if row.get(k)}}
            for key, row in (state.get("items") or {}).items() if row.get("verdict")}


async def _publish(state: dict[str, Any], counts: dict[str, int], problems: list[dict[str, Any]]) -> None:
    async with _public_lock:
        _public.update({"enabled": config.WATCH_ENABLED, "last_run": state.get("last_run"),
                        "last_error": state.get("last_error"),
                        "actions": list(state.get("actions") or []),
                        "counts": counts, "problems": problems, "verdicts": verdicts(state)})


async def snapshot() -> dict[str, Any]:
    async with _public_lock:
        out = deepcopy(_public)
    out["enabled"] = config.WATCH_ENABLED
    return out


# --------------------------------------------------------------------------
# the pass
# --------------------------------------------------------------------------

async def tick(now: datetime | None = None, *, rescue_apps: Collection[str] | None = None) -> set[str]:
    """One pass. Only `rescue_apps`' requests are rescued (None: every app's). Returns the apps whose
    queue and qBittorrent were both loaded, which is what the next pass's `rescue_apps` should be."""
    now = now or _now()
    loaded: set[str] = set()
    async with _lock:
        state = load_state()
        counts: dict[str, int] = {}
        problems: list[dict[str, Any]] = []
        try:
            counts, problems = await _run_pass(state, now, rescue_apps=rescue_apps, loaded=loaded)
            state["last_error"] = None
        except Exception as exc:
            loaded = set()
            log.exception("watch pass failed")
            state["last_error"] = str(exc) or exc.__class__.__name__
        state["last_run"] = _iso(now)
        save_state(state)
        await _publish(state, counts, problems)
    return loaded


class _Slot:
    """One indexer search per pass, and not more often than SEARCH_COOLDOWN."""

    def __init__(self, state: dict[str, Any], now: datetime):
        last = _parse_iso(state.get("last_search_at"))
        self.free = not (last and now - last < SEARCH_COOLDOWN)
        self.state, self.now = state, now

    def take(self) -> bool:
        if not self.free:
            return False
        self.free = False
        self.state["last_search_at"] = _iso(self.now)
        return True


async def _recover_missing_files(state: dict[str, Any], torrents: dict[str, dict[str, Any]]) -> set[str]:
    """Bring back torrents that qBittorrent calls missingFiles although their files are on disk: it
    started before the media mount was up, and it never looks again by itself. Returns the hashes
    acted on this pass; they are being checked, not dead, so they must not be swapped.

    A start makes qBittorrent compare the files with its saved state without reading them. If it
    still says missingFiles on the next pass, one full recheck. After that the torrent is an error
    like any other. A torrent the owner had paused also starts: missingFiles hides the pause."""
    tried = state.setdefault("missing_recovery", {})   # hash -> how many MISSING_STEPS were taken
    for h in list(tried):
        qstate = (torrents.get(h) or {}).get("state") or ""
        if qstate != "missingFiles" and not qstate.startswith("checking"):
            del tried[h]
    recovering: set[str] = set()
    for h, t in torrents.items():
        taken = int(tried.get(h) or 0)
        if t.get("state") != "missingFiles" or taken >= len(MISSING_STEPS):
            continue
        if not await asyncio.to_thread(torrent_files_exist, t):
            continue
        step, title = MISSING_STEPS[taken], t.get("name") or h
        tried[h] = taken + 1
        recovering.add(h)
        try:
            await _qbit(step, h)
            _log_action(state, title, f"missing-files-{step}", "qBittorrent lost its files, but they are on disk")
        except Exception as exc:
            log.warning("missingFiles %s failed for %s: %s", step, title, exc)
            _log_action(state, title, f"missing-files-{step}-failed", exc.__class__.__name__)
    return recovering


async def _connection_lost(state: dict[str, Any], torrents: dict[str, dict[str, Any]], now: datetime,
                           problems: list[dict[str, Any]]) -> bool:
    """True while it is the connection that is down, not the torrents (health.stopped_together, or
    qBittorrent says "disconnected" and nothing moves). When it comes back every stall clock starts again."""
    ts = now.timestamp()
    moved = {h: int(t.get("last_activity") or 0) for h, t in torrents.items()}
    trying = [h for h, t in torrents.items() if t.get("state") in TRYING]
    peers = sum(int(t.get("num_seeds") or 0) + int(t.get("num_leechs") or 0) for t in torrents.values())
    last = max(moved.values(), default=0) or None
    # A torrent that never received anything says nothing about the connection.
    waiting = [moved[h] for h in trying if moved[h] and int(torrents[h].get("downloaded") or 0) > 0]
    lost = health.stopped_together(waiting, last, peers, ts)
    if not lost and trying and not peers and ts - (last or 0) >= health.LOST_AFTER_S:
        try:
            lost = await stack.qbit_connection() == "disconnected"
        except Exception as exc:
            log.warning("qBittorrent connection status unreadable: %s", exc.__class__.__name__)
    if not lost:
        if state.pop("lost_since", None):
            state.pop("lost_alerted", None)
            for item in (state.get("items") or {}).values():
                item.update(last_progress_at=_iso(now), dead_since=None)
            _log_action(state, "Downloads", "connection-back", "Stall clocks started again")
        return False
    since = _parse_iso(state.setdefault("lost_since", _iso(now))) or now
    problems.append(_problem(None, "Connection", "All downloads stopped together. " + LOST
                             + " Nothing is swapped or searched until it is back.", "error"))
    if now - since >= LOST_ALERT and not state.get("lost_alerted"):
        state["lost_alerted"] = True
        _ALERTS.append(notify.Alert("connection_lost", "All downloads",
                                    "They stopped together. " + LOST + " Nothing is being replaced."))
    return True


async def _run_pass(state: dict[str, Any], now: datetime, *, rescue_apps: Collection[str] | None = None,
                    loaded: set[str] | None = None) -> tuple[dict[str, int], list[dict[str, Any]]]:
    """`rescue_apps` as in tick; `loaded` is filled with what tick returns."""
    counts = {"progressing": 0, "stalled": 0, "waiting": 0, "grace": 0, "paused": 0,
              "error": 0, "importing": 0, "done": 0, "other": 0}
    problems: list[dict[str, Any]] = []
    if not await asyncio.to_thread(cloud_mount_ready):
        # Without the mount every file looks missing. Judge, swap and grab nothing.
        log.warning("media mount not ready (%s missing), skipping this pass", config.CLOUD_SENTINEL)
        problems.append(_problem(None, "Cloud mount", "Not ready; downloads not checked this pass."))
        return counts, problems
    joined = await downloads.read()
    for app, exc in joined.queue_errors.items():
        # Unknown queue: neither judge its downloads nor rescue its
        # requests (we cannot tell what is already downloading).
        log.warning("%s queue unreadable: %s", app, exc)
    queues, torrents = joined.queues, joined.torrents
    if torrents is None:
        # Without qBittorrent every download would look lost. Judge nothing.
        exc = joined.torrent_error
        log.warning("qBittorrent unreadable, skipping downloads this pass: %s", exc)
        problems.append(_problem(None, "qBittorrent", f"Unreadable ({exc.__class__.__name__}); "
                                 "downloads not checked this pass."))
    recovering = await _recover_missing_files(state, torrents) if torrents else set()
    lost = await _connection_lost(state, torrents, now, problems) if torrents else False
    tracks: dict[str, dict] = {}
    for app in ("sonarr", "radarr"):
        try:
            tracks[app] = await stack.indexer_track_record(app)
        except Exception:
            tracks[app] = {}

    _prune_titles(state, now)
    slot = _Slot(state, now)
    seen: set[str] = set(state.get("items") or {}) if torrents is None else set()
    for d in (joined.downloads if torrents is not None else ()):  # only readable apps
        seen.add(d.key)
        if d.torrent and d.download_id in recovering:
            # Being checked, and its stall clock starts again: the time it was lost is not a stall.
            d = replace(d, torrent={**d.torrent, "state": "checkingResumeData"})
            if d.key in state["items"]:
                state["items"][d.key].update(last_progress_at=_iso(now), dead_since=None)
        status = await _handle_download(state, d, tracks[d.app], now, problems, slot, lost)
        counts[status if status in counts else "other"] += 1
    _prune_items(state, seen, now)

    # After a restart an app or qBittorrent can answer before it has its downloads, and then everything
    # looks "never grabbed". So both must have been loaded on the previous pass as well (rescue_apps).
    if torrents is not None and not any(t.get("state") == "checkingResumeData" for t in torrents.values()):
        if loaded is not None:
            loaded.update(queues)
        ready = {app: q for app, q in queues.items() if rescue_apps is None or app in rescue_apps}
        if not lost:
            await _rescue_requests(state, ready, torrents, tracks, now, problems, slot)
    await _weekly(state, now)
    await _leaving_soon(state, now)
    if _ALERTS:
        busy = sum(v for k, v in counts.items() if k not in ("done",))
        try:
            free = await stack.disk_free_gb()
        except Exception:
            free = None
        line = f"{busy} download(s) active, {len(problems)} problem(s), disk free {free} GB"
        await notify.send(list(_ALERTS), line)
        _ALERTS.clear()
    return counts, problems


_ALERTS: list[notify.Alert] = []

_DAYS = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}


def weekly_due(spec: str, local_now: datetime, last_fired: str | None) -> str | None:
    """'SUN 10:00' → the date string to record if it should fire now, else None.

    Fires once per week, at or after the given local time on that weekday (so a
    pass that runs late, or after a restart, still fires the same day).
    """
    try:
        day, hhmm = spec.split()
        hh, mm = (int(x) for x in hhmm.split(":"))
        wd = _DAYS[day.upper()[:3]]
    except (ValueError, KeyError):
        return None
    if local_now.weekday() != wd or (local_now.hour, local_now.minute) < (hh, mm):
        return None
    today = local_now.strftime("%Y-%m-%d")
    return None if last_fired == today else today


async def _weekly(state: dict[str, Any], now: datetime) -> None:
    """Sunday cleanup suggestion and Friday picks, as alerts to the media bot."""
    local = now.astimezone()
    fired = state.setdefault("weekly", {})
    due = weekly_due(config.WEEKLY_CLEANUP, local, fired.get("cleanup"))
    if due:
        fired["cleanup"] = due
        try:
            from . import tools
            out = await tools.cleanup_candidates()
            cands = out.get("candidates") or []
            if cands:
                top = ", ".join(f"{notify.safe_title(c['title'])}"
                                + (f" S{','.join(map(str, c['seasons']))}" if c.get("seasons") else "")
                                + f" ({c['size_gb']} GB)" for c in cands[:6])
                _ALERTS.append(notify.Alert(
                    "weekly_cleanup", "Weekly cleanup",
                    f"Could free {out.get('total_gb')} GB (disk free {out.get('disk_free_gb')} GB): {top}."))
        except Exception as exc:
            log.warning("weekly cleanup suggestion failed: %s", exc)
    from . import ghosts   # ghosts uses this module's mount check and missing_episodes
    due = weekly_due(config.PLEX_AUDIT, local, fired.get("plex_audit"))
    if due:
        fired["plex_audit"] = due
        ghosts.spawn(now)
    elif ghosts.retry_due(now):    # the last audit stopped for a passing reason (mount, Plex or Sonarr down)
        ghosts.spawn(now)
    due = weekly_due(config.WEEKLY_PICKS, local, fired.get("picks"))
    if due:
        fired["picks"] = due
        _ALERTS.append(notify.Alert("weekly_picks", "Weekly picks",
                                    config.personalise("Time for {owner}'s 3 weekly picks.")))


async def _leaving_soon(state: dict[str, Any], now: datetime) -> None:
    """Once a day, or an hour after a try that failed."""
    due = _parse_iso(state.get("leaving_next_at"))
    if (due and now < due) or not leaving.active():
        return
    try:
        counts = await leaving.sync()
        state["leaving_next_at"] = _iso(now + LEAVING_EVERY)
        if any(counts.values()):
            _log_action(state, "Leaving soon", "plex-collection",
                        f"{counts['added']} title(s) added, {counts['removed']} taken out")
    except Exception as exc:
        state["leaving_next_at"] = _iso(now + LEAVING_RETRY)
        log.warning("leaving-soon collection not updated: %s", exc)


async def _why(torrent: dict[str, Any] | None) -> tuple[str, list[str]]:
    trackers: list[dict[str, Any]] = []
    if torrent:
        try:
            trackers = await stack.qbit_trackers(torrent["hash"])
        except Exception as exc:
            log.warning("trackers unreadable: %s", exc.__class__.__name__)
    return health.why_stuck(torrent, trackers)


def _check_slow(item: dict[str, Any], status: str, downloaded: int, target: str | None, title: str, shown: str,
                idle: timedelta, now: datetime, problems: list[dict[str, Any]], log_row: dict[str, Any]) -> None:
    """Flag a download that moves but crawls: a problem while it lasts, one alert. No swap.
    Only a progressing one is timed: waiting, paused and stalled are something else."""
    if status != "progressing":
        item["slow_since"] = None
        return
    since, base, average = health.slow_window(
        item.get("slow_since"), int(item.get("slow_bytes") or 0), now_ts=now.timestamp(), downloaded=downloaded,
        idle_s=idle.total_seconds())
    item["slow_since"], item["slow_bytes"] = since, base
    if average is None:
        return
    detail = (f"Very slow: {average / 1e6:.2f} MB/s on average for the last "
              f"{(now.timestamp() - since) / 3600:.0f} hours.")
    problems.append(_problem(target, title, detail + " Not swapped."))
    if not item.get("slow_alerted_at"):
        item["slow_alerted_at"] = _iso(now)
        _alert_once(log_row, notify.Alert("slow_download", shown, detail), now)


async def _handle_download(state, d: downloads.Download, track, now, problems, slot, lost: bool = False) -> str:
    app, key, group, torrent = d.app, d.key, d.records, d.torrent
    r0 = d.first
    title = r0.get("title") or "(untitled)"   # release name: problems/MCP only (fenced there)
    shown = d.title
    dl = d.download_id if d.has_hash else ""
    target = d.target_id if dl else None
    item = state["items"].setdefault(key, {"first_seen": _iso(now), "last_bytes": 0,
                                           "last_progress_at": _iso(now),
                                           "recheck_tried": False, "dead_since": None,
                                           "import_alerted": False})
    log_row = _title_log(state, _title_key(d))
    unseen = now - (_parse_iso(item.get("last_seen")) or now)
    idle = unseen if unseen > 3 * timedelta(seconds=POLL_SECONDS) else timedelta(0)   # the loop was not running
    if idle:
        # The PC or the stack was off: nothing could download, so that time does not count. (The clock is not
        # started again: on a PC that is off every night, a dead download would never be replaced.)
        _pause_clock(item, idle, now)
        item["dead_since"] = None
    item["last_seen"] = _iso(now)
    if ((r0.get("trackedDownloadStatus") or "").lower() in ("warning", "error")
            and (r0.get("trackedDownloadState") or "") in ("importPending", "importBlocked", "importFailed", "failedPending")
            and not item.get("import_alerted")):
        item["import_alerted"] = True
        _ALERTS.append(notify.Alert("import_failed", shown,
                                    f"{'Sonarr' if app == 'sonarr' else 'Radarr'} could not import it."))
    size, left = d.size, d.sizeleft
    downloaded = int(torrent.get("downloaded") or 0) if torrent else max(0, size - left)
    if downloaded > int(item.get("last_bytes") or 0):
        item["last_progress_at"] = _iso(now)
    item["last_bytes"] = downloaded

    added_at = _parse_iso(r0.get("added"))
    qstate, dlspeed = None, 0
    percent = round((size - left) / size * 100, 1) if size else 0.0
    if torrent:
        qstate = torrent.get("state")
        dlspeed = int(torrent.get("dlspeed") or 0)
        percent = round(float(torrent.get("progress") or 0) * 100, 1)
        if torrent.get("added_on"):
            added_at = datetime.fromtimestamp(int(torrent["added_on"]), tz=timezone.utc)
    elif dl:
        start = added_at or _parse_iso(item.get("first_seen")) or now
        if now - start >= health.GRACE:
            qstate = "error"  # lost from qBittorrent

    status = health.classify_download(
        qbit_state=qstate,
        tracked_status=d.tracked_status,
        tracked_state=r0.get("trackedDownloadState"), dlspeed=dlspeed, percent=percent,
        added_at=added_at, last_progress_at=_parse_iso(item.get("last_progress_at")), now=now)

    if torrent and status not in ("stalled", "error", "almost_done_stalled"):
        dead, since = health.swarm_dead(
            torrent, now_ts=now.timestamp(),
            first_seen_ts=(added_at or _parse_iso(item["first_seen"]) or now).timestamp(),
            dead_since_ts=item.get("dead_since"))
        item["dead_since"] = since
        if dead:
            status = "almost_done_stalled" if percent >= health.ALMOST_DONE else "stalled"
    if status in ("waiting", "paused") and qstate != "metaDL" and not idle:
        _pause_clock(item, unseen, now)      # queued behind others: it was not trying
    # The download verdict that status(), library() and problems() show (published by _publish).
    item["verdict"], item["verdict_at"] = status, _iso(now)
    item["why"], item["trackers_said"] = None, []
    if status in STUCK:
        item["why"], item["trackers_said"] = (LOST, []) if lost else await _why(torrent)
    _check_slow(item, status, downloaded, target, title, shown, idle, now, problems, log_row)
    if lost and status in STUCK:
        return "stalled"    # no release would do better, and a recheck would not help

    if status == "almost_done_stalled" and not item.get("recheck_tried") and torrent:
        # One try only, whether or not it works: a failing call must not repeat every pass.
        item["recheck_tried"] = True
        item["last_progress_at"] = _iso(now)
        item["dead_since"] = None
        try:
            await _qbit("resume", torrent["hash"])
            await _qbit("recheck", torrent["hash"])
            _log_action(state, title, "recheck", f"{percent:.0f}% done, stalled — resume + force recheck")
        except Exception as exc:
            log.warning("recheck failed for %s: %s", title, exc)
            _log_action(state, title, "recheck-failed", exc.__class__.__name__)
        return "stalled"

    if status not in STUCK:
        return status

    broken = status == "error"      # waiting does not mend an error
    waited = now - (_parse_iso(item.get("last_progress_at")) or now)
    patience = health.swap_patience(downloaded)
    if not broken and waited < patience:
        item["why"] += (f" Kept as it is, nothing to do: sharers come and go. MediaHub looks for another copy "
                        f"after {patience.total_seconds() / 3600:.0f} hours without data.")
        return "stalled"
    overdue = broken or waited >= ALERT_AFTER
    if len(log_row["swaps"]) >= MAX_SWAPS:
        detail = f"Still stuck after {MAX_SWAPS} swaps."
    else:
        empty_at = _parse_iso(item.get("empty_search_at"))
        if not (empty_at and now - empty_at < EMPTY_SEARCH_WAIT):
            if not slot.take():
                return "stalled"
            if await _swap(state, item, log_row, app, dl, target, group, torrent, title, track, broken, now, problems):
                return "stalled"
        detail = item.get("empty_detail") or NOTHING_BETTER
    if overdue:
        problems.append(_problem(target, title, f"{detail} {item['why']} Needs a decision.", "error"))
        _alert_once(log_row, notify.Alert("stuck_download", shown, f"{detail} {item['why']}"), now)
    else:
        item["why"] += " Kept as it is, nothing to do: MediaHub goes on waiting for sharers."
    return "stalled"


NOTHING_BETTER = "Stalled, and no healthier release passed the filters."


def _nothing_better(found: releases.Found) -> str:
    """Our words for an empty swap search. For a season pack, say when only parts of it are to be had: the
    loop won't trade a season for an episode, but the owner may want to."""
    parts = sum(1 for r in found.rejected if {kind for kind, _ in r["why"]} == {"part"})
    return NOTHING_BETTER if not parts else (
        f"Stalled, and no healthier release has the whole season. {parts} healthy release(s) have part of it.")


async def _qbit(path: str, torrent_hash: str) -> None:
    if path == "resume":
        await stack.qbit_resume(torrent_hash)
    else:
        await stack.qbit_recheck(torrent_hash)


async def _swap(state, item, log_row, app, dl, target, group, torrent, title, track, broken, now, problems) -> bool:
    """Search for a healthier release for a stalled or broken download (a season search for a pack),
    then replace it: remove and blocklist the old one, grab the best. False when there is none worth it:
    a stalled download is only given up for one with AUTO_SWAP_SEEDERS, a broken one for any that passed."""
    try:
        found = await releases.find_releases(ids.Target("q", app, dl), download=releases.Download(group, torrent),
                                             history_counts=track)
    except Exception as exc:
        problems.append(_problem(target, title, f"Stalled; search failed: {exc}"))
        return True
    ranked = [r for r in found.ranked if broken or r["seeders"] >= health.AUTO_SWAP_SEEDERS]
    seeds = found.context.current_seeders
    if not ranked:
        item["empty_search_at"] = _iso(now)  # don't search this again for EMPTY_SEARCH_WAIT
        item["empty_detail"] = _nothing_better(found)
        return False
    winner = ranked[0]["release"]
    try:
        await stack.queue_remove_bulk(app, [r["id"] for r in group], blocklist=True, search_again=False)
        await stack.grab(app, winner["guid"], int(winner["indexerId"]))
    except Exception as exc:
        problems.append(_problem(target, title, f"Swap failed: {exc}", "error"))
        return True
    log_row["swaps"].append(_iso(now))
    _log_action(state, title, "swapped",
                f"{seeds} seeds → {winner.get('title')} ({_seeders(ranked[0])}, "
                f"score {ranked[0]['score']:.0f}, indexer record {ranked[0]['track']:.2f})")
    return True


def _seeders(item: dict[str, Any]) -> str:
    if not item["confirmed"]:
        return f"{item['seeders']} seeders"
    return f"{item['seeders']} seeders by its trackers, {int(item['release'].get('seeders') or 0)} by its site"


async def _in_flight(target_id: str, req: dict[str, Any], episodes: list[dict[str, Any]],
                     torrents: dict[str, dict[str, Any]]) -> bool:
    """True when a torrent grabbed for this target and not imported yet is still in qBittorrent,
    whatever Sonarr/Radarr's queue says. Unreadable history counts as in flight: the next pass asks again."""
    t = ids.decode(target_id)
    try:
        if t.kind == "m":
            grabbed = await stack.history_download_ids("radarr", movie_id=t.int_key, pending=True)
        else:
            if t.kind == "s":
                scope: Scope = Seasons((int(t.extra),))
            else:
                ep = next(e for e in episodes if e.get("id") == t.int_key)
                scope = Episodes(int(ep["seasonNumber"]), (int(ep["episodeNumber"]),))
            grabbed = await stack.history_download_ids("sonarr", series_id=int(req["arr_id"]), scope=scope,
                                                       pending=True)
    except Exception as exc:
        log.warning("rescue history read failed for %s: %s", req.get("title"), exc)
        return True
    return not grabbed.isdisjoint(torrents)


async def _rescue_requests(state, queues, torrents, tracks, now, problems, slot) -> None:
    rows = await requests_store.snapshot(now)
    if not rows:
        return
    queued_movies = {r.get("movieId") for r in queues.get("radarr") or [] if r.get("movieId")}
    queued_eps = {r.get("episodeId") for r in queues.get("sonarr") or [] if r.get("episodeId")}
    for req in rows:
        if req.get("app") not in queues:  # that app's queue is unreadable, or may not be loaded yet
            continue
        requested = _parse_iso(req.get("requested_at")) or now
        if now - requested < UNGRABBED:
            continue
        eps: list[dict[str, Any]] = []
        try:
            if req["type"] == "movie":
                movie = await stack.get_movie(int(req["arr_id"]))
                targets = rescue_targets(req, movie=movie, episodes=[], queued_movies=queued_movies,
                                         queued_episodes=queued_eps, now=now)
            else:
                eps = await stack.episodes(int(req["arr_id"]))
                targets = rescue_targets(req, movie=None, episodes=eps, queued_movies=queued_movies,
                                         queued_episodes=queued_eps, now=now)
        except Exception as exc:
            log.warning("rescue read failed for %s: %s", req.get("title"), exc)
            continue
        attempts = req.get("attempts") or {}
        for t in targets:
            due = attempt_due(attempts.get(t), now)
            if due == "exhausted":
                att = attempts.get(t) or {}
                problems.append(_problem(t, req.get("title") or "request",
                                         f"No healthy release after {MAX_ATTEMPTS} searches. Needs a decision.",
                                         "error"))
                if not att.get("escalated_at"):
                    await _mark(req, t, {**att, "escalated_at": _iso(now)}, now)
                    _ALERTS.append(notify.Alert(
                        "no_release", _request_title(req, t),
                        f"No healthy release found after {MAX_ATTEMPTS} searches."))
                continue
            if due == "wait" or not slot.free or await _in_flight(t, req, eps, torrents):
                continue
            slot.take()
            grabbed = await _rescue_one(state, t, req, tracks)
            if not grabbed:
                await _mark(req, t, record_attempt(attempts.get(t), now), now)


def _request_title(req: dict[str, Any], target: str) -> str:
    """Title from our own request record (set from *arr metadata at request time)."""
    base = str(req.get("title") or "a request")
    t = ids.decode(target)
    if t.kind == "s":
        return f"{base} season {t.extra}"
    if t.kind == "e":
        return f"{base} (an episode)"
    return base


async def _mark(req: dict[str, Any], target: str, att: dict[str, Any], now: datetime) -> None:
    key = (req.get("type"), req.get("arr_id"), req.get("requested_at"))

    def match(r):
        return (r.get("type"), r.get("arr_id"), r.get("requested_at")) == key

    def fn(r):
        r.setdefault("attempts", {})[target] = att

    await requests_store.update(match, fn, now)


async def _rescue_one(state: dict[str, Any], target_id: str, req: dict[str, Any], tracks) -> bool:
    t = ids.decode(target_id)
    try:
        found = await releases.find_releases(t, history_counts=tracks.get(t.app) or {})
    except Exception as exc:  # the title is gone (ReleaseError) or the search failed
        log.warning("rescue search failed for %s: %s", req.get("title"), exc)
        return False
    ranked = found.ranked
    if t.kind == "s":  # a season rescue grabs only a full-season pack, never one episode of it
        ranked = [r for r in ranked if r["full_season"]]
    if not ranked:
        return False
    winner = ranked[0]["release"]
    try:
        await stack.grab(t.app, winner["guid"], int(winner["indexerId"]))
    except Exception as exc:
        log.warning("rescue grab failed for %s: %s", req.get("title"), exc)
        return False
    _log_action(state, req.get("title") or "request", "grabbed",
                f"never grabbed — {winner.get('title')} ({_seeders(ranked[0])})")
    return True


# --------------------------------------------------------------------------
# loop
# --------------------------------------------------------------------------

async def run(stop: asyncio.Event) -> None:
    await _publish(load_state(), {}, [])
    if not config.WATCH_ENABLED:
        log.info("watch is off (WATCH_ENABLED=false)")
        await stop.wait()
        return
    log.info("watch started (stall %s, grace %s, rescue after %s)", health.STALL, health.GRACE, UNGRABBED)
    try:
        await asyncio.wait_for(stop.wait(), timeout=15)
        return
    except asyncio.TimeoutError:
        pass
    loaded: set[str] = set()   # after a start nothing is known to be loaded
    while not stop.is_set():
        try:
            loaded = await tick(rescue_apps=loaded)
        except Exception:
            loaded = set()
            log.exception("watch tick crashed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
            return
        except asyncio.TimeoutError:
            pass
