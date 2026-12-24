"""Deletions: removing a title, some of its seasons or some episodes, and bringing it back.

The interface is four calls:

    plan(target_or_item, scope=None) -> Plan
        What a delete would remove, checked against live state and read once. scope=None: a cleanup
        candidate id (t:/w:) for the `delete` tool, re-checked against cleanup_candidates(). A Scope:
        an item_id (t:) from library() for delete_any, any title the owner names.
        Refused while Sonarr/Radarr has no recycle bin: the files would be gone for good.
    execute(plan, confirmation, reason=None) -> Receipt
        Do it. confirmation is "approved" (the owner ticked the confirm form), "bounded" (no form;
        app/confirm.py has already applied the bounded-mode limits) or Code(...) for delete_any,
        which is refused while the title is playing and, when DELETE_ANY_REQUIRE_CODE is on, goes
        through the one-time code gate (`codes`) first.
    undo(undo_id) -> Restored
        Bring a delete from the last 7 days back: files out of the recycle bin, title back in the *arr.
    history() -> {"count", "deletes": [Entry], "undo"}
        Every delete in the log, newest first, with whether and how it can still be undone.

Behind it, this module owns: recording which files a delete removes (so undo can put them back),
removing the seeding torrents that hold the same files, the deletion log (data/deletions.json, 30
days; a delete that fails part-way is logged too, with "[FAILED part-way]", whichever way it was
confirmed), the 7-day undo window and the undo steps text, the bot_action alerts, and invalidating
the status cache after a change. remove_blocklist is not a deletion (app/confirm.py), but its rows
share the log, so the log object (`deletion_log`) is part of the interface too.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import logging
import os
import re
import secrets
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import config, jsonstore, notify, services, stack, tools
from .scope import WHOLE, Episodes, Scope, Whole
from .tools import ToolError, clean, gb

log = logging.getLogger("mediahub.deletions")

RECYCLE_DAYS = 7            # the *arr recycle bin keeps files this long: the undo window
LOG_DAYS = 30               # rows older than this drop out of deletions.json

Receipt = dict[str, Any]    # what execute returns: the tool result (status "done", or "code_sent")
Restored = dict[str, Any]   # what undo returns: the tool result (status "restored")
Entry = dict[str, Any]      # one delete in history()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# the plan
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Plan:
    """One delete, checked and read once: everything execute needs.

    `scope` is what goes (an Episodes plan is narrowed to the episodes that have files); `asked`
    is the scope as asked for, which a delete_any code is bound to. `files`, `folder` and
    `season_numbers` are what the log records for undo (empty / None when the files could not be
    read: the delete still goes ahead and undo falls back to manual steps)."""

    target: str                          # the candidate id or item_id it was made from
    action: str                          # delete_title | delete_watched_seasons | delete_any
    app: str                             # sonarr | radarr
    arr_id: int
    name: str                            # the title, cleaned
    tmdb_id: int | None
    scope: Scope
    asked: Scope
    summary: str
    size_gb: float | None
    folder: str | None
    files: tuple[dict[str, Any], ...]    # {"path", "size"} for each file removed
    season_numbers: tuple[int, ...] | None
    file_ids: tuple[int, ...] | None     # Seasons/Episodes: episode files to delete (None: unread)
    episode_ids: tuple[int, ...] = ()    # Episodes: the episodes to unmonitor
    series: dict[str, Any] | None = None  # Seasons: the show as read, to unmonitor those seasons


async def plan(target_or_item: str, scope: Scope | None = None) -> Plan:
    """What deleting this would do, validated against live state. Refusals are ToolErrors."""
    made = await (_plan_candidate(target_or_item) if scope is None else _plan_any(target_or_item, scope))
    await _needs_recycle_bin(made.app)
    return made


async def _needs_recycle_bin(app: str) -> None:
    """Refuse a delete that could never be undone: without a recycle bin folder (the default in
    Sonarr and Radarr) the app deletes files for good."""
    name = app.capitalize()
    try:
        folder = await stack.recycle_bin(app)
    except Exception:
        raise ToolError(f"could not check whether {name} has a recycle bin; not deleting") from None
    if not folder:
        raise ToolError(f"{name} has no recycle bin, so this delete could not be undone. Nothing was deleted. "
                        f"Set one first: run `setup wire` (INSTALL.md 5.5), or in {name} under Settings > Media "
                        "Management > Recycling Bin, for example /media/.recyclebin.")


async def _still_candidate(target_id: str) -> None:
    current = await tools.cleanup_candidates()
    if not any(c["candidate_id"] == target_id for c in current["candidates"]):
        raise ToolError("that is no longer a cleanup candidate (watched recently, in progress, "
                        "or rated loved)")


async def _plan_candidate(target_id: str) -> Plan:
    """A cleanup candidate: a whole title (t:) or its watched seasons (w:), still a candidate now."""
    t = tools.decode_target(target_id, kinds={"t", "w"})
    if t.kind == "t":
        item = await (stack.get_movie(t.int_key) if t.app == "radarr" else stack.get_series(t.int_key))
        if not item:
            raise ToolError("that title is no longer in Sonarr/Radarr")
        await _still_candidate(target_id)
        size = item.get("sizeOnDisk") or (item.get("statistics") or {}).get("sizeOnDisk")
        summary = (f"Delete {clean(item.get('title'), 80)} entirely ({gb(size)} GB). "
                   "Files and the Sonarr/Radarr entry are removed.")
        return await _with_files(target_id, "delete_title", t.app, t.int_key, item, Scope.from_target(t),
                                 summary, gb(size))
    scope = Scope.from_target(t)
    item = await stack.get_series(t.int_key)
    if not item:
        raise ToolError("that show is no longer in Sonarr")
    await _still_candidate(target_id)
    size = sum((s.get("statistics") or {}).get("sizeOnDisk") or 0
               for s in item.get("seasons") or [] if scope.covers(s.get("seasonNumber")))
    summary = (f"Delete {clean(item.get('title'), 80)} season(s) {', '.join(map(str, scope.seasons))} "
               f"({gb(size)} GB). The show stays; those seasons are unmonitored.")
    return await _with_files(target_id, "delete_watched_seasons", "sonarr", t.int_key, item, scope, summary, gb(size))


async def _plan_any(item_id: str, scope: Scope) -> Plan:
    """delete_any: any title (t:) from library(), whole or the seasons/episodes asked for."""
    t = tools.decode_target(item_id, kinds={"t"})
    item = await (stack.get_movie(t.int_key) if t.app == "radarr" else stack.get_series(t.int_key))
    if not item:
        raise ToolError("that title is no longer in Sonarr/Radarr (library() lists what can be deleted)")
    name = clean(item.get("title"), 80)
    if t.app == "radarr":
        if not isinstance(scope, Whole):
            raise ToolError("a movie has no seasons or episodes; leave them out")
        size = item.get("sizeOnDisk") or (item.get("statistics") or {}).get("sizeOnDisk")
        return await _with_files(item_id, "delete_any", "radarr", t.int_key, item, WHOLE,
                                 f"Delete {name} entirely ({gb(size) or 0} GB)", gb(size))
    by_num = {s.get("seasonNumber"): s for s in item.get("seasons") or []}
    if isinstance(scope, Whole):
        size = (item.get("statistics") or {}).get("sizeOnDisk")
        return await _with_files(item_id, "delete_any", "sonarr", t.int_key, item, WHOLE,
                                 f"Delete {name} entirely ({gb(size) or 0} GB)", gb(size))
    missing = [n for n in scope.seasons if n not in by_num]
    if missing:
        raise ToolError(f"{name} has no season(s) {missing}; it has {sorted(by_num)}")
    if isinstance(scope, Episodes):
        return await _plan_episodes(item_id, t.int_key, item, name, scope)
    empty = [n for n in scope.seasons if not (by_num[n].get("statistics") or {}).get("sizeOnDisk")]
    if empty:
        raise ToolError(f"season(s) {empty} of {name} have no files on disk; nothing to delete there")
    size = sum((by_num[n].get("statistics") or {}).get("sizeOnDisk") or 0 for n in scope.seasons)
    return await _with_files(item_id, "delete_any", "sonarr", t.int_key, item, scope,
                             f"Delete {name} season(s) {', '.join(map(str, scope.seasons))} ({gb(size) or 0} GB)",
                             gb(size))


async def _plan_episodes(item_id: str, series_id: int, item: dict[str, Any], name: str,
                         scope: Episodes) -> Plan:
    """Some episodes of one season: which files go, and that no kept episode shares one."""
    season, episodes = scope.season, list(scope.episodes)
    eps = [e for e in await stack.episodes(series_id) if e.get("seasonNumber") == season]
    by_num = {e.get("episodeNumber"): e for e in eps}
    absent = [n for n in episodes if n not in by_num]
    if absent:
        raise ToolError(f"{name} season {season} has no episode(s) {absent}; it has "
                        f"{sorted(n for n in by_num if n is not None)}")
    chosen = [by_num[n] for n in episodes]
    empty = [e["episodeNumber"] for e in chosen if not e.get("hasFile")]
    if len(empty) == len(chosen):
        raise ToolError(f"episode(s) {empty} of {name} season {season} have no files on disk; nothing to delete there")
    file_ids = sorted({e["episodeFileId"] for e in chosen if e.get("hasFile") and e.get("episodeFileId")})
    shared = sorted({e["episodeNumber"] for e in eps if e.get("episodeFileId") in file_ids
                     and e.get("episodeNumber") not in episodes})
    if shared:
        raise ToolError(f"one file holds more than one episode: deleting {episodes} would also remove "
                        f"episode(s) {shared}. Name those too, or leave these out.")
    efiles = await stack.episode_files(series_id)
    sizes = {f.get("id"): f.get("size") or 0 for f in efiles}
    size = sum(sizes.get(i, 0) for i in file_ids)
    narrowed = Episodes(season, tuple(e["episodeNumber"] for e in chosen if e.get("hasFile")))
    rec = _recorded("sonarr", item, narrowed, efiles, only=set(file_ids))
    return Plan(target=item_id, action="delete_any", app="sonarr", arr_id=series_id, name=name,
                tmdb_id=item.get("tmdbId"), scope=narrowed, asked=scope,
                summary=f"Delete {name} season {season} episode(s) {', '.join(map(str, episodes))} ({gb(size) or 0} GB)",
                size_gb=gb(size), file_ids=tuple(file_ids), episode_ids=tuple(e["id"] for e in chosen), **rec)


async def _with_files(target: str, action: str, app: str, arr_id: int, item: dict[str, Any], scope: Scope,
                      summary: str, size_gb: float | None) -> Plan:
    """A whole-title or seasons plan, with the files it removes. For a show that is one episode-file
    read, best effort: if it fails the delete still goes ahead and undo falls back to manual steps."""
    efiles: list[dict[str, Any]] | None = None
    if app == "sonarr":
        try:
            efiles = await stack.episode_files(arr_id)
        except Exception as exc:
            log.warning("could not record files before delete: %s", exc.__class__.__name__)
    file_ids = None
    if isinstance(scope, Whole):
        file_ids = ()
    elif efiles is not None:
        file_ids = tuple(f["id"] for f in efiles if scope.covers(f.get("seasonNumber")))
    return Plan(target=target, action=action, app=app, arr_id=arr_id, name=clean(item.get("title"), 80),
                tmdb_id=item.get("tmdbId"), scope=scope, asked=scope, summary=summary, size_gb=size_gb,
                file_ids=file_ids, series=item if app == "sonarr" and not isinstance(scope, Whole) else None,
                **_recorded(app, item, scope, efiles))


def _recorded(app: str, item: dict[str, Any], scope: Scope, efiles: list[dict[str, Any]] | None,
              only: set[int] | None = None) -> dict[str, Any]:
    """The files (and folder) a delete removes, as the log records them for undo_delete."""
    if app == "radarr":
        f = item.get("movieFile") or {}
        return {"folder": item.get("path"), "season_numbers": (),
                "files": ({"path": f["path"], "size": f.get("size")},) if f.get("path") else ()}
    if efiles is None:
        return {"folder": None, "season_numbers": None, "files": ()}
    files = [f for f in efiles if f.get("path") and scope.covers(f.get("seasonNumber"))
             and (not only or f.get("id") in only)]
    return {"folder": item.get("path"),
            "files": tuple({"path": f["path"], "size": f.get("size")} for f in files)[:2000],
            "season_numbers": tuple(sorted({f.get("seasonNumber") for f in files
                                            if f.get("seasonNumber") is not None}))}


# --------------------------------------------------------------------------
# the confirmation-code gate (delete_any)
# --------------------------------------------------------------------------

class CodeGate:
    """delete_any's one-time code. A six-digit code goes to the owner through the alert channel;
    the owner types it into their own message. It is bound to one item and scope (Scope.key),
    single use, valid 10 minutes, three tries; at most 3 codes per 10 minutes, and three wrong
    tries block new codes for 10 minutes. The code is never returned by a tool, logged, or kept in
    clear (only a salted hash). One gate per process (`codes`); tests make their own."""

    MINUTES = 10
    TRIES = 3
    PER_WINDOW = 3           # new codes per 10 minutes
    LOCK_MINUTES = 10

    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or _now
        self.reset()

    def reset(self) -> None:
        """Forget the live code, the send history and any lockout."""
        self._live: dict[str, Any] = {}       # key, salt, digest, label, expires, tries
        self._issued: list[datetime] = []
        self._locked_until: datetime | None = None

    @staticmethod
    def _digest(salt: str, digits: str) -> str:
        return hashlib.sha256(f"{salt}:{digits}".encode()).hexdigest()

    def _refuse_if_locked(self) -> None:
        if self._locked_until and self._clock() < self._locked_until:
            raise ToolError("Too many wrong codes. New codes are blocked until "
                            f"{self._locked_until.astimezone().strftime('%H:%M')}.")

    async def issue(self, key: str, summary: str) -> Receipt:
        """Send a new code for this key (replacing any live one); the result says it was sent."""
        self._refuse_if_locked()
        now = self._clock()
        recent = [t for t in self._issued if now - t < timedelta(minutes=10)]
        if len(recent) >= self.PER_WINDOW:
            raise ToolError(f"{len(recent)} codes were already sent in the last 10 minutes. Wait a little.")
        code = f"{secrets.randbelow(10 ** 6):06d}"
        label = secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") + str(secrets.randbelow(10))
        salt = secrets.token_hex(8)
        self._live = {"key": key, "salt": salt, "digest": self._digest(salt, code), "label": label, "tries": 0,
                      "expires": now + timedelta(minutes=self.MINUTES)}
        if not await notify.send_code(label, summary, code, self.MINUTES):
            self._live = {}
            raise ToolError(config.personalise("Could not send the code to {owner} (the alert channel failed or is over "
                                               "its hourly limit). Nothing was deleted."))
        self._issued = recent + [now]
        return {"ok": False, "status": "code_sent", "label": f"#{label}", "summary": summary,
                "valid_minutes": self.MINUTES,
                "message": (f"A one-time code for '{summary}' was sent to " + config.owner() + f" [#{label}]. Ask them for it. "
                            "Do not look for it anywhere else. When they give it, call delete_any again with the "
                            "same item_id, seasons, episodes and reason, plus code. It works once, for 10 minutes, 3 tries.")}

    def check(self, key: str, code: str) -> None:
        """Accept the code for this key once, or raise. Spaces and dashes in the code are ignored."""
        self._refuse_if_locked()
        now = self._clock()
        live = self._live
        if not live or now >= live["expires"]:
            self._live = {}
            raise ToolError("There is no live code for this delete (they last 10 minutes). Call delete_any "
                            "without a code to send " + config.owner() + " a new one.")
        if live["key"] != key:
            raise ToolError("The live code is for a different delete. Use the same item_id and seasons you "
                            "asked the code for, or call without a code to start over.")
        digits = re.sub(r"\D", "", str(code))
        if not hmac.compare_digest(self._digest(live["salt"], digits), live["digest"]):
            live["tries"] += 1
            if live["tries"] >= self.TRIES:
                self._live = {}
                self._locked_until = now + timedelta(minutes=self.LOCK_MINUTES)
                raise ToolError("Wrong code three times. That code is cancelled and new codes are blocked "
                                "for 10 minutes. Nothing was deleted.")
            raise ToolError(f"Wrong code ({self.TRIES - live['tries']} tries left). Nothing was deleted.")
        self._live = {}  # single use


codes = CodeGate()


@dataclass(frozen=True)
class Code:
    """delete_any's confirmation for execute: the code the owner read out, or None on the first call."""

    value: str | None = None


