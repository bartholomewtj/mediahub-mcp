from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from pathlib import Path, PurePosixPath
from threading import Event

from . import config, stack

log = logging.getLogger("mediahub.cache")
MEDIA = Path("/media")
POLL = 5
QUIET_SECONDS = 90
MAX_AGE = 6 * 3600
_status = {"state": "starting", "pending": 0, "completed": 0}


def enabled() -> bool:
    return bool(config.CLOUD_PREFETCH and config.CLOUD_SENTINEL and config.LOCAL_DISK_PATH)


def status() -> dict:
    return dict(_status)


def byte_limit(value: str) -> int:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([bkmgt]?)(?:i?b)?", value.strip().lower())
    if not match:
        return 0
    number, suffix = match.groups()
    return int(float(number) * 1024 ** ("bkmgt".index(suffix) if suffix else 1))


def episode_key(item: dict) -> tuple[int, int]:
    try:
        return int(item["parentIndex"]), int(item["index"])
    except (KeyError, ValueError, TypeError):
        return 0, 0


def video_path(item: dict) -> Path | None:
    for media in item.get("Media") or []:
        for part in media.get("Part") or []:
            raw = part.get("file")
            if not isinstance(raw, str) or "\\" in raw or "\0" in raw:
                continue
            p = PurePosixPath(raw)
            if (p.parts[:3] != ("/", "media", "Shows") or len(p.parts) < 5
                    or any(x.startswith(".") for x in p.parts[3:])):
                continue
            if p.suffix.lower() in {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".webm"}:
                return Path(*p.parts[2:])
    return None


def upcoming(leaves: list[dict], current: tuple[int, int]) -> list[Path]:
    choices = []
    seen = set()
    for item in sorted(leaves, key=episode_key):
        key = episode_key(item)
        path = video_path(item)
        if key <= current or min(key) < 1 or key in seen or item.get("viewCount") or not path:
            continue
        seen.add(key)
        if path not in choices:
            choices.append(path)
        if len(choices) == 2:
            break
    return choices


def warm(relative: Path, abort: Event) -> str:
    local = Path(config.LOCAL_DISK_PATH)
    path = MEDIA / relative
    if not Path(config.CLOUD_SENTINEL).is_file() or not local.is_dir():
        return "mount"
    if (relative.is_absolute() or ".." in relative.parts or relative.parts[:1] != ("Shows",)
            or path.resolve(strict=True) != path or not path.is_file()):
        return "skip"
    if (local / relative).is_file():
        return "local"
    size = path.stat().st_size
    if not 0 < size <= byte_limit(config.CLOUD_CACHE_MAX_SIZE):
        return "skip"
    floor = int(config.DISK_GUARD_GB * 1e9)
    if shutil.disk_usage(local).free < floor + size:
        return "space"
    buf = bytearray(1024 * 1024)
    total = 0
    with path.open("rb", buffering=0) as src:
        while not abort.is_set():
            if total % (64 * 1024 * 1024) == 0 and shutil.disk_usage(local).free <= floor:
                return "space"
            count = src.readinto(buf)
            if not count:
                return "cached" if total == size else "retry"
            total += count
    return "interrupted"


class Prefetch:
    def __init__(self):
        self.plans: dict[str, tuple[tuple[int, int], float, list[Path]]] = {}
        self.done: dict[Path, float] = {}
        self.backoff: dict[Path, float] = {}
        self.current: Path | None = None
        self.reader: asyncio.Task | None = None
        self.abort = Event()
        self.quiet_since = 0.0
        self.last_sessions = None
        self.completed = 0

    def stop(self) -> None:
        self.abort.set()

    async def plan(self, items: list[dict], now: float) -> None:
        shows = {}
        for item in items:
            show = str(item.get("grandparentRatingKey") or "")
            key = episode_key(item)
            if item.get("type") != "episode" or not show.isdecimal() or min(key) < 1:
                continue
            shows[show] = max(key, shows.get(show, key))
        self.plans = {k: v for k, v in self.plans.items()
                      if now - v[1] < MAX_AGE and (not items or k in shows)}
        for show, key in shows.items():
            previous = self.plans.get(show)
            if not previous or previous[0] != key:
                leaves = await stack.plex_leaves(show)
                paths = upcoming(leaves, key)
            else:
                paths = previous[2]
            self.plans[show] = key, now, paths

    def collect(self, now: float) -> None:
        if not self.reader or not self.reader.done():
            return
        path = self.current
        try:
            result = self.reader.result()
        except OSError:
            result = "retry"
        finally:
            self.reader = self.current = None
        if result in ("cached", "local", "skip"):
            self.done[path] = now
            if result == "cached":
                self.completed += 1
        elif result != "interrupted":
            self.backoff[path] = now + 300
        _status["last_result"] = result

    async def tick(self, now: float) -> None:
        self.collect(now)
        sessions = await stack.plex_sessions()
        playing = {str(s.get("ratingKey")) for s in sessions}
        unstable = any((s.get("Player") or {}).get("state") != "playing" for s in sessions)
        if unstable or playing != self.last_sessions:
            self.quiet_since = now
        self.last_sessions = playing
        hold = bool(sessions) and (unstable or now - self.quiet_since < QUIET_SECONDS)
        if hold:
            self.stop()
        await self.plan(sessions, now)
        self.done = {p: ts for p, ts in self.done.items() if now - ts < MAX_AGE}
        self.backoff = {p: ts for p, ts in self.backoff.items() if ts > now}
        active = {video_path(s) for s in sessions}
        queue = list(dict.fromkeys(path for _, _, paths in self.plans.values()
                                   for path in paths if path not in active and path not in self.done))
        if self.current and self.current not in queue:
            self.stop()
        if not hold and not self.reader:
            candidate = next((p for p in queue if p not in self.backoff), None)
            if candidate:
                self.current = candidate
                self.abort = Event()
                self.reader = asyncio.create_task(asyncio.to_thread(warm, candidate, self.abort))
        state = "idle"
        if queue:
            state = "yielding" if hold else "reading" if self.reader else "retry"
        _status.update(state=state, pending=len(queue), completed=self.completed)


async def run(stop: asyncio.Event) -> None:
    worker = Prefetch()
    try:
        while not stop.is_set():
            try:
                await worker.tick(time.monotonic())
            except Exception as exc:
                worker.stop()
                worker.last_sessions = None
                _status.update(state="unavailable")
                log.warning("Playback cache waiting (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL)
            except TimeoutError:
                pass
    finally:
        worker.stop()
