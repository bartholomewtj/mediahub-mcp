"""What the agent can do. Every MCP tool is a function here except the destructive ones:
app/confirm.py (delete, delete_any, remove_blocklist: how each is confirmed) and app/deletions.py
(the delete itself, its log, undo_delete and deleted). mcp_server.py only wires them. releases and
search find and rank releases through app/releases.py; minting release keys and grab stay here.

Trust rules enforced in this file, not in prompts:

- Text written by strangers (release/torrent names, *arr messages) is returned
  inside an `untrusted` object, cleaned and truncated, and is never accepted
  back as a parameter.
- Actions take server-issued ids (app/ids.py) or `release_key`s minted by a
  read in this process. Raw *arr ids, hashes and guids are never accepted.
- Safe actions are bounded: requests by a disk guard and an hourly cap, agent
  grabs by a per-target cap. Destructive actions (delete, remove+blocklist)
  are approved by the owner in an elicitation form when their client can show one.
  Clients that can't (the media bot, headless runs) get a bounded mode:
  cleanup candidates only for deletes, 5 remove+blocklists a day, and a 7-day
  recycle bin for undo.
- delete_any is the one way to delete something that is not a cleanup
  candidate: a one-time code sent to the owner (when enabled), a stated reason,
  and the same 7-day recycle bin. set_rating overwrites a taste rating and logs it.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from . import config, downloads, ids, jsonstore, leaving, notify, playback_cache, requests_store, services, stack, taste, watch
from . import health as health_  # the module; `health` below is the MCP tool
from . import releases as releases_  # the module; `releases` below is the MCP tool
from .scope import WHOLE, Episodes, Scope, ScopeError, Seasons

log = logging.getLogger("mediahub.tools")

_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f​-‏‪-‮⁦-⁩]")


class ToolError(Exception):
    """A refusal or failure the agent should read and relay."""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def clean(text: Any, limit: int) -> str:
    s = _CTRL.sub(" ", str(text or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def untrusted(title: Any = None, reason: Any = None) -> dict[str, str]:
    """Stranger-written text, fenced. The release title is removed from the reason."""
    t = clean(title, 120) if title else ""
    r = str(reason or "")
    if title:
        r = r.replace(str(title), "<release>")
    out = {}
    if t:
        out["release_title"] = t
    if reason:
        out["reason"] = clean(r, 400)
    return out


def _now() -> datetime:
    return datetime.now(timezone.utc)


def gb(n: Any) -> float | None:
    return round(n / 1e9, 1) if isinstance(n, (int, float)) and n else None


async def _taste_ledger() -> taste.Ledger:
    try:
        return taste.load(config.TASTE_PATH)
    except Exception as exc:  # unreadable ledger must not break reads
        log.warning("taste.md unreadable: %s", exc)
        return taste.empty_ledger()


# release_key -> what to grab. Ephemeral: keys expire, a restart clears them.
_RELEASES: dict[str, dict[str, Any]] = {}
_RELEASE_TTL = 1800


def _mint_release(entry: dict[str, Any]) -> str:
    now = time.monotonic()
    for k in [k for k, v in _RELEASES.items() if now - v["at"] > _RELEASE_TTL]:
        _RELEASES.pop(k, None)
    key = "r_" + secrets.token_urlsafe(9)
    _RELEASES[key] = {**entry, "at": now}
    return key


# --------------------------------------------------------------------------
# status / problems / fix
# --------------------------------------------------------------------------

def _stuck(d: downloads.Download, row: dict[str, Any]) -> dict[str, Any]:
    """Add why a download is stuck to its row; what its trackers said stays fenced."""
    if d.why:
        row["why_stuck"] = d.why
        if d.trackers_said:
            row["untrusted"]["trackers_said"] = [clean(m, 160) for m in d.trackers_said]
    return row


def _download_row(d: downloads.Download) -> dict[str, Any]:
    """One download as status() shows it."""
    r0, t = d.first, d.torrent
    quality = r0.get("quality") or {}
    qinfo = quality.get("quality") if isinstance(quality, dict) else None
    size, left = d.size, d.sizeleft
    return _stuck(d, {
        "target_id": d.target_id,
        "app": d.app,
        "untrusted": untrusted(d.release_title or "(untitled)"),
        "episodes": len(d.records),
        "percent": round((size - left) / size * 100, 1) if size else 0.0,
        "eta": r0.get("timeleft"), "size_gb": round(size / 1024 ** 3, 1),  # GiB, as status always gave
        "indexer": r0.get("indexer"), "quality": qinfo.get("name") if isinstance(qinfo, dict) else None,
        "verdict": d.verdict, "verdict_source": d.verdict_source,
        "swarm": None if not t else {
            "state": t.get("state"), "connected_seeds": t.get("num_seeds"),
            "availability": t.get("availability"),
            "speed_mbps": round((t.get("dlspeed") or 0) / 1e6, 2)},
    })


async def status(deep: bool = False) -> dict[str, Any]:
    wsnap = await watch.snapshot()
    data, view, free = await asyncio.gather(
        services.gather_status(), downloads.view(wsnap), stack.disk_free_gb(), return_exceptions=True)
    if isinstance(data, BaseException):
        raise ToolError(f"could not read the stack: {data}")
    rows = [] if isinstance(view, BaseException) else [_download_row(d) for d in view.downloads]
    out = {
        "disk_free_gb": free if not isinstance(free, BaseException) else None,
        "disk_guard_gb": config.DISK_GUARD_GB,
        "services": [{"name": s["name"], "up": s["up"], "version": s.get("version"),
                      "error": clean(s.get("error"), 200) or None}
                     for s in data.get("services") or []],
        "downloads": rows,
        "playing_now": [{"title": clean(p.get("title"), 120), "user": clean(p.get("user"), 40),
                         "progress": p.get("progress")} for p in data.get("now_playing") or []],
        "watch_loop": {
            "last_run": wsnap.get("last_run"), "counts": wsnap.get("counts"),
            "recent_actions": [{"at": a.get("at"), "action": a.get("action"),
                                "untrusted": untrusted(a.get("title"), a.get("detail"))}
                               for a in (wsnap.get("actions") or [])[:8]]},
        "alerts": {"channel": notify.channel(), "delete_any": delete_any_mode()},
    }
    if playback_cache.enabled():
        out["playback_cache"] = playback_cache.status()
    if deep:
        from . import checks
        out["checks"] = await checks.run_all()
    return out


_GLOBAL_ACTIONS = {"refresh_all", "prowlarr_test"}
_TARGET_ACTIONS = {"qbit_recheck", "qbit_resume", "queue_refresh"}


async def problems() -> dict[str, Any]:
    wsnap = await watch.snapshot()
    data, view = await asyncio.gather(services.gather_status(), downloads.view(wsnap))
    queue = data.get("queue") or []
    by_record = {f"{(q.get('service') or '').lower()}:{q.get('id')}": q for q in queue}
    by_target = {d.target_id: d for d in view.downloads}
    found = services.sort_problems(list(data.get("problems") or []) + view.problems)
    out = []
    for p in found + list(wsnap.get("problems") or []):
        kind = p.get("kind")
        target = None
        actions: list[str] = []
        if kind == "queue":
            app = (p.get("service") or "").lower()
            rid = (p.get("id") or "").rsplit(":", 1)[-1]
            q = by_record.get(f"{app}:{rid}")
            if q and q.get("download_id"):
                target = ids.make("q", app, q["download_id"].lower())
                actions = ["queue_refresh", "releases", "remove_blocklist"]
        elif kind == "torrent":
            d = view.by_hash(p["id"].rsplit(":", 1)[-1])
            if d:
                target = d.target_id
                actions = ["qbit_recheck", "qbit_resume", "releases", "remove_blocklist"]
        elif kind == "health":
            actions = ["refresh_all"] + (["prowlarr_test"] if any(
                a.get("action") == "prowlarr_test" for a in p.get("actions") or []) else [])
        elif kind == "watch":
            target = p.get("target_id")
            if target:
                actions = ["releases", "search", "grab", "remove_blocklist"]
        row = {
            "service": p.get("service"), "kind": kind, "severity": p.get("severity"),
            "target_id": target, "actions": actions,
            "untrusted": untrusted(p.get("title"), p.get("detail")),
        }
        if kind == "torrent":   # whose rule made it a problem: the watch loop's verdict, or qBittorrent's state
            row["verdict_source"] = p.get("verdict_source")
        out.append(_stuck(by_target[target], row) if target in by_target else row)
    return {"problems": out, "count": len(out)}


async def _find_download(target: ids.Target) -> list[dict[str, Any]]:
    try:
        return await releases_.download_records(target)
    except releases_.ReleaseError as exc:
        raise ToolError(str(exc)) from None


async def _arr_search(target_id: str | None) -> str:
    """Ask Sonarr/Radarr to search for a missing movie (m:), season (s:) or episode (e:)."""
    if not target_id:
        raise ToolError("arr_search needs a target_id (m:/s:/e:...) from health() or problems()")
    t = decode_target(target_id, kinds={"m", "s", "e"})
    if (t.kind == "m") != (t.app == "radarr"):
        raise ToolError("that target_id is the wrong kind for this action")
    if t.kind == "m":
        if not await stack.get_movie(t.int_key):
            raise ToolError("that movie is no longer in Radarr")
        await stack.command("radarr", "MoviesSearch", movieIds=[t.int_key])
    elif t.kind == "s":
        if not await stack.get_series(t.int_key):
            raise ToolError("that show is no longer in Sonarr")
        await stack.command("sonarr", "SeasonSearch", seriesId=t.int_key, seasonNumber=int(t.extra))
    else:
        if not await stack.get_episode(t.int_key):
            raise ToolError("that episode is no longer in Sonarr")
        await stack.command("sonarr", "EpisodeSearch", episodeIds=[t.int_key])
    return "Search started; anything found shows up in status() within a few minutes."


async def health(test_alert: bool = False) -> dict[str, Any]:
    from . import healthcheck
    return await healthcheck.run(test_alert=test_alert)


async def fix(action: str, target_id: str | None = None) -> dict[str, Any]:
    if action == "arr_search":
        msg = await _arr_search(target_id)
        services.invalidate_status_cache()
        return {"ok": True, "message": msg}
    if action in _GLOBAL_ACTIONS:
        msg = await (stack.refresh_all() if action == "refresh_all"
                     else stack.prowlarr_test_indexers())
        services.invalidate_status_cache()
        return {"ok": True, "message": clean(msg, 400)}
    if action not in _TARGET_ACTIONS:
        if action == "remove_blocklist":
            raise ToolError(config.personalise("remove_blocklist is destructive: use the remove_blocklist tool ({Owner} confirms it)"))
        raise ToolError(f"unknown action {action!r}")
    if not target_id:
        raise ToolError("this action needs a target_id from status() or problems()")
    t = decode_target(target_id, kinds={"q"})
    await _find_download(t)
    if action == "queue_refresh":
        msg = await stack.arr_queue_refresh(t.app)
    elif action == "qbit_recheck":
        msg = await stack.qbit_recheck(t.key)
    else:
        msg = await stack.qbit_resume(t.key)
    services.invalidate_status_cache()
    return {"ok": True, "message": clean(msg, 400)}


def decode_target(raw: str, *, kinds: set[str]) -> ids.Target:
    try:
        t = ids.decode(raw)
    except ids.BadId:
        raise ToolError("unknown target_id — use one returned by status, problems or cleanup_candidates")
    if t.kind not in kinds:
        raise ToolError("that target_id is the wrong kind for this action")
    return t


# --------------------------------------------------------------------------
# find / request
# --------------------------------------------------------------------------

_plex_ids_cache: tuple[float, dict[str, set[str]]] | None = None


async def _plex_ids() -> dict[str, set[str]]:
    """{'tmdb': {...}, 'tvdb': {...}} for everything in the Plex library (5 min cache)."""
    global _plex_ids_cache
    if _plex_ids_cache and time.monotonic() - _plex_ids_cache[0] < 300:
        return _plex_ids_cache[1]
    out: dict[str, set[str]] = {"tmdb": set(), "tvdb": set()}
    try:
        for sec in await stack.plex_sections():
            typ = 1 if sec.get("type") == "movie" else 2 if sec.get("type") == "show" else None
            if typ is None:
                continue
            for item in await stack.plex_library(sec["key"], typ):
                g = stack.plex_guids(item)
                for k in ("tmdb", "tvdb"):
                    if g.get(k):
                        out[k].add(g[k])
    except Exception as exc:
        log.warning("plex library read failed: %s", exc)
    _plex_ids_cache = (time.monotonic(), out)
    return out


def _estimate_gb(kind: str, runtime: int | None, episodes: int = 1) -> float:
    """Rough size at the default profile: 1080p ~50/40 MB/min (movie/TV), 720p about half."""
    rt = runtime or (110 if kind == "movie" else 50)
    rate = 0.050 if kind == "movie" else 0.040
    if "720" in config.DEFAULT_PROFILE:
        rate /= 2
    return round(rt * rate * max(1, episodes), 1)


async def find(query: str, type: str | None = None) -> dict[str, Any]:
    query = clean(query, 120)
    if not query:
        raise ToolError("empty query")
    kinds = [type] if type in ("movie", "tv") else ["movie", "tv"]
    ledger = await _taste_ledger()
    plex_ids = await _plex_ids()
    results: list[dict[str, Any]] = []
    for kind in kinds:
        app = "radarr" if kind == "movie" else "sonarr"
        try:
            hits = await stack.lookup(app, query)
            have = {(m.get("tmdbId") if kind == "movie" else m.get("tvdbId")): m
                    for m in await (stack.movies() if kind == "movie" else stack.series_list())}
        except Exception as exc:
            results.append({"type": kind, "error": clean(exc, 200)})
            continue
        for h in hits[:6]:
            key = h.get("tmdbId") if kind == "movie" else h.get("tvdbId")
            on = have.get(key)
            tmdb_id = h.get("tmdbId") or (on or {}).get("tmdbId") or None
            hit_taste = taste.find(ledger, int(tmdb_id)) if tmdb_id else None
            seasons = None
            if kind == "tv":
                seasons = [{"season": s.get("seasonNumber"),
                            "episodes": (s.get("statistics") or {}).get("totalEpisodeCount")}
                           for s in h.get("seasons") or [] if s.get("seasonNumber")]
            row = {
                "type": kind, "title": clean(h.get("title"), 120), "year": h.get("year"),
                "tmdb_id": tmdb_id, "tvdb_id": h.get("tvdbId") if kind == "tv" else None,
                "overview": clean(h.get("overview"), 300), "runtime": h.get("runtime"),
                "network_or_studio": clean(h.get("network") or h.get("studio"), 60) or None,
                "seasons": seasons,
                "in_plex": bool((tmdb_id and str(tmdb_id) in plex_ids["tmdb"]) or
                                (h.get("tvdbId") and str(h.get("tvdbId")) in plex_ids["tvdb"])),
                "on_stack": None,
                "taste": None if not hit_taste else {"section": hit_taste[0],
                                                     "verdict": hit_taste[1].verdict},
            }
            if on:
                stats = on.get("statistics") or {}
                row["on_stack"] = {
                    "monitored": on.get("monitored"),
                    "has_file": on.get("hasFile") if kind == "movie" else None,
                    "size_on_disk_gb": gb(on.get("sizeOnDisk") or stats.get("sizeOnDisk")),
                    "monitored_seasons": [s["seasonNumber"] for s in on.get("seasons") or []
                                          if s.get("monitored")] if kind == "tv" else None,
                    "episodes_on_disk": stats.get("episodeFileCount") if kind == "tv" else None,
                }
            results.append(row)
    return {"query": query, "results": results}


def parse_scope(seasons: list[int] | None, episodes: list[int] | None) -> Scope:
    """A tool's seasons/episodes arguments as a Scope (app/scope.py); its refusals become ToolErrors."""
    try:
        return Scope.parse(seasons, episodes)
    except ScopeError as exc:
        raise ToolError(str(exc)) from None