# --------------------------------------------------------------------------
# the log
# --------------------------------------------------------------------------

class DeletionLog:
    """data/deletions.json: one row per delete (and per remove+blocklist), kept LOG_DAYS days."""

    def path(self) -> Path:
        return config.REQUESTS_PATH.with_name("deletions.json")

    def rows(self) -> list[dict[str, Any]]:
        data = jsonstore.load(self.path(), [])
        return data if isinstance(data, list) else []

    def add(self, row: dict[str, Any]) -> None:
        """Append a row, dropping rows older than LOG_DAYS."""
        keep = [r for r in self.rows() if _now() - datetime.fromisoformat(r["at"]) < timedelta(days=LOG_DAYS)]
        jsonstore.write_json(self.path(), keep + [row])

    def count_24h(self, *, kind: str, mode: str) -> int:
        """Rows of this kind and mode in the last 24 hours (the bounded-mode caps count these)."""
        return sum(1 for r in self.rows()
                   if r.get("mode") == mode and r.get("kind") == kind
                   and _now() - datetime.fromisoformat(r["at"]) < timedelta(hours=24))

    def mark_restored(self, undo_id: str) -> None:
        rows = self.rows()
        for r in rows:
            if r.get("id") == undo_id:
                r["restored_at"] = _now().isoformat()
        jsonstore.write_json(self.path(), rows)

    @staticmethod
    def new_id() -> str:
        return "d_" + secrets.token_hex(3)


