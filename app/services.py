"""The status snapshot: Sonarr, Radarr, Prowlarr, Plex, qBittorrent and Bazarr in one poll.

Read-only: the writes (refresh, recheck, resume, indexer tests) live in stack.py, and the
transport (URLs, API keys, queue paging, qBittorrent login) in clients.py.

Every function here is defensive: if a service is down or slow it returns a
"down" result rather than raising, so one dead service never blanks the whole
dashboard. They're all polled concurrently, so a page load takes about as long
as the slowest single service instead of the sum of them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from . import clients, config

log = logging.getLogger("mediahub.services")

# One poll of every service costs several seconds and wakes every app.
# The page and MCP status share this snapshot instead of each firing
# their own. Actions call invalidate_status_cache() so a click is not stale.
STATUS_CACHE_SECONDS = 45.0
_status_cache: dict[str, Any] | None = None
_status_cache_at: float = 0.0
_generation = 0                 # bumped by invalidate_status_cache(); caches built on the snapshot's window check it
_status_lock = asyncio.Lock()


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def _bytes_to_gb(n: float | None) -> float | None:
    if n is None:
        return None
    return round(n / (1024 ** 3), 1)


def _down(name: str, url: str, error: str) -> dict[str, Any]:
    return {"name": name, "url": url, "up": False, "version": None, "error": error}


def _skip_managed_health(source: str) -> bool:
    """Health checks that are expected noise on pinned stacks (Docker pins)."""
    if not config.PINNED_STACK:
        return False
    return source in ("UpdateCheck",)


# --------------------------------------------------------------------------
# Sonarr / Radarr  (identical v3 API, so one set of functions covers both)
# --------------------------------------------------------------------------

async def _arr_get(client: httpx.AsyncClient, app: str, path: str, **params):
    """One GET on sonarr, radarr or prowlarr. Raises on HTTP errors (friendly_error reads them)."""
    r = await client.get(clients.arr_url(app, path), headers=clients.arr_headers(app),
                         params=params or None)
    r.raise_for_status()
    return r.json()


async def _arr_queue(client: httpx.AsyncClient, app: str) -> list[dict[str, Any]]:
    return await clients.queue_pages(lambda params: _arr_get(client, app, "queue", **params))


async def _arr_snapshot(client: httpx.AsyncClient, name: str) -> dict[str, Any]:
    """Status + health warnings + download queue + disk space for one *arr app."""
    app = name.lower()
    base, key = clients.arr_creds(app)
    if not key:
        return {
            "service": _down(name, base, "No API key set — run sync-runtime-secrets.ps1 or edit secrets.env"),
            "problems": [], "queue": [], "disks": [],
        }

    try:
        status = await _arr_get(client, app, "system/status")
    except Exception as exc:
        return {
            "service": _down(name, base, clients.friendly_error(exc)),
            "problems": [], "queue": [], "disks": [],
        }

    service = {
        "name": name,
        "url": base,
        "up": True,
        "version": status.get("version"),
        "error": None,
    }

    # These three are independent — fetch them at the same time.
    health, queue_records, diskspace = await asyncio.gather(
        _arr_get(client, app, "health"),
        _arr_queue(client, app),
        _arr_get(client, app, "diskspace"),
        return_exceptions=True,
    )
    # diskspace hits SMB-backed paths and often loses the shared-client race.
    if not isinstance(diskspace, list):
        try:
            async with httpx.AsyncClient(
                timeout=config.TIMEOUT * 2, follow_redirects=True,
            ) as disk_client:
                diskspace = await _arr_get(disk_client, app, "diskspace")
        except Exception:
            diskspace = []

    problems: list[dict[str, Any]] = []
    queue: list[dict[str, Any]] = []
    disks: list[dict[str, Any]] = []

    # --- health checks (the *arr apps' own self-diagnosis) ---
    if isinstance(health, list):
        for item in health:
            source = item.get("source") or "Health check"
            if _skip_managed_health(source):
                continue
            problems.append({
                "id": f"{name.lower()}:health:{source}",
                "service": name,
                "kind": "health",
                "severity": (item.get("type") or "warning").lower(),
                "title": item.get("source") or "Health check",
                "detail": item.get("message") or "",
                "link": item.get("wikiUrl"),
                # An indexer warning here is really a Prowlarr question, so it
                # gets Prowlarr's test button.
                "actions": _indexer_actions(source),
            })

    # --- download queue ---
    if isinstance(queue_records, list):
        for rec in queue_records:
            size = rec.get("size") or 0
            left = rec.get("sizeleft") or 0
            percent = round((size - left) / size * 100, 1) if size else 0.0
            quality = rec.get("quality") or {}
            qinfo = quality.get("quality") if isinstance(quality, dict) else {}
            if not isinstance(qinfo, dict):
                qinfo = {}

            queue.append({
                "service": name,
                "id": rec.get("id"),
                "title": rec.get("title") or "(untitled)",
                "status": rec.get("status"),
                "state": rec.get("trackedDownloadState"),
                "percent": percent,
                "size_gb": _bytes_to_gb(size),
                "size": size,
                "sizeleft": left,
                "eta": rec.get("timeleft"),
                "indexer": rec.get("indexer"),
                "download_id": rec.get("downloadId"),
                "movie_id": rec.get("movieId"),
                "episode_id": rec.get("episodeId"),
                "series_id": rec.get("seriesId"),
                "resolution": qinfo.get("resolution"),
                "quality_name": qinfo.get("name"),
                "added": rec.get("added"),
                "protocol": rec.get("protocol"),
                "tracked_status": rec.get("trackedDownloadStatus"),
            })

            # An item is a problem if the *arr app flagged it, not just if it's slow.
            tracked = (rec.get("trackedDownloadStatus") or "ok").lower()
            if tracked in ("warning", "error"):
                messages = []
                for sm in rec.get("statusMessages") or []:
                    messages.extend(sm.get("messages") or [])
                if rec.get("errorMessage"):
                    messages.append(rec["errorMessage"])

                problems.append({
                    "id": f"{name.lower()}:queue:{rec.get('id')}",
                    "service": name,
                    "kind": "queue",
                    "severity": "error" if tracked == "error" else "warning",
                    "title": rec.get("title") or "(untitled)",
                    "detail": " | ".join(messages) or f"Stuck in state: {rec.get('trackedDownloadState')}",
                    "link": None,
                    # These map to buttons in the UI.
                    "actions": [
                        {"label": "Remove + blocklist", "action": "queue_remove",
                         "params": {"service": name.lower(), "id": rec.get("id")}},
                        {"label": "Re-check downloads", "action": "queue_refresh",
                         "params": {"service": name.lower()}},
                    ],
                })

    # --- disk space ---
    if isinstance(diskspace, list):
        for d in diskspace:
            total = d.get("totalSpace") or 0
            free = d.get("freeSpace") or 0
            if not total:
                continue
            used_pct = round((total - free) / total * 100, 1)
            disks.append({
                "service": name,
                "path": d.get("path"),
                "label": d.get("label") or "",
                "free_gb": _bytes_to_gb(free),
                "total_gb": _bytes_to_gb(total),
                "used_percent": used_pct,
            })
            if used_pct >= 95:
                problems.append({
                    "id": f"{name.lower()}:disk:{d.get('path')}",
                    "service": name,
                    "kind": "disk",
                    "severity": "error" if used_pct >= 98 else "warning",
                    "title": f"Disk {d.get('path')} is {used_pct}% full",
                    "detail": f"{_bytes_to_gb(free)} GB free of {_bytes_to_gb(total)} GB.",
                    "link": None,
                    "actions": [],
                })

    return {"service": service, "problems": problems, "queue": queue, "disks": disks}


# --------------------------------------------------------------------------
# Prowlarr  (v1 API — same shape as the *arr apps, different version prefix)
# --------------------------------------------------------------------------

async def prowlarr_snapshot(client: httpx.AsyncClient) -> dict[str, Any]:
    """Status and health warnings. Prowlarr has no queue or disks of its own."""
    base, key = clients.arr_creds("prowlarr")
    if not key:
        return {"service": _down("Prowlarr", base, "No API key set — run sync-runtime-secrets.ps1 or edit secrets.env"),
                "problems": []}

    try:
        status = await _arr_get(client, "prowlarr", "system/status")
    except Exception as exc:
        return {"service": _down("Prowlarr", base, clients.friendly_error(exc)), "problems": []}

    service = {"name": "Prowlarr", "url": base, "up": True,
               "version": status.get("version"), "error": None}

    problems: list[dict[str, Any]] = []
    try:
        for item in await _arr_get(client, "prowlarr", "health") or []:
            source = item.get("source") or "Health check"
            if _skip_managed_health(source):
                continue
            problems.append({
                "id": f"prowlarr:health:{source}",
                "service": "Prowlarr",
                "kind": "health",
                "severity": (item.get("type") or "warning").lower(),
                "title": source,
                "detail": item.get("message") or "",
                "link": item.get("wikiUrl"),
                "actions": _indexer_actions(source),
            })
    except Exception:
        pass  # Health is a nice-to-have; being up is the signal.

    return {"service": service, "problems": problems}


def _indexer_actions(source: str) -> list[dict[str, Any]]:
    """The Test-all button, but only on warnings that are actually about indexers.

    Used by Sonarr and Radarr too: when they report an indexer failing, Prowlarr
    is where you test it, so their warning gets the button as well.
    """
    if not config.PROWLARR_API_KEY or "indexer" not in source.lower():
        return []
    return [{"label": "Test all indexers", "action": "prowlarr_test", "params": {}}]


# --------------------------------------------------------------------------
# Plex
# --------------------------------------------------------------------------

async def plex_snapshot(client: httpx.AsyncClient) -> dict[str, Any]:
    """Up/down, version and who is watching. now_playing_ok is False when the sessions could not
    be read, so an empty now_playing then means "don't know", not "nobody is watching"."""
    base, token = config.PLEX_URL, config.PLEX_TOKEN
    if not token:
        return {"service": _down("Plex", base, "No token set — edit secrets.env"),
                "now_playing": [], "now_playing_ok": False}

    headers = {"X-Plex-Token": token, "Accept": "application/json"}
    try:
        r = await client.get(f"{base}/", headers=headers)
        r.raise_for_status()
        container = r.json().get("MediaContainer", {})
    except Exception as exc:
        return {"service": _down("Plex", base, clients.friendly_error(exc)),
                "now_playing": [], "now_playing_ok": False}

    service = {
        "name": "Plex",
        "url": base,
        "up": True,
        "version": container.get("version"),
        "error": None,
    }

    now_playing: list[dict[str, Any]] = []
    now_playing_ok = False
    try:
        r = await client.get(f"{base}/status/sessions", headers=headers)
        r.raise_for_status()
        # A reply without MediaContainer is not a sessions answer; an idle one has no Metadata.
        sessions = r.json()["MediaContainer"].get("Metadata", []) or []
        for s in sessions:
            # Episodes carry the show name in grandparentTitle.
            title = s.get("grandparentTitle") or s.get("title") or "(unknown)"
            sub = s.get("title") if s.get("grandparentTitle") else None
            player = (s.get("Player") or {})
            now_playing.append({
                "title": title,
                "subtitle": sub,
                "user": (s.get("User") or {}).get("title"),
                "player": player.get("title"),
                "state": player.get("state"),
            })
        now_playing_ok = True
    except Exception:
        pass  # The server being up is the signal for the card; now_playing_ok stays False.

    return {"service": service, "now_playing": now_playing, "now_playing_ok": now_playing_ok}


# --------------------------------------------------------------------------
# qBittorrent  (cookie auth — log in, then reuse the session cookie)
# --------------------------------------------------------------------------

async def qbit_snapshot(client: httpx.AsyncClient) -> dict[str, Any]:
    base = config.QBIT_URL
    empty = {"service": None, "torrents": [], "transfer": {}}

    try:
        # qBittorrent can be configured to skip auth on localhost; without QBIT_USER
        # qbit_login does nothing and the API is tried without a login.
        try:
            await clients.qbit_login(client)
        except clients.QbitLoginError:
            return {**empty, "service": _down("qBittorrent", base,
                                              "Login rejected — check QBIT_USER / QBIT_PASS")}

        r = await client.get(clients.qbit_url("app/version"))
        r.raise_for_status()
        version = r.text.strip()
    except Exception as exc:
        return {**empty, "service": _down("qBittorrent", base, clients.friendly_error(exc))}

    service = {"name": "qBittorrent", "url": base, "up": True, "version": version, "error": None}

    torrents: list[dict[str, Any]] = []
    transfer: dict[str, Any] = {}

    try:
        info_res, transfer_res = await asyncio.gather(
            client.get(clients.qbit_url("torrents/info")),
            client.get(clients.qbit_url("transfer/info")),
            return_exceptions=True,
        )
        if isinstance(transfer_res, httpx.Response) and transfer_res.is_success:
            t = transfer_res.json()
            transfer = {
                "dl_speed_mbps": round((t.get("dl_info_speed") or 0) / 1_000_000, 2),
                "up_speed_mbps": round((t.get("up_info_speed") or 0) / 1_000_000, 2),
            }
        if isinstance(info_res, httpx.Response) and info_res.is_success:
            for t in info_res.json():
                state = t.get("state") or ""
                torrents.append({
                    "hash": t.get("hash"),
                    "name": t.get("name"),
                    "state": state,
                    "percent": round((t.get("progress") or 0) * 100, 1),
                    "size_gb": _bytes_to_gb(t.get("size")),
                    "dl_speed_mbps": round((t.get("dlspeed") or 0) / 1_000_000, 2),
                    "seeders": t.get("num_seeds") or 0,
                    "dlspeed": t.get("dlspeed") or 0,
                    "downloaded": t.get("downloaded") or 0,
                    "amount_left": t.get("amount_left") or 0,
                    "added_on": t.get("added_on"),
                })
    except Exception:
        pass

    return {"service": service, "torrents": torrents, "transfer": transfer}


# --------------------------------------------------------------------------
# Bazarr  (English subtitles next to each file)
# --------------------------------------------------------------------------

async def bazarr_snapshot(client: httpx.AsyncClient) -> dict[str, Any]:
    """Up/down + version. Missing-sub counts are a nice-to-have on the card."""
    base, key = config.BAZARR_URL, config.BAZARR_API_KEY
    if not key:
        return {"service": _down("Bazarr", base, "No API key set — run sync-runtime-secrets.ps1 or edit secrets.env")}

    try:
        # Bazarr 1.6 can block its authenticated status endpoint while startup
        # jobs hold the database. The anonymous ping is the intended liveness
        # check and does not contend with those jobs.
        r = await client.get(f"{base}/api/system/ping")
        r.raise_for_status()
    except Exception as exc:
        return {"service": _down("Bazarr", base, clients.friendly_error(exc))}

    return {
        "service": {
            "name": "Bazarr",
            "url": base,
            "up": True,
            "version": None,
            "error": None,
        }
    }


_SEVERITY = {"error": 0, "warning": 1, "notice": 2, "info": 3}


def sort_problems(problems: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Errors first, then warnings: the top of the list is what needs attention. Stable."""
    return sorted(problems, key=lambda p: _SEVERITY.get(p.get("severity"), 9))