async def request(type: str, tmdb_id: int, seasons: list[int] | None = None,
                  episodes: list[int] | None = None) -> dict[str, Any]:
    if type not in ("movie", "tv"):
        raise ToolError("type must be 'movie' or 'tv'")
    tmdb_id = int(tmdb_id)
    if type == "tv" and not seasons:
        raise ToolError(config.personalise("TV requests must name seasons. Ask {owner} which seasons they want."))
    if type == "movie" and episodes:
        raise ToolError("a movie has no episodes; leave episodes out")
    scope = parse_scope(seasons, episodes)
    recent = await requests_store.count_since(timedelta(hours=1))
    if recent >= config.REQUESTS_PER_HOUR:
        raise ToolError(f"{recent} requests in the last hour (limit {config.REQUESTS_PER_HOUR}). "
                        "Try again later.")
    free = await stack.disk_free_gb()

    if type == "movie":
        movie = next((m for m in await stack.movies() if m.get("tmdbId") == tmdb_id), None)
        if movie and movie.get("hasFile"):
            return {"ok": True, "status": "already_have", "title": movie.get("title")}
        if not movie:
            lk = await stack.lookup_movie_tmdb(tmdb_id)
            if not lk:
                raise ToolError("Radarr could not find that TMDB id")
        else:
            lk = movie
        est = _estimate_gb("movie", lk.get("runtime"))
        _disk_guard(free, est)
        if movie:
            if not movie.get("monitored"):
                movie["monitored"] = True
                await stack.arr("radarr", "PUT", f"movie/{movie['id']}", json=movie)
            await stack.command("radarr", "MoviesSearch", movieIds=[movie["id"]])
            arr_id, status_ = movie["id"], "searching"
        else:
            added = await stack.add_movie(lk, profile=await stack.profile_id("radarr", config.DEFAULT_PROFILE),
                                          root=await stack.root_folder("radarr"))
            arr_id, status_ = added["id"], "added"
        await requests_store.add({"type": "movie", "app": "radarr", "arr_id": arr_id,
                                  "tmdb_id": tmdb_id, "title": lk.get("title"), **WHOLE.to_row()})
        return {"ok": True, "status": status_, "title": lk.get("title"), "year": lk.get("year"),
                "estimated_gb": est, "disk_free_gb": free}

    # TV: seasons were required above, so the scope is Seasons or Episodes.
    wanted = list(scope.seasons)
    series = next((s for s in await stack.series_list() if s.get("tmdbId") == tmdb_id), None)
    lk = series or await stack.lookup_series_tmdb(tmdb_id)
    if not lk:
        raise ToolError("Sonarr could not find that TMDB id")
    known = {s.get("seasonNumber") for s in lk.get("seasons") or []}
    bad = [s for s in wanted if s not in known]
    if bad:
        raise ToolError(f"season(s) {bad} do not exist; the show has {sorted(x for x in known if x)}")
    eps_per = {s.get("seasonNumber"): (s.get("statistics") or {}).get("totalEpisodeCount") or 10
               for s in lk.get("seasons") or []}
    if isinstance(scope, Episodes):
        season_row = next((s for s in lk.get("seasons") or [] if s.get("seasonNumber") == scope.season), {})
        total = (season_row.get("statistics") or {}).get("totalEpisodeCount")
        over = [n for n in scope.episodes if total and n > total]
        if over:
            raise ToolError(f"season {scope.season} has {total} episodes; there is no episode(s) {over}")
        est = _estimate_gb("tv", lk.get("runtime"), len(scope.episodes))
    else:
        est = _estimate_gb("tv", lk.get("runtime"), sum(eps_per.get(s, 10) for s in wanted))
    _disk_guard(free, est)
    before: set[int] = set()
    if series:
        # An episodes request means "of this season, exactly these": other episodes that are still
        # missing get unmonitored. Episodes already on disk keep their monitoring as it was.
        before = {e["id"] for e in await stack.episodes(series["id"])
                  if e.get("monitored") and e.get("hasFile")}
        status_ = "seasons_added"
    else:
        series = await stack.add_series(
            lk, seasons=wanted, profile=await stack.profile_id("sonarr", config.DEFAULT_PROFILE),
            root=await stack.root_folder("sonarr"))
        status_ = "added"
    eps = await _wait_for_episodes(series["id"], wanted)
    if isinstance(scope, Episodes):
        in_season = {e.get("episodeNumber"): e for e in eps if e.get("seasonNumber") == scope.season}
        absent = [n for n in scope.episodes if n not in in_season]
        have = [n for n in scope.episodes if (in_season.get(n) or {}).get("hasFile")]
        todo = [in_season[n] for n in scope.episodes if n in in_season and n not in have]
        if not todo:
            what = (f"episode(s) {absent} do not exist in season {scope.season}" if absent
                    else "those episodes are already on disk")
            raise ToolError(f"Nothing to download: {what}. Sonarr has season {scope.season} episodes "
                            f"{sorted(n for n in in_season if n is not None)}.")
        # What gets asked for now: the requested episodes that are not on disk yet.
        asked = Episodes(scope.season, tuple(e["episodeNumber"] for e in todo))
        await monitor_scope(series["id"], asked, keep=before)
        await stack.command("sonarr", "EpisodeSearch", episodeIds=[e["id"] for e in todo])
        await requests_store.add({"type": "tv", "app": "sonarr", "arr_id": series["id"],
                                  "tmdb_id": tmdb_id, "title": lk.get("title"), **asked.to_row()})
        out = {"ok": True, "status": status_, "title": lk.get("title"), "year": lk.get("year"),
               "seasons": wanted, "episodes": list(asked.episodes),
               "estimated_gb": est, "disk_free_gb": free}
        if have:
            out["already_on_disk"] = have
        if absent:
            out["not_found"] = absent
        return out
    await monitor_scope(series["id"], scope)
    for s in wanted:
        await stack.command("sonarr", "SeasonSearch", seriesId=series["id"], seasonNumber=s)
    await requests_store.add({"type": "tv", "app": "sonarr", "arr_id": series["id"],
                              "tmdb_id": tmdb_id, "title": lk.get("title"), **scope.to_row()})
    return {"ok": True, "status": status_, "title": lk.get("title"), "year": lk.get("year"),
            "seasons": wanted, "estimated_gb": est, "disk_free_gb": free}