deletion_log = DeletionLog()


# --------------------------------------------------------------------------
# execute
# --------------------------------------------------------------------------

async def _check_not_playing(name: str) -> None:
    try:
        sessions = await stack.plex_sessions()
    except Exception:
        raise ToolError("could not check whether it is playing right now; not deleting") from None
    if tools.norm_title(name) in {tools.norm_title(s.get("grandparentTitle") or s.get("title")) for s in sessions}:
        raise ToolError(f"{name} is playing right now; try again when it has stopped")


async def execute(plan: Plan, confirmation: str | Code, reason: str | None = None) -> Receipt:
    """Carry out a plan. "approved"/"bounded": the `delete` tool (a bounded one alerts the owner).
    Code(...): delete_any, with `reason` logged; refused while playing, and the code gate first
    when it is on (a first call without a code only sends one). A delete that fails part-way is
    logged with "[FAILED part-way]" and the recorded files, and raises."""
    delete_any = isinstance(confirmation, Code)
    if delete_any:
        await _check_not_playing(plan.name)
        if config.DELETE_ANY_REQUIRE_CODE:
            key = plan.asked.key(plan.target)
            if not confirmation.value:
                return await codes.issue(key, plan.summary)
            codes.check(key, confirmation.value)
        mode = "delete_any"
    else:
        mode = confirmation
    row = _row(plan, mode, reason if delete_any else None)
    try:
        result = await _delete(plan)
    except Exception as exc:
        # Part of it may have happened. Log it (with the recorded files, so undo_delete can restore
        # them) and say so.
        deletion_log.add({**row, "summary": plan.summary + " [FAILED part-way]"})
        services.invalidate_status_cache()
        if delete_any:
            log.error("delete_any failed part-way: %s", exc.__class__.__name__)
        else:
            log.error("destructive %s failed part-way: %s", plan.action, exc.__class__.__name__)
        raise ToolError("The delete failed part-way (" + clean(exc, 200) + "). Some files may already be in "
                        "the recycle bin; see deleted() and library().") from None
    services.invalidate_status_cache()
    deletion_log.add(row)
    if delete_any:
        log.info("delete_any done: %s", plan.summary)
        await notify.send([notify.Alert(
            "bot_action", plan.name,
            config.personalise(f"Deleted ({plan.scope.describe()}) by the media bot at {{owner}}'s request. "
                               f"Undo possible for {RECYCLE_DAYS} days."))])
        undo_steps = _undo_steps(row, True, (_now() + timedelta(days=RECYCLE_DAYS)).strftime("%Y-%m-%d"))
        return {"ok": True, "status": "done", "mode": mode, "summary": plan.summary, "result": result,
                "undo_steps": undo_steps, "disk_free_gb": await stack.disk_free_gb()}
    log.info("destructive %s done (%s): %s", plan.action, mode, plan.summary)
    if mode == "bounded":
        await notify.send([notify.Alert(
            "bot_action", row["title"],
            f"Deleted by an agent without a confirm form. Undo possible for {RECYCLE_DAYS} days.")])
    return {"ok": True, "status": "done", "mode": mode, "summary": plan.summary, "result": result,
            "disk_free_gb": await stack.disk_free_gb()}