def invalidate_status_cache() -> None:
    """Drop the shared snapshot (and the downloads view's join, app/downloads.py). The next read
    polls the stack again."""
    global _status_cache_at, _generation
    _status_cache_at = 0.0
    _generation += 1


def cache_generation() -> int:
    """Changes every time invalidate_status_cache() runs."""
    return _generation


async def gather_status() -> dict[str, Any]:
    """Poll every service at once and fold the results into one payload.

    Repeat reads inside STATUS_CACHE_SECONDS return the same snapshot, so the
    page and repeated MCP status calls do not each wake every service.
    """
    global _status_cache, _status_cache_at
    now = time.monotonic()
    if _status_cache is not None and now - _status_cache_at < STATUS_CACHE_SECONDS:
        return _status_cache
    async with _status_lock:
        now = time.monotonic()
        if _status_cache is not None and now - _status_cache_at < STATUS_CACHE_SECONDS:
            return _status_cache
        data = await _gather_status()
        _status_cache = data
        _status_cache_at = time.monotonic()
        return data


async def _gather_status() -> dict[str, Any]:
    limits = httpx.Limits(max_connections=40, max_keepalive_connections=20)
    async with httpx.AsyncClient(
        timeout=config.TIMEOUT, follow_redirects=True, limits=limits,
    ) as client:
        sonarr, radarr, prowlarr, plex, qbit, bazarr = await asyncio.gather(
            _arr_snapshot(client, "Sonarr"),
            _arr_snapshot(client, "Radarr"),
            prowlarr_snapshot(client),
            plex_snapshot(client),
            qbit_snapshot(client),
            bazarr_snapshot(client),
        )

    services = [sonarr["service"], radarr["service"], prowlarr["service"], plex["service"]]
    if qbit["service"]:
        services.append(qbit["service"])
    if bazarr["service"]:
        services.append(bazarr["service"])

    # qBittorrent's torrent problems are not here: they need the download verdict (app/downloads.py).
    problems = sort_problems(sonarr["problems"] + radarr["problems"] + prowlarr["problems"])

    return {
        "services": services,
        "problems": problems,
        "queue": sonarr["queue"] + radarr["queue"],
        "disks": sonarr["disks"] + radarr["disks"],
        "torrents": qbit["torrents"],
        "transfer": qbit["transfer"],
        "now_playing": plex["now_playing"],
        "now_playing_ok": plex["now_playing_ok"],
    }