EPISODE_WAIT_TRIES = 15
EPISODE_WAIT_SECONDS = 2.0


async def _wait_for_episodes(series_id: int, seasons: list[int]) -> list[dict]:
    """Sonarr creates a new show's episode rows in a background refresh after the add. Wait until
    every wanted season has rows (up to ~30 s) instead of guessing with a fixed sleep."""
    for attempt in range(EPISODE_WAIT_TRIES):
        eps = await stack.episodes(series_id)
        if set(seasons) <= {e.get("seasonNumber") for e in eps}:
            return eps
        if attempt < EPISODE_WAIT_TRIES - 1:
            await asyncio.sleep(EPISODE_WAIT_SECONDS)
    raise ToolError("Sonarr added the show but has not created its episodes after 30 seconds, so nothing "
                    "is monitored or searched yet. Make the same request again in a minute to finish it.")


async def monitor_scope(series_id: int, scope: Seasons | Episodes,
                         keep: set[int] | frozenset[int] = frozenset()) -> None:
    """Make Sonarr monitor the show, the scope's seasons, and exactly its episodes, then check it stuck.

    The series/season flags are written first: Sonarr cascades a season's monitored flag onto every
    episode in it, so episode-level states are set afterwards. For an Episodes scope, the other episodes
    of the season are unmonitored unless their ids are in `keep` (monitored before this call)."""
    seasons = list(scope.seasons)
    eps = await _wait_for_episodes(series_id, seasons)
    s = await stack.get_series(series_id)
    if not s:
        raise ToolError("the show disappeared from Sonarr while it was being set up")
    flags = [x for x in s.get("seasons") or [] if x.get("seasonNumber") in seasons]
    if not s.get("monitored") or not all(x.get("monitored") for x in flags):
        s["monitored"] = True
        for x in flags:
            x["monitored"] = True
        await stack.put_series(s)
    in_season = [e for e in eps if e.get("seasonNumber") in seasons]
    on = {e["id"] for e in in_season if scope.covers(e.get("seasonNumber"), e.get("episodeNumber"))}
    off = ({e["id"] for e in in_season} - on - set(keep)) if isinstance(scope, Episodes) else set()
    await stack.monitor_episodes(sorted(on))
    if off:
        await stack.monitor_episodes(sorted(off), False)
    s = await stack.get_series(series_id) or {}
    now_on = {e["id"] for e in await stack.episodes(series_id) if e.get("monitored")}
    unflagged = [x.get("seasonNumber") for x in s.get("seasons") or []
                 if x.get("seasonNumber") in seasons and not x.get("monitored")]
    if not s.get("monitored") or unflagged or not on <= now_on or off & now_on:
        raise ToolError("Sonarr did not keep the monitoring MediaHub set (show monitored: "
                        f"{bool(s.get('monitored'))}, unmonitored seasons: {unflagged}, episodes not monitored: "
                        f"{len(on - now_on)}, episodes still monitored that should not be: {len(off & now_on)}). "
                        "Nothing was searched; check the show in Sonarr.")