def _row(plan: Plan, mode: str, reason: str | None) -> dict[str, Any]:
    """The deletion-log row for this plan (`reason` only for delete_any)."""
    row: dict[str, Any] = {"id": deletion_log.new_id(), "at": _now().isoformat(), "kind": "delete",
                           "action": plan.action, "mode": mode, "title": plan.summary.split(" (")[0],
                           "summary": plan.summary}
    if reason is not None:
        row["reason"] = reason
    row.update({"title_name": plan.name, "app": plan.app, "tmdb_id": plan.tmdb_id, **plan.scope.to_row(),
                "size_gb": plan.size_gb, "files": [dict(f) for f in plan.files], "folder": plan.folder,
                "season_numbers": None if plan.season_numbers is None else list(plan.season_numbers)})
    return row


async def _delete(plan: Plan) -> str:
    """Delete a title, the named seasons or the named episodes of a show, and the seeding copy that
    holds the same blocks. The caller has already checked who may do this. Returns the result text."""
    scope = plan.scope
    # Which torrents imported these files — read before the *arr forgets them.
    if plan.app == "radarr":
        hashes = await stack.history_download_ids("radarr", movie_id=plan.arr_id)
    elif isinstance(scope, Episodes):
        hashes = await stack.history_download_ids("sonarr", series_id=plan.arr_id, scope=scope,
                                                  episode_ids=set(plan.episode_ids))
    else:
        hashes = await stack.history_download_ids("sonarr", series_id=plan.arr_id, scope=scope)
    if isinstance(scope, Whole):
        await (stack.delete_movie(plan.arr_id) if plan.app == "radarr" else stack.delete_series(plan.arr_id))
        done = "Deleted."
    elif isinstance(scope, Episodes):
        # Episodes only: the season stays monitored, but these episodes are unmonitored so Sonarr
        # does not download them again.
        await stack.monitor_episodes(list(plan.episode_ids), False)
        await stack.delete_episode_files(list(plan.file_ids or ()))
        done = (f"Deleted {len(plan.file_ids or ())} episode file(s) (season {scope.season}, episode(s) "
                f"{', '.join(map(str, scope.episodes))}) and unmonitored those episodes; the rest of the season stays.")
    else:
        series = copy.deepcopy(plan.series) or {}
        for s in series.get("seasons") or []:
            if scope.covers(s.get("seasonNumber")):
                s["monitored"] = False
        await stack.put_series(series)
        if plan.file_ids is not None:
            files = list(plan.file_ids)
        else:   # the plan could not read them; one more try now
            files = [f["id"] for f in await stack.episode_files(plan.arr_id) if scope.covers(f.get("seasonNumber"))]
        await stack.delete_episode_files(files)
        done = f"Deleted {len(files)} episode file(s) and unmonitored those seasons."
    # The seeding copy in /media/Downloads shares disk blocks with the
    # library file (hardlink); without removing the torrent no space frees.
    busy = set()
    for app in ("sonarr", "radarr"):
        busy |= {(r.get("downloadId") or "").lower() for r in await stack.queue(app)}
    live = {(t.get("hash") or "").lower() for t in await stack.qbit_torrents()}
    drop = sorted((hashes & live) - busy)
    await stack.qbit_delete(drop, delete_files=True)
    return done + (f" Removed {len(drop)} seeding torrent(s) holding the same files. The files stay in the "
                   f"recycle bin for {RECYCLE_DAYS} days (undo window); the space returns after that.")


