"""The daily health check: the health() tool. Not app/health.py, which holds the download rules.

health() runs the deep checks (app/checks.py, also behind status(deep=true)) and these, which look
at whether the stack is doing its job rather than only whether it is up:

    prowlarr indexers working   no enabled indexer is disabled by Prowlarr for failures
    stale requests              a request still idle (nothing queued, nothing imported) after
                                HEALTH_REQUEST_STALE_HOURS
    watch loop alive            with WATCH_ENABLED: last pass within HEALTH_WATCH_STALE_MINUTES, no error
    monitored but missing       aired, monitored, no file, nothing queued for HEALTH_MISSING_HOURS
    imported but not in Plex    a title with files imported over HEALTH_PLEX_LAG_HOURS ago that Plex
                                does not show (matched by tmdb/tvdb id)
    plex movie/show count       Plex shows HEALTH_COUNT_MISMATCH_PCT fewer titles than Radarr/Sonarr
                                hold files for
    plex audit                  the weekly Plex audit (app/ghosts.py) ran within 9 days and was not
                                stopped, and left no show in Plex without files
    alert path                  the last alert/code delivery (app/notify.py records it) did not fail;
                                test_alert=True first sends one test note
    disk margin                 free space at least HEALTH_DISK_MARGIN_GB above DISK_GUARD_GB
    force-started seeding       no finished torrent is force-started and past QBIT_MAX_SEEDING_MINUTES:
                                qBittorrent never applies its seeding limits to a force-started torrent

Each row is {ok, severity, check, detail, untrusted?, fix?}. `severity` is "error" or "warning";
`ok` overall means no failed error row. Text from strangers or from the *arr (titles, error text)
is only ever inside `untrusted`; nothing secret is put anywhere. `fix` is a safe nudge for the fix()
tool: {"action": "refresh_all" | "prowlarr_test"} or {"action": "arr_search", "target_ids": [...]}
(one fix() call per id). The checks only read, except the optional test alert.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

from . import checks, config, ids, notify, requests_store, stack, watch
from .scope import Episodes, Scope

LIST_MAX = 5          # titles (and fix targets) listed per row
PLEX_FILE_READS = 20  # at most this many shows get their episode files read for the import time


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _when(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _clean(text: Any, limit: int) -> str:
    from .tools import clean
    return clean(text, limit)


def row(ok: bool, check: str, detail: str = "", *, severity: str = "error",
        titles: list[str] | None = None, reason: Any = None,
        fix: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": bool(ok), "severity": severity, "check": check, "detail": detail}
    fenced: dict[str, Any] = {}
    if titles:
        fenced["titles"] = [_clean(t, 120) for t in titles[:LIST_MAX]]
    if reason:
        fenced["reason"] = _clean(reason, 300)
    if fenced:
        out["untrusted"] = fenced
    if fix and not ok:
        out["fix"] = fix
    return out


def _search_fix(target_ids: list[str]) -> dict[str, Any] | None:
    return {"action": "arr_search", "target_ids": target_ids[:LIST_MAX]} if target_ids else None


def _hours(n: float) -> str:
    return f"{n:g} h"


# --------------------------------------------------------------------------
# the checks
# --------------------------------------------------------------------------

async def indexers(now: datetime) -> list[dict[str, Any]]:
    name = "prowlarr indexers working"
    try:
        idx, status = await asyncio.gather(stack.prowlarr_indexers(), stack.prowlarr_indexer_status())
    except Exception as exc:
        return [row(False, name, "could not read Prowlarr", reason=exc)]
    enabled = {i.get("id"): i.get("name") or f"#{i.get('id')}" for i in idx if i.get("enable")}
    if not enabled:
        return [row(True, name, "no enabled indexers (see the prowlarr indexers check)")]
    bad = sorted(str(enabled[s.get("indexerId")]) for s in status
                 if s.get("indexerId") in enabled and (_when(s.get("disabledTill")) or now) > now)
    if bad:
        return [row(False, name, f"{len(bad)} of {len(enabled)} enabled indexers disabled by Prowlarr "
                                 f"for failures: {', '.join(bad)}", fix={"action": "prowlarr_test"})]
    return [row(True, name, f"{len(enabled)} enabled, none failing")]


def _queued(queues: dict[str, Any]) -> tuple[set[int], set[int]]:
    movies = {r.get("movieId") for r in queues.get("radarr") or [] if r.get("movieId")}
    eps = {r.get("episodeId") for r in queues.get("sonarr") or [] if r.get("episodeId")}
    return movies, eps


async def _request_idle(req: dict[str, Any], queued_movies: set[int], queued_eps: set[int],
                        now: datetime) -> list[str] | None:
    """The fix target ids if this request is idle (nothing queued, nothing imported), else None."""
    if req.get("type") == "movie":
        m = await stack.get_movie(int(req["arr_id"]))
        if not m or m.get("hasFile") or m.get("id") in queued_movies or not m.get("isAvailable", True):
            return None
        return [ids.make("m", "radarr", m["id"])]
    scope = Scope.from_row(req)
    eps = [e for e in await stack.episodes(int(req["arr_id"]))
           if scope.covers(e.get("seasonNumber"), e.get("episodeNumber"))]
    aired = [e for e in eps if (_when(e.get("airDateUtc")) or now + timedelta(days=1)) <= now]
    if not aired or any(e.get("hasFile") or e.get("id") in queued_eps for e in eps):
        return None
    if isinstance(scope, Episodes):
        return [ids.make("e", "sonarr", e["id"]) for e in aired]
    seasons = sorted({e.get("seasonNumber") for e in aired})
    return [ids.make("s", "sonarr", req["arr_id"], s) for s in seasons]


async def stale_requests(queues: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    name = "stale requests"
    hours = config.HEALTH_REQUEST_STALE_HOURS
    queued_movies, queued_eps = _queued(queues)
    stale: list[tuple[str, list[str]]] = []
    unread = 0
    for req in await requests_store.snapshot(now):
        at = _when(req.get("requested_at"))
        if not at or now - at < timedelta(hours=hours):
            continue
        if req.get("app") not in queues:   # its app's queue is unreadable: can't tell if it is idle
            unread += 1
            continue
        try:
            targets = await _request_idle(req, queued_movies, queued_eps, now)
        except Exception:
            unread += 1
            continue
        if targets:
            stale.append((str(req.get("title") or "a request"), targets))
    if not stale:
        extra = f"; {unread} could not be read" if unread else ""
        return [row(not unread, name, f"none idle after {_hours(hours)}{extra}",
                    severity="warning")]
    return [row(False, name, f"{len(stale)} request(s) still idle after {_hours(hours)}: nothing queued, "
                             "nothing imported", severity="warning", titles=[t for t, _ in stale],
                fix=_search_fix([t for _, ts in stale for t in ts[:1]]))]


async def watch_loop(now: datetime) -> list[dict[str, Any]]:
    name = "watch loop alive"
    if not config.WATCH_ENABLED:
        return [row(True, name, "off (WATCH_ENABLED=false)")]
    snap = await watch.snapshot()
    last = _when(snap.get("last_run"))
    limit = config.HEALTH_WATCH_STALE_MINUTES
    if not last:
        return [row(False, name, "no pass recorded yet")]
    age = (now - last).total_seconds() / 60
    if age > limit:
        return [row(False, name, f"last pass {age:.0f} min ago (limit {limit:g} min)")]
    if snap.get("last_error"):
        return [row(False, name, "the last pass failed", reason=snap.get("last_error"))]
    return [row(True, name, f"last pass {age:.0f} min ago")]


async def missing(queues: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    hours = config.HEALTH_MISSING_HOURS
    cutoff = now - timedelta(hours=hours)
    queued_movies, queued_eps = _queued(queues)
    out = []

    if "sonarr" not in queues:
        out.append(row(False, "monitored but missing: TV", "could not read the Sonarr queue", severity="warning"))
    else:
        try:
            recs = await stack.sonarr_missing()
            hits = []
            for e in recs:
                if e.get("hasFile") or e.get("id") in queued_eps or not e.get("monitored", True):
                    continue
                series = e.get("series") or {}
                since = max(filter(None, [_when(e.get("airDateUtc")), _when(series.get("added"))]), default=None)
                if since and since <= cutoff:
                    hits.append(e)
            titles = [f"{(e.get('series') or {}).get('title') or 'a show'} "
                      f"S{e.get('seasonNumber') or 0:02d}E{e.get('episodeNumber') or 0:02d}" for e in hits]
            out.append(row(not hits, "monitored but missing: TV",
                           f"{len(hits)} monitored episode(s) aired, no file, nothing queued for over {_hours(hours)}",
                           severity="warning", titles=titles,
                           fix=_search_fix([ids.make("e", "sonarr", e["id"]) for e in hits])))
        except Exception as exc:
            out.append(row(False, "monitored but missing: TV", "could not read Sonarr", severity="warning",
                           reason=exc))

    if "radarr" not in queues:
        out.append(row(False, "monitored but missing: movies", "could not read the Radarr queue",
                       severity="warning"))
    else:
        try:
            hits = [m for m in await stack.movies()
                    if m.get("monitored") and not m.get("hasFile") and m.get("isAvailable")
                    and m.get("id") not in queued_movies and (_when(m.get("added")) or cutoff) <= cutoff]
            out.append(row(not hits, "monitored but missing: movies",
                           f"{len(hits)} monitored, available movie(s) with no file, nothing queued for over "
                           f"{_hours(hours)}", severity="warning", titles=[str(m.get("title")) for m in hits],
                           fix=_search_fix([ids.make("m", "radarr", m["id"]) for m in hits])))
        except Exception as exc:
            out.append(row(False, "monitored but missing: movies", "could not read Radarr", severity="warning",
                           reason=exc))
    return out


async def _plex_index() -> tuple[dict[str, set[str]], dict[str, int]]:
    """Every tmdb/tvdb id in Plex, and how many movies and shows it shows."""
    found: dict[str, set[str]] = {"tmdb": set(), "tvdb": set(), "tmdb_tv": set()}
    counts = {"movie": 0, "show": 0}
    for sec in await stack.plex_sections():
        kind = sec.get("type")
        if kind not in counts:
            continue
        items = await stack.plex_library(sec["key"], 1 if kind == "movie" else 2)
        counts[kind] += len(items)
        for item in items:
            g = stack.plex_guids(item)
            if kind == "movie" and g.get("tmdb"):
                found["tmdb"].add(g["tmdb"])
            if kind == "show":
                if g.get("tvdb"):
                    found["tvdb"].add(g["tvdb"])
                if g.get("tmdb"):
                    found["tmdb_tv"].add(g["tmdb"])
    return found, counts


async def plex_side(now: datetime) -> list[dict[str, Any]]:
    lag = config.HEALTH_PLEX_LAG_HOURS
    cutoff = now - timedelta(hours=lag)
    try:
        index, counts = await _plex_index()
    except Exception as exc:
        return [row(False, "imported but not in Plex", "could not read Plex", severity="warning", reason=exc)]
    try:
        movies, shows = await asyncio.gather(stack.movies(), stack.series_list())
    except Exception as exc:
        return [row(False, "imported but not in Plex", "could not read Sonarr/Radarr", severity="warning",
                    reason=exc)]

    with_files = [m for m in movies if m.get("hasFile")]
    shows_with_files = [s for s in shows if ((s.get("statistics") or {}).get("episodeFileCount") or 0) > 0]
    absent: list[str] = []
    for m in with_files:
        if str(m.get("tmdbId")) in index["tmdb"]:
            continue
        added = _when((m.get("movieFile") or {}).get("dateAdded")) or _when(m.get("added"))
        if not added or added <= cutoff:
            absent.append(str(m.get("title")))
    candidates = [s for s in shows_with_files
                  if str(s.get("tvdbId")) not in index["tvdb"] and str(s.get("tmdbId")) not in index["tmdb_tv"]]
    for s in candidates[:PLEX_FILE_READS]:
        try:
            files = await stack.episode_files(int(s["id"]))
        except Exception:
            files = []
        first = min(filter(None, (_when(f.get("dateAdded")) for f in files)), default=None)
        if not first or first <= cutoff:
            absent.append(str(s.get("title")))
    out = [row(not absent, "imported but not in Plex",
               f"{len(absent)} title(s) imported over {_hours(lag)} ago that Plex does not show"
               + (": check the Plex library folders and run a library scan in Plex" if absent else ""),
               severity="warning", titles=absent)]

    pct = config.HEALTH_COUNT_MISMATCH_PCT
    for label, arr_name, have, plex_n in (("movie", "Radarr", len(with_files), counts["movie"]),
                                          ("show", "Sonarr", len(shows_with_files), counts["show"])):
        short = (have - plex_n) / have * 100 if have else 0.0
        out.append(row(short <= pct, f"plex {label} count",
                       f"Plex shows {plex_n} {label}s, {arr_name} has {have} with files"
                       + (f" ({short:.0f}% fewer, limit {pct:g}%)" if short > pct else ""),
                       severity="warning"))
    return out


AUDIT_STALE = timedelta(days=9)


async def plex_audit(now: datetime) -> list[dict[str, Any]]:
    """The weekly Plex audit (app/ghosts.py) ran in the last 9 days and was not stopped."""
    name = "plex audit"
    if config.PLEX_AUDIT.strip().lower() == "off":
        return [row(True, name, "turned off (PLEX_AUDIT=off)", severity="warning")]
    from . import ghosts
    st = ghosts.load_state()
    last = _when(st.get("last_run"))
    if not last:
        return [row(True, name, f"has not run yet (weekly, {config.PLEX_AUDIT})", severity="warning")]
    if st.get("status") == "aborted":
        return [row(False, name, f"the last audit stopped: {st.get('reason')}", severity="warning")]
    if now - last > AUDIT_STALE:
        return [row(False, name, f"last ran {(now - last).days} days ago (weekly, {config.PLEX_AUDIT})",
                    severity="warning")]
    left = (st.get("last") or {}).get("still_listed") or 0
    return [row(left == 0, name, f"ran {last:%Y-%m-%d}" + (f"; {left} show(s) still listed in Plex without files"
                                                           if left else ""), severity="warning")]


async def alert_path(test_alert: bool) -> list[dict[str, Any]]:
    name = "alert path"
    if not notify.enabled():
        return [row(True, name, f"no working alert channel ({notify.channel()}); nothing to check")]
    note = ""
    if test_alert:
        note = "; test alert sent" if await notify.send_test() else "; test alert not sent"
    last = notify.last_delivery()
    if not last:
        return [row(True, name, f"{notify.channel()}: nothing sent yet{note}")]
    what = f"last {last.get('kind') or 'send'} via {last.get('channel')} at {last.get('at')}"
    if last.get("ok"):
        return [row(True, name, what + " delivered" + note)]
    return [row(False, name, f"{what} failed ({_clean(last.get('error'), 40) or 'unknown'}){note}")]


async def disk_margin() -> list[dict[str, Any]]:
    name = "disk margin"
    guard, margin = config.DISK_GUARD_GB, config.HEALTH_DISK_MARGIN_GB
    try:
        free = await stack.disk_free_gb()
    except Exception as exc:
        return [row(False, name, "could not read free space", severity="warning", reason=exc)]
    if free is None:
        return [row(False, name, "free space unknown", severity="warning")]
    return [row(free >= guard + margin, name,
                f"{free:g} GB free; guard {guard:g} GB + margin {margin:g} GB = {guard + margin:g} GB",
                severity="warning")]


async def forced_seeding() -> list[dict[str, Any]]:
    """qBittorrent skips force-started torrents when it applies the ratio and time limits (checked on
    5.2.3), so one seeds until somebody clears the flag. Reported, never changed: it can be deliberate."""
    name = "force-started seeding"
    limit = config.QBIT_MAX_SEEDING_MINUTES
    try:
        torrents = await stack.qbit_torrents()
    except Exception as exc:
        return [row(False, name, "could not read qBittorrent", severity="warning", reason=exc)]
    over = [t for t in torrents if t.get("state") == "forcedUP" and int(t.get("seeding_time") or 0) > limit * 60]
    if limit < 0 or not over:
        return [row(True, name, "none past the seeding time limit", severity="warning")]
    longest = max(int(t.get("seeding_time") or 0) for t in over) / 86400
    return [row(False, name, f"{len(over)} finished torrent(s) are force-started, so qBittorrent ignores the seeding "
                             f"limits for them (longest {longest:.0f} days, limit {limit / 1440:g}). To let the limits "
                             "apply, turn off Force Start for them in qBittorrent",
                severity="warning", titles=[str(t.get("name")) for t in over])]


async def _deep() -> list[dict[str, Any]]:
    res = await checks.run_all()
    return [{**r, "severity": "error"} for r in res["checks"]]


async def _queues() -> dict[str, Any]:
    got = await asyncio.gather(stack.queue("sonarr"), stack.queue("radarr"), return_exceptions=True)
    return {app: q for app, q in zip(("sonarr", "radarr"), got) if not isinstance(q, BaseException)}


async def run(test_alert: bool = False, now: datetime | None = None) -> dict[str, Any]:
    now = now or _now()
    queues = await _queues()
    groups = await asyncio.gather(
        _deep(), indexers(now), stale_requests(queues, now), watch_loop(now), missing(queues, now),
        plex_side(now), plex_audit(now), alert_path(test_alert), disk_margin(), forced_seeding(), return_exceptions=True)
    rows: list[dict[str, Any]] = []
    for g in groups:
        if isinstance(g, BaseException):
            rows.append(row(False, "health check", "a check crashed", reason=g))
        else:
            rows.extend(g)
    failed = sum(1 for r in rows if not r["ok"] and r["severity"] == "error")
    warnings = sum(1 for r in rows if not r["ok"] and r["severity"] == "warning")
    return {"ok": failed == 0, "failed": failed, "warnings": warnings, "checks": rows}