def _disk_guard(free: float | None, est: float) -> None:
    if free is None:
        raise ToolError("could not read free disk space; not adding anything")
    if free - est < config.DISK_GUARD_GB:
        raise ToolError(
            f"not enough disk: {free} GB free, this needs ~{est} GB and "
            f"{config.DISK_GUARD_GB:.0f} GB must stay free. Run cleanup_candidates first.")


# --------------------------------------------------------------------------
# releases / search / grab
# --------------------------------------------------------------------------

def _present(found: releases_.Found, target_id: str, source: str,
             extra: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    out = []
    for item in found.ranked:
        rel = item["release"]
        entry = {"target_id": target_id, "source": source, "title": rel.get("title"),
                 "size": rel.get("size")}
        if source == "arr":
            entry.update(guid=rel.get("guid"), indexer_id=rel.get("indexerId"))
        else:
            entry.update(download_url=rel.get("magnetUrl") or rel.get("downloadUrl"),
                         protocol=rel.get("protocol") or "torrent",
                         indexer=rel.get("indexer"), publish_date=rel.get("publishDate"))
        entry.update(extra or {})
        site = int(rel.get("seeders") or 0)
        out.append({
            "release_key": _mint_release(entry),
            "score": round(item["score"], 1), "indexer_track_record": round(item["track"], 2),
            "seeders": item["seeders"], "seeders_confirmed": item["confirmed"], "leechers": rel.get("leechers"),
            "resolution": item["resolution"], "size_gb": item["size_gb"],
            "full_season": item["full_season"], "indexer": clean(rel.get("indexer"), 40),
            "untrusted": untrusted(rel.get("title")),
        })
        if site != item["seeders"]:     # the trackers disagree with the site
            out[-1]["site_seeders"] = site
        if id(rel) in found.opinions:   # only what Jev is sure about; {} means it was asked and is not sure
            out[-1]["jev"] = {k: "yes" if v else "no" for k, v in found.opinions[id(rel)].items()}
    return out


REJECTED_MAX = 15


def _rejected(found: releases_.Found) -> dict[str, Any]:
    """Why releases did not pass: how many broke each rule, and the best-seeded ones one by one.
    Only our own wording outside `untrusted`; Sonarr/Radarr's reasons can quote a release name."""
    if not found.rejected:
        return {}
    counts: dict[str, int] = {}
    for item in found.rejected:
        for kind in {k for k, _ in item["why"]}:
            counts[kind] = counts.get(kind, 0) + 1
    rows = []
    for item in sorted(found.rejected, key=lambda i: -int(i["release"].get("seeders") or 0))[:REJECTED_MAX]:
        rel = item["release"]
        arr = "; ".join(map(str, rel.get("rejections") or [])) if any(k == "arr" for k, _ in item["why"]) else None
        rows.append({"why": [f"{kind}: {text}" for kind, text in item["why"]], "seeders": rel.get("seeders"),
                     "size_gb": gb(rel.get("size")), "resolution": health_.resolution_of(rel.get("quality")),
                     "indexer": clean(rel.get("indexer"), 40), "untrusted": untrusted(rel.get("title"), arr)})
    return {"rejected_by": dict(sorted(counts.items(), key=lambda kv: -kv[1])), "rejected": rows}


async def _find(target_id: str, query: str | None = None) -> releases_.Found:
    """Ranked releases for a target (app/releases.py); a vanished target becomes a ToolError."""
    t = decode_target(target_id, kinds={"q", "m", "s", "e"})
    if query is not None and not query:
        raise ToolError("empty query")
    try:
        return await releases_.find_releases(t, query=query, limit=8)
    except releases_.ReleaseError as exc:
        raise ToolError(str(exc)) from None


async def releases(target_id: str) -> dict[str, Any]:
    found = await _find(target_id)
    return {"target_id": target_id, "found": len(found.results), "passed_filters": len(found.ranked),
            "releases": _present(found, target_id, "arr"), **_rejected(found)}


async def search(target_id: str, query: str) -> dict[str, Any]:
    query = clean(query, 100)
    found = await _find(target_id, query)
    return {"target_id": target_id, "query": query, "found": len(found.results),
            "passed_filters": len(found.ranked),
            "note": "Sonarr/Radarr must still recognise the release name when it is grabbed.",
            "releases": _present(found, target_id, "prowlarr",
                                 {"queue_ids": list(found.context.queue_ids) or None}), **_rejected(found)}


async def grab(release_key: str) -> dict[str, Any]:
    entry = _RELEASES.get(release_key)
    if not entry or time.monotonic() - entry["at"] > _RELEASE_TTL:
        raise ToolError("unknown or expired release_key — call releases() or search() again")
    target_id = entry["target_id"]
    t = ids.decode(target_id)
    used = await requests_store.agent_grabs(target_id)
    if used >= config.AGENT_GRABS_PER_TARGET:
        raise ToolError(f"this item already had {used} agent grabs (limit "
                        f"{config.AGENT_GRABS_PER_TARGET}). Ask " + config.owner() + ", or use remove_blocklist.")
    size_gb = gb(entry.get("size")) or 0.0
    _disk_guard(await stack.disk_free_gb(), size_gb)
    if t.kind == "q":  # replacing a download: drop and blocklist the old one first
        recs = await _find_download(t)
        await stack.queue_remove_bulk(t.app, [r["id"] for r in recs], blocklist=True, search_again=False)
    if entry["source"] == "arr":
        await stack.grab(t.app, entry["guid"], int(entry["indexer_id"]))
        result = {"ok": True, "grabbed": True}
    else:
        decisions = await stack.push_release(
            t.app, title=entry["title"], download_url=entry["download_url"],
            protocol=entry["protocol"], indexer=entry.get("indexer"),
            publish_date=entry.get("publish_date"))
        approved = any(d.get("approved") for d in decisions)
        rej = [x for d in decisions for x in (d.get("rejections") or [])]
        result = {"ok": approved, "grabbed": approved,
                  "untrusted": untrusted(entry["title"], "; ".join(map(str, rej))) if rej else None}
        if not approved:
            raise ToolError("Sonarr/Radarr did not accept that release: "
                            + clean("; ".join(map(str, rej)) or "no reason given", 300))
    await requests_store.add_agent_grab(target_id)
    _RELEASES.pop(release_key, None)
    services.invalidate_status_cache()
    return {**result, "size_gb": size_gb,
            "agent_grabs_left": config.AGENT_GRABS_PER_TARGET - used - 1}


# --------------------------------------------------------------------------
# taste / history
# --------------------------------------------------------------------------

async def taste_view(section: str | None = None) -> dict[str, Any]:
    ledger = await _taste_ledger()
    names = [section] if section else list(ledger.sections)
    return {"last_poll": ledger.last_poll,
            "sections": {n: [taste.to_dict(r) for r in ledger.sections.get(n, [])] for n in names},
            "recent_rating_changes": _read_json_log("rating_changes.json")[-10:]}


async def taste_record(tmdb_id: int, type: str, title: str, verdict: str, year: int | None = None,
                       why: str | None = None, finished: str | None = None,
                       watched: str | None = None) -> dict[str, Any]:
    if verdict not in ("loved", "liked", "meh", "disliked", "unseen", "skip", "not_mine"):
        raise ToolError("verdict must be loved, liked, meh, disliked, unseen, skip or not_mine")
    if type not in ("movie", "tv"):
        raise ToolError("type must be 'movie' or 'tv'")
    today = datetime.now().strftime("%Y-%m-%d")

    def fn(ledger):
        res = taste.record(ledger, tmdb_id=int(tmdb_id), type=type, title=clean(title, 120),
                           year=year, verdict=verdict, why=clean(why, 300) or None,
                           finished=finished, watched=watched, today=today)
        return res, res.changed

    res = await taste.update(config.TASTE_PATH, fn)
    if res.status == "needs_confirm":
        prev = res.previous[1] if res.previous else None
        return {"ok": False, "status": "unchanged",
                "message": (f"Already rated '{prev.verdict if prev else '?'}'. The agent never "
                            + config.personalise("changes an existing rating; {Owner} edits taste.md by hand for that."))}
    return {"ok": True, "status": res.status, "section": res.section, "row": taste.to_dict(res.row)}


SET_RATING_VERDICTS = ("loved", "liked", "meh", "disliked", "skip", "not_mine")


def norm_title(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


async def set_rating(tmdb_id: int, title: str, verdict: str, why: str | None = None) -> dict[str, Any]:
    """Change the rating of a title that is already in the taste ledger, and log the change.

    Unlike taste_record this overwrites. The server cannot tell whether the owner named the
    title themselves; the tool description, the skill and the bot prompt carry that rule.
    The title must match the ledger row, which catches a wrong tmdb_id.
    """
    if verdict not in SET_RATING_VERDICTS:
        raise ToolError("verdict must be loved, liked, meh, disliked, skip or not_mine")
    tmdb_id = int(tmdb_id)
    wanted = norm_title(title)
    if not wanted:
        raise ToolError("name the title you are re-rating")
    why = clean(why, 300) or None
    today = datetime.now().strftime("%Y-%m-%d")
    refusal: list[str] = []

    def fn(ledger):
        hit = taste.find(ledger, tmdb_id)
        if not hit:
            refusal.append("That title is not in the taste ledger. Use taste_record to rate it for the first time.")
            return None, False
        section, row = hit
        have = norm_title(row.title)
        if wanted not in have and have not in wanted:
            refusal.append(f"tmdb:{tmdb_id} is '{clean(row.title, 80)}' in the ledger, not '{clean(title, 80)}'. "
                           "Check the id with taste() or find().")
            return None, False
        before = {"section": section, "verdict": row.verdict, "why": row.why}
        last_poll = ledger.last_poll
        res = taste.record(ledger, tmdb_id=tmdb_id, type=row.type, title=row.title, year=row.year,
                           verdict=verdict, why=why, today=today, force=True)
        ledger.last_poll = last_poll  # a re-rating is not a poll
        if res.status != "unchanged" and why is None:
            res.row.why = None  # the old reason belongs to the old rating
        after = {"section": res.section, "verdict": res.row.verdict, "why": res.row.why}
        return (res, before, after, row.title, row.type), res.changed

    out = await taste.update(config.TASTE_PATH, fn)
    if refusal:
        raise ToolError(refusal[0])
    res, before, after, name, kind = out
    if not res.changed:
        return {"ok": True, "status": "unchanged", "message": f"{clean(name, 80)} is already {verdict}."}
    _log_json("rating_changes.json", {
        "at": _now().isoformat(), "tmdb_id": tmdb_id, "type": kind, "title": clean(name, 120),
        "from": before, "to": after}, keep=200)
    log.info("rating changed tmdb:%s %s -> %s", tmdb_id, before.get("verdict") or before.get("section"),
             after.get("verdict") or after.get("section"))
    return {"ok": True, "status": "changed", "title": clean(name, 120), "from": before, "to": after,
            "logged": True,
            "note": "The previous rating is in the change log (taste() shows recent_rating_changes)."}


async def history(unrated_only: bool = True, limit: int = 30) -> dict[str, Any]:
    """The owner's account plays, collapsed to shows/movies, newest first."""
    ledger = await _taste_ledger()
    secs = await stack.plex_sections()
    guid_by_key: dict[str, dict[str, Any]] = {}
    for sec in secs:
        typ = 1 if sec.get("type") == "movie" else 2 if sec.get("type") == "show" else None
        if typ is None:
            continue
        for item in await stack.plex_library(sec["key"], typ):
            guid_by_key[str(item["ratingKey"])] = item
    seen: dict[str, dict[str, Any]] = {}
    for h in await stack.plex_history():
        if str(h.get("accountID")) != "1":
            continue
        is_ep = h.get("type") == "episode"
        key = str(h.get("grandparentKey", "").rsplit("/", 1)[-1] if is_ep else h.get("ratingKey") or "")
        name = h.get("grandparentTitle") if is_ep else h.get("title")
        if not name or key in seen:
            continue
        item = guid_by_key.get(key) or {}
        g = stack.plex_guids(item)
        seen[key] = {
            "type": "tv" if is_ep else "movie", "title": clean(name, 120),
            "year": item.get("year"), "tmdb_id": int(g["tmdb"]) if g.get("tmdb") else None,
            "last_viewed": datetime.fromtimestamp(h.get("viewedAt") or 0, timezone.utc).strftime("%Y-%m-%d"),
            "finished": bool(item) and (
                (item.get("leafCount") or 0) > 0 and item.get("viewedLeafCount") == item.get("leafCount")
                if is_ep else (item.get("viewCount") or 0) >= 1),
            "in_library": bool(item),
        }
    # Library items viewed on this account that have no history row (older plays).
    for key, item in guid_by_key.items():
        if key in seen or not (item.get("viewCount") or item.get("viewedLeafCount")):
            continue
        g = stack.plex_guids(item)
        is_show = item.get("type") == "show"
        seen[key] = {"type": "tv" if is_show else "movie", "title": clean(item.get("title"), 120),
                     "year": item.get("year"), "tmdb_id": int(g["tmdb"]) if g.get("tmdb") else None,
                     "last_viewed": datetime.fromtimestamp(item.get("lastViewedAt") or 0, timezone.utc).strftime("%Y-%m-%d"),
                     "finished": (item.get("leafCount") or 0) > 0 and item.get("viewedLeafCount") == item.get("leafCount")
                     if is_show else True, "in_library": True}
    rows = sorted(seen.values(), key=lambda r: r["last_viewed"], reverse=True)
    if unrated_only:
        rows = [r for r in rows if not (r["tmdb_id"] and taste.find(ledger, r["tmdb_id"]))]
    return {"note": config.personalise("Plays on {owner}'s account may be someone else's; offer 'Not mine'."),
            "titles": rows[:limit]}


# --------------------------------------------------------------------------
# library: everything on the stack and in Plex
# --------------------------------------------------------------------------

def _watch_state(viewed: int, total: int) -> str:
    if total <= 0:
        return "none"
    if viewed >= total:
        return "all"
    return "partial" if viewed > 0 else "none"


def _taste_of(ledger: taste.Ledger, tmdb_id: Any) -> dict[str, Any] | None:
    hit = taste.find(ledger, int(tmdb_id)) if tmdb_id else None
    if not hit:
        return None
    section, row = hit
    return {"section": section, "rating": row.verdict if section == "Rated" else None,
            "status": row.verdict if section != "Rated" else None}


def _pct(offset: Any, duration: Any) -> int | None:
    return round(100 * offset / duration) if offset and duration else None


def _movie_row(item: dict | None, m: dict | None, ledger: taste.Ledger,
               progress: dict | None) -> dict[str, Any]:
    base = item or m or {}
    g = stack.plex_guids(item) if item else {}
    tmdb = int(g["tmdb"]) if g.get("tmdb") else (m or {}).get("tmdbId")
    views = (item or {}).get("viewCount") or 0
    return {
        "type": "movie", "title": clean(base.get("title"), 120), "year": base.get("year"), "tmdb_id": tmdb,
        "item_id": ids.make("t", "radarr", m["id"]) if m else None,
        "in_plex": item is not None, "on_stack": m is not None,
        "has_file": m.get("hasFile") if m else None, "monitored": m.get("monitored") if m else None,
        "size_gb": gb((m or {}).get("sizeOnDisk")) or 0.0,
        "watched": "all" if views >= 1 else "partial" if progress else "none",
        "in_progress": bool(progress),
        "progress_percent": _pct((progress or {}).get("viewOffset"), (progress or {}).get("duration")),
        "last_viewed": _date((item or {}).get("lastViewedAt")),
        "taste": _taste_of(ledger, tmdb),
    }


def _show_row(item: dict | None, s: dict | None, ledger: taste.Ledger, kids: list[dict] | None,
              episodes: list[dict]) -> dict[str, Any]:
    base = item or s or {}
    g = stack.plex_guids(item) if item else {}
    tmdb = int(g["tmdb"]) if g.get("tmdb") else (s or {}).get("tmdbId")
    arr_seasons = {x.get("seasonNumber"): x for x in (s or {}).get("seasons") or []}
    plex_seasons = {k.get("index"): k for k in kids or [] if k.get("index") is not None}
    live = {e.get("parentIndex") for e in episodes}
    seasons = []
    for n in sorted(set(arr_seasons) | set(plex_seasons)):
        a, p = arr_seasons.get(n), plex_seasons.get(n)
        st = (a or {}).get("statistics") or {}
        seasons.append({
            "season": n, "on_stack": a is not None, "in_plex": p is not None,
            "monitored": a.get("monitored") if a else None,
            "episodes_on_disk": st.get("episodeFileCount") if a else None,
            "episodes_total": st.get("totalEpisodeCount") if a else None,
            "size_gb": gb(st.get("sizeOnDisk")) or 0.0 if a else None,
            "watched": _watch_state(p.get("viewedLeafCount") or 0, p.get("leafCount") or 0) if p else None,
            "watched_episodes": (p.get("viewedLeafCount") or 0) if p else None,
            "in_progress": n in live,
        })
    leaf, viewed = (item or {}).get("leafCount") or 0, (item or {}).get("viewedLeafCount") or 0
    size = ((s or {}).get("statistics") or {}).get("sizeOnDisk")
    return {
        "type": "tv", "title": clean(base.get("title"), 120), "year": base.get("year"), "tmdb_id": tmdb,
        "item_id": ids.make("t", "sonarr", s["id"]) if s else None,
        "in_plex": item is not None, "on_stack": s is not None,
        "monitored": s.get("monitored") if s else None,
        "status": s.get("status") if s else None,
        "size_gb": gb(size) or 0.0,
        "watched": _watch_state(viewed, leaf), "watched_episodes": viewed, "plex_episodes": leaf,
        "in_progress": bool(episodes),
        "in_progress_at": [{"season": e.get("parentIndex"), "episode": e.get("index"),
                            "percent": _pct(e.get("viewOffset"), e.get("duration"))} for e in episodes[:6]],
        "last_viewed": _date((item or {}).get("lastViewedAt")),
        "seasons": seasons,
        "taste": _taste_of(ledger, tmdb),
    }


def _library_download(d: downloads.Download) -> dict[str, Any]:
    """One download as library() shows it. Its size is one record's: every record of a season pack
    carries the whole torrent's size."""
    t = d.torrent
    size, left = d.size, d.sizeleft
    percent = round(float(t["progress"]) * 100, 1) if t and t.get("progress") is not None else (
        round((size - left) / size * 100, 1) if size else None)
    return _stuck(d, {
        "target_id": d.target_id if d.has_hash else None,
        "for": clean(d.title, 120),
        "percent": percent, "eta": d.first.get("timeleft"), "size_gb": gb(size),
        "verdict": d.verdict, "verdict_source": d.verdict_source, "stalled": d.stalled,
        "swarm_state": (t or {}).get("state"), "connected_seeds": (t or {}).get("num_seeds"),
        "untrusted": untrusted(d.release_title),
    })


async def library(type: str | None = None) -> dict[str, Any]:
    """Every movie and show on the stack and in Plex, joined, plus downloads and stalls."""
    if type not in (None, "movie", "tv"):
        raise ToolError("type must be 'movie' or 'tv' (or leave it out for both)")
    want_movies, want_tv = type in (None, "movie"), type in (None, "tv")
    ledger = await _taste_ledger()
    movies = await stack.movies() if want_movies else []
    series = await stack.series_list() if want_tv else []

    plex_error = None
    in_progress_known = True
    plex_movies: list[dict] = []
    plex_shows: list[dict] = []
    prog_movies: dict[str, dict] = {}
    prog_eps: dict[str, list[dict]] = {}
    try:
        for sec in await stack.plex_sections():
            if sec.get("type") == "movie" and want_movies:
                plex_movies += await stack.plex_library(sec["key"], 1)
                try:
                    prog_movies.update({str(x["ratingKey"]): x for x in await stack.plex_in_progress(sec["key"], 1)})
                except Exception:
                    in_progress_known = False
            elif sec.get("type") == "show" and want_tv:
                plex_shows += await stack.plex_library(sec["key"], 2)
                try:
                    for e in await stack.plex_in_progress(sec["key"], 4):
                        prog_eps.setdefault(str(e.get("grandparentRatingKey")), []).append(e)
                except Exception:
                    in_progress_known = False
    except Exception as exc:
        plex_error = clean(exc, 200)
        in_progress_known = False

    sem = asyncio.Semaphore(4)

    async def children(key: str):
        async with sem:
            try:
                return key, await stack.plex_children(key)
            except Exception:
                return key, None
    kids = dict(await asyncio.gather(*(children(str(s["ratingKey"])) for s in plex_shows)))

    movies_by = {str(m.get("tmdbId")): m for m in movies}
    series_by: dict[tuple[str, str], dict] = {}
    for s in series:
        series_by[("tvdb", str(s.get("tvdbId")))] = s
        if s.get("tmdbId"):
            series_by[("tmdb", str(s.get("tmdbId")))] = s

    rows: list[dict[str, Any]] = []
    seen_movies: set[Any] = set()
    for item in plex_movies:
        m = movies_by.get(stack.plex_guids(item).get("tmdb", ""))
        seen_movies.add(m["id"] if m else None)
        rows.append(_movie_row(item, m, ledger, prog_movies.get(str(item["ratingKey"]))))
    rows += [_movie_row(None, m, ledger, None) for m in movies if m["id"] not in seen_movies]
    seen_series: set[Any] = set()
    for item in plex_shows:
        g = stack.plex_guids(item)
        s = series_by.get(("tvdb", g.get("tvdb", ""))) or series_by.get(("tmdb", g.get("tmdb", "")))
        seen_series.add(s["id"] if s else None)
        key = str(item["ratingKey"])
        rows.append(_show_row(item, s, ledger, kids.get(key), prog_eps.get(key, [])))
    rows += [_show_row(None, s, ledger, None, []) for s in series if s["id"] not in seen_series]
    rows.sort(key=lambda r: (r["type"], str(r["title"]).lower()))

    # Downloads (release names stay fenced) and the ones that are stalled.
    view = await downloads.view(await watch.snapshot(), fresh=True)   # library always read the queues live
    if view.queue_errors:
        exc = next(iter(view.queue_errors.values()))
        dl_rows: list[dict[str, Any]] = [{"error": f"could not read the download queue: {clean(exc, 200)}"}]
    else:
        dl_rows = [_library_download(d) for d in view.downloads]

    watching = [{"type": r["type"], "title": r["title"], "item_id": r["item_id"],
                 "where": (r["in_progress_at"] if r["type"] == "tv" else r["progress_percent"])}
                for r in rows if r["in_progress"]]
    try:
        free = await stack.disk_free_gb()
    except Exception:
        free = None
    return {
        "disk_free_gb": free, "disk_guard_gb": config.DISK_GUARD_GB,
        "counts": {"movies": sum(1 for r in rows if r["type"] == "movie"),
                   "shows": sum(1 for r in rows if r["type"] == "tv"),
                   "on_stack_not_in_plex": sum(1 for r in rows if r["on_stack"] and not r["in_plex"]),
                   "in_plex_not_on_stack": sum(1 for r in rows if r["in_plex"] and not r["on_stack"]),
                   "in_progress": len(watching),
                   "stalled_downloads": sum(1 for d in dl_rows if d.get("stalled")),
                   "total_gb": round(sum(r["size_gb"] or 0 for r in rows), 1)},
        "titles": rows,
        "watching_in_progress": watching,
        "downloads": dl_rows,
        "stalled": [d for d in dl_rows if d.get("stalled")],
        "in_progress_known": in_progress_known, "plex_error": plex_error,
        "note": ("item_id is what delete_any takes; titles in Plex but not on the stack have none and "
                 "cannot be deleted through MediaHub. " +
                 config.personalise("Plays on {owner}'s account may be someone else's.")),
    }


# --------------------------------------------------------------------------
# cleanup
# --------------------------------------------------------------------------

async def _plex_shared_plays_recent(days: int) -> set[str]:
    """grandparent/rating keys played by any account other than 1 recently."""
    cutoff = time.time() - days * 86400
    out = set()
    try:
        for h in await stack.plex_history():
            if str(h.get("accountID")) != "1" and (h.get("viewedAt") or 0) >= cutoff:
                out.add(str((h.get("grandparentKey") or h.get("key") or "").rsplit("/", 1)[-1]))
    except Exception:
        pass
    return out


async def _in_progress(rating_key: str) -> bool:
    try:
        return any((leaf.get("viewOffset") or 0) > 0 for leaf in await stack.plex_leaves(rating_key))
    except Exception:
        return True  # unknown → treat as in progress (never delete on doubt)


async def cleanup_scan() -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """(every cleanup candidate, best first; the titles held back and why). Each candidate also carries
    `plex`, its library and Plex key, for the leaving-soon collection."""
    days = config.CLEANUP_MIN_DAYS
    kept = await leaving.kept()
    cutoff = time.time() - days * 86400
    ledger = await _taste_ledger()
    playing = {str(s.get("grandparentRatingKey") or s.get("ratingKey")) for s in await stack.plex_sessions()}
    shared = await _plex_shared_plays_recent(days)
    series_by = {}
    for s in await stack.series_list():
        series_by[("tvdb", str(s.get("tvdbId")))] = s
        if s.get("tmdbId"):
            series_by[("tmdb", str(s.get("tmdbId")))] = s
    movies_by = {str(m.get("tmdbId")): m for m in await stack.movies()}
    cands: list[dict[str, Any]] = []
    blocked: list[dict[str, str]] = []

    def verdict_of(tmdb):
        hit = taste.find(ledger, int(tmdb)) if tmdb else None
        return hit[1].verdict if hit and hit[0] == "Rated" else None

    for sec in await stack.plex_sections():
        if sec.get("type") not in ("movie", "show"):
            continue
        is_show = sec["type"] == "show"
        for item in await stack.plex_library(sec["key"], 2 if is_show else 1):
            g = stack.plex_guids(item)
            key = str(item["ratingKey"])
            plex = {"section": str(sec["key"]), "key": key}
            title = clean(item.get("title"), 120)
            v = verdict_of(g.get("tmdb"))
            arr_item = (series_by.get(("tvdb", g.get("tvdb", ""))) or series_by.get(("tmdb", g.get("tmdb", ""))) if is_show
                        else movies_by.get(g.get("tmdb", "")))
            if not arr_item:
                continue
            why_not = None
            if key in playing:
                why_not = "playing now"
            elif key in shared:
                why_not = "another account watched it recently"
            elif v == "loved":
                why_not = "rated loved"
            elif key in kept:
                why_not = "taken out of the leaving-soon collection in Plex"
            if why_not:
                blocked.append({"title": title, "why": why_not})
                continue
            if not is_show:
                if (item.get("viewCount") or 0) < 1 or (item.get("lastViewedAt") or 0) > cutoff:
                    continue
                size = arr_item.get("sizeOnDisk") or 0
                if size <= 0 or await _in_progress(key):
                    continue
                cands.append({"candidate_id": ids.make("t", "radarr", arr_item["id"]),
                              "scope": "delete_title", "type": "movie", "title": title, "plex": plex,
                              "size_gb": gb(size), "verdict": v,
                              "last_viewed": _date(item.get("lastViewedAt"))})
                continue
            size_total = (arr_item.get("statistics") or {}).get("sizeOnDisk") or 0
            if size_total <= 0:
                continue
            whole = ((item.get("leafCount") or 0) > 0 and item.get("viewedLeafCount") == item.get("leafCount")
                     and (item.get("lastViewedAt") or 0) <= cutoff)
            if whole and not await _in_progress(key):
                cands.append({"candidate_id": ids.make("t", "sonarr", arr_item["id"]),
                              "scope": "delete_title", "type": "tv", "title": title, "plex": plex,
                              "size_gb": gb(size_total), "verdict": v,
                              "last_viewed": _date(item.get("lastViewedAt"))})
                continue
            # Fully watched seasons of a show still in progress.
            season_size = {s.get("seasonNumber"): (s.get("statistics") or {}).get("sizeOnDisk") or 0
                           for s in arr_item.get("seasons") or []}
            done = []
            for season in await stack.plex_children(key):
                n = season.get("index")
                if (n and (season.get("leafCount") or 0) > 0
                        and season.get("viewedLeafCount") == season.get("leafCount")
                        and (season.get("lastViewedAt") or 0) <= cutoff
                        and season_size.get(n, 0) > 0
                        and not await _in_progress(str(season["ratingKey"]))):
                    done.append(n)
            if done:
                cands.append({"candidate_id": ids.make("w", "sonarr", arr_item["id"], ",".join(map(str, done))),
                              "scope": "delete_watched_seasons", "type": "tv", "title": title, "plex": plex,
                              "seasons": done, "size_gb": gb(sum(season_size.get(n, 0) for n in done)),
                              "verdict": v, "last_viewed": _date(item.get("lastViewedAt"))})
    rank = {"disliked": 0, "meh": 1, None: 2, "liked": 3}
    cands.sort(key=lambda c: (rank.get(c["verdict"], 2), -(c["size_gb"] or 0)))
    return cands, blocked


async def cleanup_candidates(free_gb: float | None = None) -> dict[str, Any]:
    found, blocked = await cleanup_scan()
    cands = [{k: v for k, v in c.items() if k != "plex"} for c in found]
    if free_gb:
        picked, total = [], 0.0
        for c in cands:
            if total >= free_gb:
                break
            picked.append(c)
            total += c["size_gb"] or 0
        cands = picked
    out = {"disk_free_gb": await stack.disk_free_gb(), "candidates": cands,
            "total_gb": round(sum(c["size_gb"] or 0 for c in cands), 1),
            "blocked": blocked[:20],
            "note": config.personalise("Watched on {owner}'s account — may be someone else in the house. "
                                       + _CONFIRM_NOTE[delete_any_mode()])}
    if clash := leaving.clashes():
        out["leaving_soon_problem"] = ("LEAVING_SOON is the name of a collection MediaHub did not make, so nothing "
                                       "is shown in: " + ", ".join(clean(c, 60) for c in clash))
    return out


# How deleting works, for cleanup_candidates' note: delete() of a candidate never needs a code;
# delete_any (a title that is not a candidate) follows its mode.
_DELETE_NOTE = ("delete() of a candidate needs no code: {owner} confirms it in a form, or it runs bounded where "
                "no form can be shown. ")
_CONFIRM_NOTE = {
    "code": _DELETE_NOTE + "delete_any (a title that is not a candidate) needs a one-time code sent to {owner}.",
    "no_code": _DELETE_NOTE + "delete_any (a title that is not a candidate) needs no code.",
    "disabled": _DELETE_NOTE + ("delete_any (a title that is not a candidate) is disabled: it needs a code and "
                                "there is no alert channel to send one."),
}


def _date(ts: Any) -> str | None:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d") if ts else None


# --------------------------------------------------------------------------
# the small JSON logs (rating changes here; deletions in app/deletions.py)
# --------------------------------------------------------------------------

def _json_log_path(name: str):
    return config.REQUESTS_PATH.with_name(name)


def _read_json_log(name: str) -> list[dict[str, Any]]:
    data = jsonstore.load(_json_log_path(name), [])
    return data if isinstance(data, list) else []


def _log_json(name: str, row: dict[str, Any], *, keep: int) -> None:
    """Append one row, keeping the newest `keep`."""
    jsonstore.write_json(_json_log_path(name), (_read_json_log(name) + [row])[-keep:])


# --------------------------------------------------------------------------
# destructive: what the confirm form shows, and delete_any's mode
# --------------------------------------------------------------------------
# The destructive tools themselves are app/confirm.py (delete, delete_any, remove_blocklist: how each is
# confirmed) and app/deletions.py (the delete, its log, undo).

async def plan_remove_blocklist(target_id: str) -> tuple[str, dict[str, Any]]:
    """Check a remove+blocklist target (q:...) against the queue; return (summary, payload). The
    summary is what the confirm form shows."""
    t = decode_target(target_id, kinds={"q"})
    recs = await _find_download(t)
    r0 = recs[0]
    name = (r0.get("series") or r0.get("movie") or {}).get("title") or "a download"
    return (f"Remove and blocklist the download for {clean(name, 80)} ({len(recs)} item(s), "
            f"{gb(r0.get('size')) or '?'} GB); {t.app} will search for another release",
            {"app": t.app, "queue_ids": [r["id"] for r in recs]})


# delete_any (any title or seasons the owner names, not only cleanup candidates) has an optional
# gate, DELETE_ANY_REQUIRE_CODE (on by default): a one-time code sent to the owner through the alert
# channel (app/deletions.py, CodeGate). With the code required and no alert channel, delete_any is disabled.

DELETE_ANY_DISABLED = (
    "delete_any is disabled because there is no alert channel to send the confirmation code to. "
    "Set NOTIFIER=telegram (with TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID) or a webhook, or switch to "
    "no-code mode (DELETE_ANY_REQUIRE_CODE=false, which removes the confirmation step and its "
    "protection against a wrong or tricked delete). Bounded delete of cleanup candidates still works.")


def delete_any_mode() -> str:
    """"code" (confirmation code required), "no_code" (owner opted out) or "disabled" (code required, no channel)."""
    if not config.DELETE_ANY_REQUIRE_CODE:
        return "no_code"
    return "code" if notify.enabled() else "disabled"