# --------------------------------------------------------------------------
# history and the undo text
# --------------------------------------------------------------------------

# Names of the library folders under /media when nothing was recorded (setup's own defaults).
DEFAULT_LIBRARY_DIRS = {"sonarr": "TV", "radarr": "Movies"}


def _host_path(*parts: str) -> str:
    """MEDIA_ROOT (the host's path to /media) joined with parts, in the host's own path style:
    backslashes for a Windows path (a drive letter such as C: followed by a backslash or slash), else slashes."""
    root = config.MEDIA_ROOT_HOST
    if re.match(r"^[A-Za-z]:([\\/]|$)", root):
        return "\\".join([re.sub(r"[\\/]+", lambda _m: "\\", root).rstrip("\\"), *[p for p in parts if p]])
    return "/".join([root.rstrip("/"), *[p for p in parts if p]])


def _library_dir_of(path: str | None) -> str | None:
    """'Shows' from /media/Shows/Title[/...]: the library folder a recorded path sits in."""
    parts = [p for p in str(path or "").split("/") if p]
    return parts[1] if len(parts) >= 3 and parts[0] == "media" else None


def _library_dir(app: str, row: dict[str, Any] | None = None) -> str:
    """The movie or TV folder name under the media root: from this delete's recorded paths, else
    from the newest other delete of the same app that recorded one, else the setup default."""
    def of(r: dict[str, Any]) -> str | None:
        for p in [r.get("folder"), *[f.get("path") for f in (r.get("files") or [])[:1]]]:
            d = _library_dir_of(p)
            if d:
                return d
        return None
    if row and (d := of(row)):
        return d
    for r in sorted(deletion_log.rows(), key=lambda r: r.get("at") or "", reverse=True):
        if (r.get("app") or "sonarr") == app and (d := of(r)):
            return d
    return DEFAULT_LIBRARY_DIRS[app]


def _undo_howto() -> str:
    return (f"Until the undo date the files are in {_host_path('.recyclebin', '<title>')}. Move that folder "
            f"back into {_host_path(_library_dir('sonarr'))} (or {_host_path(_library_dir('radarr'))}), then "
            "request the title again with the same seasons; Sonarr/Radarr pick up the files already on disk.")


def _undo_steps(r: dict[str, Any], undoable: bool, until: str, no_bin: bool = False) -> list[str]:
    """Plain steps to bring one delete back, built from what the log recorded. `no_bin`: the app has
    no recycle bin, so MediaHub has nowhere to bring the files back from."""
    title = r.get("title_name") or r.get("title") or "the title"
    scope = Scope.from_row(r)
    if r.get("restored_at"):
        return [f"Already restored on {str(r['restored_at'])[:10]}."]
    if undoable and r.get("id") and r.get("files"):
        return [f"Call undo_delete with undo_id {r['id']}: it moves the files back out of the recycle bin "
                "and puts the title back in Sonarr/Radarr (monitored seasons as before). Nothing to do by hand.",
                "Seeding torrents removed by the delete are not brought back; the files themselves are."]
    if not undoable:
        return [(f"{(r.get('app') or 'sonarr').capitalize()} has no recycle bin, so this can't be undone."
                 if no_bin else f"The 7-day window closed on {until}: the files are gone from the recycle bin."),
                f"To get {title} again, request it (find, then request"
                + (f" with seasons {list(scope.seasons)}" if scope.seasons else "")
                + (f" and episodes {list(scope.episodes)}" if scope.episodes else "") + "); it downloads from scratch."]
    seasons = list(scope.seasons)
    app = "radarr" if r.get("app") == "radarr" else "sonarr"
    lib = _host_path(_library_dir(app, r))
    sep = "\\" if "\\" in lib else "/"
    if app == "radarr":
        home = lib + sep + "<the movie's folder>"
    elif seasons:
        home = (lib + sep + title + sep + "Season NN (one folder per season: "
                + ", ".join(f"{n:02d}" for n in seasons) + ")")
    else:
        home = lib + sep + title
    steps = [f"1. Before {until}, find {'the season files' if seasons else 'the folder'} for {title} in "
             f"{_host_path('.recyclebin')}.",
             f"2. Move {'them' if seasons else 'it'} back to {home}."]
    kind = "movie" if r.get("app") == "radarr" else "tv"
    ask = f"3. Then ask for it to be requested again: find '{title}'"
    if r.get("tmdb_id"):
        ask += f" (tmdb:{r['tmdb_id']})"
    ask += f", request type {kind}" + (f", seasons {seasons}" if kind == "tv" else "")
    if not seasons and kind == "tv":
        ask += " (name the seasons you want back)"
    steps.append(ask + ". Sonarr/Radarr find the files already on disk and import them.")
    steps.append("Note: the seeding torrent copy was removed with the delete, so a re-download is only "
                 "needed if the recycle-bin files are missing.")
    return steps


def _in_window(r: dict[str, Any]) -> bool:
    """Not undone yet, and less than RECYCLE_DAYS old."""
    return _now() < datetime.fromisoformat(r["at"]) + timedelta(days=RECYCLE_DAYS) and not r.get("restored_at")


async def _apps_without_bin(apps: set[str]) -> set[str]:
    """Which of these apps have no recycle bin now. One that can't be read is left out: the date decides."""
    out: set[str] = set()
    for app in sorted(apps):
        try:
            if not await stack.recycle_bin(app):
                out.add(app)
        except Exception as exc:
            log.warning("could not read the recycle bin setting of %s: %s", app, exc.__class__.__name__)
    return out


async def history() -> dict[str, Any]:
    """Every delete in the log (30 days), newest first, each with whether it can still be undone
    and the steps to undo it."""
    out: list[Entry] = []
    rows = [r for r in deletion_log.rows() if r.get("kind") == "delete"]
    # plan() refuses without a recycle bin; versions before 0.3.3 deleted anyway and logged it as undoable.
    binless = await _apps_without_bin({r.get("app") or "sonarr" for r in rows if _in_window(r)})
    for r in sorted(rows, key=lambda r: r["at"], reverse=True):
        at = datetime.fromisoformat(r["at"])
        no_bin = _in_window(r) and (r.get("app") or "sonarr") in binless
        undoable = _in_window(r) and not no_bin
        until = (at + timedelta(days=RECYCLE_DAYS)).strftime("%Y-%m-%d")
        out.append({"undo_id": r.get("id") if r.get("files") else None, "restored": bool(r.get("restored_at")),
                    "title": r.get("title_name") or r.get("title"), "summary": r.get("summary"),
                    "mode": r.get("mode"),
                    "reason": r.get("reason"), "size_gb": r.get("size_gb"), "seasons": r.get("seasons"),
                    "episodes": r.get("episodes"),
                    "deleted": at.strftime("%Y-%m-%d %H:%M"), "undo_until": until, "undoable": undoable,
                    "undo_steps": _undo_steps(r, undoable, until, no_bin)})
    return {"count": len(out), "deletes": out[:50], "undo": _undo_howto()}


# --------------------------------------------------------------------------
# undo
# --------------------------------------------------------------------------

def _restore_files(bin_dir: Path, files: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Move recorded files from the recycle bin back to where they were. Runs in a thread.

    Only paths under the media root (the recycle bin's parent) are written, nothing is
    overwritten, and a file is matched by name (and size when known), newest first."""
    bin_real = os.path.realpath(bin_dir)
    root = os.path.realpath(bin_dir.parent)
    index: dict[str, list[str]] = {}
    for dirpath, _dirs, names in os.walk(bin_dir):
        for n in names:
            index.setdefault(n, []).append(os.path.join(dirpath, n))
    out: dict[str, list[str]] = {"restored": [], "missing": [], "already_there": [], "refused": []}
    for f in files:
        dest = os.path.realpath(str(f.get("path") or ""))
        name = os.path.basename(dest)
        try:
            inside = bool(f.get("path")) and os.path.commonpath([root, dest]) == root
        except ValueError:
            inside = False
        if not inside or dest.startswith(bin_real + os.sep):
            out["refused"].append(name)
            continue
        if os.path.exists(dest):
            out["already_there"].append(name)
            continue
        cands = index.get(name, [])
        if f.get("size"):
            cands = [c for c in cands if os.path.getsize(c) == f["size"]]
        if not cands:
            out["missing"].append(name)
            continue
        src = max(cands, key=os.path.getmtime)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(src, dest)
        index[name].remove(src)
        out["restored"].append(name)
    return out


async def undo(undo_id: str) -> Restored:
    """Bring back a delete made in the last 7 days: files out of the recycle bin, title back in the *arr."""
    row = next((r for r in deletion_log.rows() if r.get("id") == undo_id and r.get("kind") == "delete"), None)
    if not row:
        raise ToolError("unknown undo_id. deleted() lists the deletes that can be undone, each with its undo_id")
    if row.get("restored_at"):
        raise ToolError("that delete was already undone")
    if _now() >= datetime.fromisoformat(row["at"]) + timedelta(days=RECYCLE_DAYS):
        raise ToolError(f"the {RECYCLE_DAYS}-day window for that delete has closed; the files are gone. "
                        "Request the title again to download it.")
    if not row.get("files"):
        raise ToolError("that delete did not record its files, so it cannot be undone automatically; "
                        "deleted() has the manual steps")
    app = row.get("app") or "sonarr"
    bin_path = await stack.recycle_bin(app)
    if not bin_path:
        raise ToolError(f"{app.capitalize()} has no recycle bin, so that delete can't be undone; nothing was changed. "
                        "Request the title again to download it.")
    if not Path(bin_path).is_dir():
        raise ToolError("the recycle bin is not reachable from MediaHub; nothing was changed")
    res = await asyncio.to_thread(_restore_files, Path(bin_path), row["files"])
    if not res["restored"] and not res["already_there"]:
        raise ToolError(f"none of the {len(row['files'])} file(s) are in the recycle bin any more "
                        f"(missing: {len(res['missing'])}, refused: {len(res['refused'])}). Nothing was changed.")

    tmdb, name, folder = row.get("tmdb_id"), row.get("title_name") or "the title", row.get("folder")
    if app == "radarr":
        have = next((m for m in await stack.movies() if m.get("tmdbId") == tmdb), None)
        what = "movie still in Radarr, rescanned"
        if not have:
            what = "movie added back and rescanned"
            lk = await stack.lookup_movie_tmdb(int(tmdb)) if tmdb else None
            if not lk or not folder:
                raise ToolError("files are back, but Radarr could not find the movie to add it again; "
                                "request it by hand and it will pick the files up")
            have = await stack.add_movie(lk, profile=await stack.profile_id("radarr", config.DEFAULT_PROFILE),
                                         root=await stack.root_folder("radarr"), path=folder, search=False)
        await stack.command("radarr", "RescanMovie", movieIds=[have["id"]])
    else:
        scope = Scope.from_row(row, recorded=True)
        have = next((s for s in await stack.series_list() if s.get("tmdbId") == tmdb), None)
        before: set[int] = set()
        if not have:
            lk = await stack.lookup_series_tmdb(int(tmdb)) if tmdb else None
            if not lk or not folder:
                raise ToolError("files are back, but Sonarr could not find the show to add it again; "
                                "request it by hand and it will pick the files up")
            have = await stack.add_series(lk, seasons=list(scope.seasons),
                                          profile=await stack.profile_id("sonarr", config.DEFAULT_PROFILE),
                                          root=await stack.root_folder("sonarr"), path=folder)
            what = "show added back and rescanned"
        else:
            before = {e["id"] for e in await stack.episodes(have["id"]) if e.get("monitored")}
            what = "seasons re-monitored and rescanned"
        if not isinstance(scope, Whole):
            # An episode-level delete brings back just those episodes.
            await tools.monitor_scope(have["id"], scope, keep=before)
        await stack.command("sonarr", "RescanSeries", seriesId=have["id"])
    deletion_log.mark_restored(undo_id)
    services.invalidate_status_cache()
    await notify.send([notify.Alert("bot_action", name, f"Delete undone: {len(res['restored'])} file(s) restored.")])
    log.info("undo_delete %s: %s restored, %s missing", undo_id, len(res["restored"]), len(res["missing"]))
    return {"ok": True, "status": "restored", "title": name, "restored_files": len(res["restored"]),
            "missing_files": len(res["missing"]), "already_there": len(res["already_there"]),
            "result": what + ". Plex picks it up on its next scan (a minute or two).",
            "note": ("Some files were no longer in the recycle bin; the rest are back." if res["missing"] else None)}
