"""Pure release-health rules for the download watcher.

The watcher force-grabs releases, which bypasses Sonarr/Radarr profiles, so
every filter that matters has to live here. No I/O, no network: everything
takes plain dicts/numbers and returns plain values.

Contents:
- the original pure helpers from ``watch.py`` (same names, same behaviour);
- ``reject_reason``: hard rejects (protocol, junk, executables/archives,
  foreign language, hardcoded subs, implausible size);
- ``track_record`` / ``score`` / ``judge_releases`` / ``rank_releases``: which releases pass, why the
  others do not, and a ranking that discounts indexers whose grabs tend to fail;
- ``slow_window``: how long a download has been crawling;
- ``swarm_dead``: "nobody is seeding this" detector for a qBittorrent torrent;
- ``why_stuck``: what its trackers and peers say about a stalled download, in our own words;
- ``stopped_together``: whether the downloads stopped because the connection did.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

GRACE = timedelta(minutes=30)
STALL = timedelta(minutes=40)
ALMOST_DONE = 80.0
MIN_SEEDERS = 3
MIN_SEEDERS_DEAD = 1         # replacing a dead download: anything alive beats it

# A download whose average stays under this for this long is flagged (never swapped for it).
SLOW_BYTES_PER_S = 100_000   # 0.1 MB/s
SLOW_FOR = timedelta(hours=12)

# How long a stalled download is left alone before the watch loop looks for another copy. People who share a
# torrent come and go, and a swap throws away what was already downloaded.
SWAP_AFTER = timedelta(hours=24)
SWAP_AFTER_NOTHING = timedelta(hours=6)     # it never received anything, so there is nothing to lose
AUTO_SWAP_SEEDERS = 5                       # a copy with fewer is no safer than the one that stalled

QUALITY_LADDER = [2160, 1080, 720, 480]

# CAM / telesync / screener and friends. \b so "SCR" does not match "DESCRIBE".
JUNK_RE = re.compile(
    r"\b(CAM|CAMRIP|TS|TC|TELESYNC|TELECINE|SCR|SCREENER|R5|WP|WORKPRINT)\b",
    re.I,
)

# qBittorrent states that mean "not a stall, leave it".
DONE_STATES = {
    "uploading", "stalledUP", "pausedUP", "queuedUP", "checkingUP", "forcedUP",
}
WAIT_STATES = {
    "queuedDL", "checkingDL", "checkingResumeData", "metaDL", "allocating", "moving",
}
PAUSE_STATES = {"pausedDL", "stoppedDL"}
ERROR_STATES = {"error", "missingFiles"}
IMPORTING_STATES = {"importPending", "importing", "imported"}


# --------------------------------------------------------------------------
# original pure helpers (copied from watch.py, behaviour unchanged)
# --------------------------------------------------------------------------

def is_junk(title: str) -> bool:
    return bool(JUNK_RE.search(title or ""))


def resolution_of(quality: Any) -> int | None:
    """Read a pixel-height from an *arr quality object or a name like 'HDTV-1080p'."""
    if isinstance(quality, dict):
        inner = quality.get("quality") if isinstance(quality.get("quality"), dict) else quality
        res = inner.get("resolution") if isinstance(inner, dict) else None
        if res:
            try:
                return int(res)
            except (TypeError, ValueError):
                pass
        name = (inner.get("name") if isinstance(inner, dict) else None) or quality.get("name") or ""
    else:
        name = str(quality or "")
    for r in QUALITY_LADDER:
        if str(r) in name:
            return r
    return None


def quality_allowed(current: int | None, candidate: int | None) -> bool:
    """Same or better always. One ladder step down is ok. Two steps is not."""
    if candidate is None:
        return False
    if current is None or candidate >= current:
        return True
    cur = _rung(current)
    can = _rung(candidate)
    if cur is None or can is None:
        return False
    return can - cur == 1


def _rung(resolution: int) -> int | None:
    """Index on QUALITY_LADDER, snapping to the nearest rung."""
    if resolution in QUALITY_LADDER:
        return QUALITY_LADDER.index(resolution)
    nearest = min(QUALITY_LADDER, key=lambda r: abs(r - resolution))
    return QUALITY_LADDER.index(nearest)


def cutoff_only(rejections: list[Any]) -> bool:
    """True if *arr's only complaint is the quality cutoff (so we may still grab)."""
    if not rejections:
        return True
    for raw in rejections:
        text = str(raw).lower()
        if "cutoff" in text:
            continue
        return False
    return True


def health_score(seeders: int, leechers: int) -> int:
    return int(seeders) * 10 + int(leechers)


def seeders_needed(current_seeders: int, current_dead: bool) -> int:
    """The seeders a release needs: 1 to replace a dead download, 3 when there is no download to
    replace (0 seeders, not dead), else at least 3 and twice the current download's."""
    if current_dead:
        return MIN_SEEDERS_DEAD
    return max(MIN_SEEDERS, current_seeders * 2)


def is_healthier(current_seeders: int, candidate_seeders: int, current_dead: bool) -> bool:
    return candidate_seeders >= seeders_needed(current_seeders, current_dead)


def state_status(*, qbit_state: str | None, tracked_status: str | None,
                 tracked_state: str | None) -> str | None:
    """The part of classify_download that needs no clock: importing, done, paused, error or
    waiting from the qBittorrent and Sonarr/Radarr states alone, else None (time decides)."""
    if (tracked_state or "") in IMPORTING_STATES:
        return "importing"
    state = qbit_state or ""
    if state in DONE_STATES:
        return "done"
    if state in PAUSE_STATES:
        return "paused"
    if state in ERROR_STATES or (tracked_status or "").lower() == "error":
        return "error"
    if state in WAIT_STATES:
        return "waiting"
    return None


def classify_download(
    *,
    qbit_state: str | None,
    tracked_status: str | None,
    tracked_state: str | None,
    dlspeed: int,
    percent: float,
    added_at: datetime | None,
    last_progress_at: datetime | None,
    now: datetime,
) -> str:
    """One of: importing, done, paused, waiting, grace, error, stalled,
    almost_done_stalled, progressing."""
    status = state_status(qbit_state=qbit_state, tracked_status=tracked_status, tracked_state=tracked_state)
    if status:
        return status
    state = qbit_state or ""

    start = added_at or last_progress_at or now
    if now - start < GRACE:
        return "grace"

    last = last_progress_at or start
    no_speed = dlspeed <= 0 or state == "stalledDL"
    if no_speed and now - last >= STALL:
        if percent >= ALMOST_DONE:
            return "almost_done_stalled"
        return "stalled"
    return "progressing"


# --------------------------------------------------------------------------
# hard rejects
# --------------------------------------------------------------------------

# Whole tokens only: a token is bounded by start/end or a non-alphanumeric
# character (".", "-", "_", " ", brackets...). So "Rarity" is not "rar" and
# "Disclosure" is not "scr".
_DANGEROUS_RE = re.compile(
    r"(?<![A-Za-z0-9])(exe|scr|lnk|bat|cmd|msi|zip|rar|iso)(?![A-Za-z0-9])",
    re.I,
)

# Case-sensitive on purpose: scene tags are upper-case (or the listed mixed
# forms), while ordinary title words are not — "The.French.Dispatch",
# "The Spanish Prisoner", "The Good German" must not be rejected.
_FOREIGN_TOKENS = (
    "MULTi", "MULTI", "iTA", "ITA", "FRENCH", "VFF", "VOSTFR", "GERMAN",
    "SPANISH", "LATINO", "RUS", "HINDI", "DUBBED", "DUAL",
)
_FOREIGN_RE = re.compile(
    r"(?<![A-Za-z0-9])(" + "|".join(_FOREIGN_TOKENS) + r")(?![A-Za-z0-9])",
)

# Case-insensitive: "korsub"/"HC"/"HardSub" all appear in the wild, and none of
# these is an ordinary English word. Whole tokens, so "HDR" is not "HC".
_HARDSUB_RE = re.compile(
    r"(?<![A-Za-z0-9])(HC|HARDSUB|HARDSUBS|KORSUB|HCSUB)(?![A-Za-z0-9])",
    re.I,
)

# MB per minute of runtime, inclusive bounds, keyed by ladder rung.
SIZE_BOUNDS_MB_PER_MIN: dict[int, tuple[float, float]] = {
    2160: (15.0, 400.0),
    1080: (4.0, 150.0),
    720: (2.0, 60.0),
    480: (0.8, 30.0),
}


def _language_names(release: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for lang in release.get("languages") or []:
        if isinstance(lang, dict):
            name = lang.get("name")
        else:
            name = lang
        if name:
            out.append(str(name))
    return out


# "ITA ENG", "MULTi English": several audio tracks including English — fine.
_ENGLISH_RE = re.compile(r"(?<![A-Za-z0-9])(ENG|ENGLISH|English)(?![A-Za-z0-9])")


def _foreign_by_languages(release: dict[str, Any]) -> bool:
    """A parsed language list that is present, not just Unknown, and has no English."""
    names = [n for n in _language_names(release) if n.strip().lower() != "unknown"]
    if not names:
        return False
    return not any("english" in n.lower() for n in names)


def _size_bounds(resolution: int | None) -> tuple[float, float]:
    res = resolution if resolution else 1080
    rung = QUALITY_LADDER[_rung(res)]
    return SIZE_BOUNDS_MB_PER_MIN[rung]


def size_plausible(
    size_bytes: Any,
    *,
    resolution: int | None,
    runtime_minutes: int | None,
    episode_count: int = 1,
) -> bool:
    """True when size or runtime is unknown, or MB/min is inside the bounds."""
    try:
        size = float(size_bytes or 0)
    except (TypeError, ValueError):
        return True
    if size <= 0 or not runtime_minutes or runtime_minutes <= 0:
        return True
    per_episode = size / max(1, int(episode_count or 1))
    mb_per_min = per_episode / 1e6 / float(runtime_minutes)
    lo, hi = _size_bounds(resolution)
    return lo <= mb_per_min <= hi


def reject_reason(
    release: dict[str, Any],
    *,
    runtime_minutes: int | None,
    episode_count: int = 1,
    allow_foreign: bool = False,
    language_sure: bool | None = None,
) -> str | None:
    """First reason this release must never be force-grabbed, else None.

    language_sure: Jev's opinion (app/jev.py) when it is sure, else None. False rejects; True lifts the
    rule about tags in the name, never the languages Sonarr/Radarr report."""
    if (release.get("protocol") or "").lower() != "torrent":
        return "not a torrent"
    title = release.get("title") or ""
    if is_junk(title):
        return "cam/telesync/screener"
    if _DANGEROUS_RE.search(title):
        return "archive or executable"
    if language_sure is False:
        return "wrong language (Jev)"
    if not allow_foreign:
        tagged = bool(_FOREIGN_RE.search(title)) and not _ENGLISH_RE.search(title)
        if (tagged and language_sure is None) or _foreign_by_languages(release):
            return "foreign language"
        if _HARDSUB_RE.search(title):
            return "hardcoded subtitles"
    if not size_plausible(
        release.get("size"),
        resolution=resolution_of(release.get("quality")),
        runtime_minutes=runtime_minutes,
        episode_count=episode_count,
    ):
        return "size implausible for runtime"
    return None


def foreign_ok(item: dict[str, Any] | None) -> bool:
    """True when a Sonarr series / Radarr movie was not originally in English.

    Then releases tagged ITA, MULTi etc. are the normal ones (Ember Coast, Kobe Nights,
    Northern Line) and must not be filtered out as foreign.
    """
    lang = ((item or {}).get("originalLanguage") or {}).get("name") or ""
    return bool(lang) and lang.strip().lower() not in ("english", "unknown")


# --------------------------------------------------------------------------
# indexer track record and ranking
# --------------------------------------------------------------------------

_PROWLARR_SUFFIX = " (prowlarr)"

# score = health * track ** TRACK_EXPONENT. Squared because a bad indexer hurts
# twice: its grabs fail more often AND its seeder counts are untrustworthy, so
# the advertised health number itself needs discounting. With exponent 1 a
# release from a poor indexer (6 ok / 19 failed) at 200 seeders still beats
# one from a good indexer (135/7) at 40 seeders; with 2 it does not.
TRACK_EXPONENT = 2


def normalise_indexer(name: str | None) -> str:
    """'Example (Prowlarr)' and 'example' compare equal."""
    text = (name or "").strip().casefold()
    if text.endswith(_PROWLARR_SUFFIX):
        text = text[: -len(_PROWLARR_SUFFIX)].rstrip()
    return text


def track_record(
    history_counts: dict[str, tuple[int, int]],
    indexer: str | None,
    *,
    prior: float = 0.8,
    prior_weight: float = 5.0,
    min_grabs: int = 5,
) -> float:
    """Smoothed import success rate for an indexer; ``prior`` when too little data."""
    key = normalise_indexer(indexer)
    if not key:
        return prior
    imported = failed = 0
    found = False
    for name, counts in (history_counts or {}).items():
        if normalise_indexer(name) != key:
            continue
        found = True
        imported += int(counts[0] or 0)
        failed += int(counts[1] or 0)
    if not found or imported + failed < min_grabs:
        return prior
    return (imported + prior * prior_weight) / (imported + failed + prior_weight)


HASH_RE = re.compile(r"[0-9a-f]{40}")

# When trackers answered but none of them knows a release, its site's seeder number stands alone, and such
# numbers are often invented. It still counts, for a quarter: a private or brand-new torrent looks the same.
UNCONFIRMED = 0.25


@dataclass(frozen=True)
class Swarm:
    """What a torrent's trackers say (app/swarm.py)."""

    seeders: int
    leechers: int


def info_hash(release: dict[str, Any]) -> str | None:
    """A release's torrent hash, lower case, or None when the search did not give a usable one."""
    h = str(release.get("infoHash") or "").strip().lower()
    return h if HASH_RE.fullmatch(h) else None


_SITE_TAG_RE = re.compile(r"\[[^\]\s]*\.[a-z]{2,}\]", re.I)
_EXTENSION_RE = re.compile(r"\.(mkv|mp4|avi|zip|rar|torrent)\s*$", re.I)


def plain_name(title: Any) -> str:
    """A release name without what sites change in it: case, dots, a [site.name] tag, a file extension."""
    text = _EXTENSION_RE.sub("", _SITE_TAG_RE.sub(" ", str(title or "")).strip())
    return " ".join(re.sub(r"[\W_]+", " ", text).split()).casefold()


def covers_episodes(release: dict[str, Any], needed: Collection[int]) -> bool:
    """True when a Sonarr release holds every one of these episode numbers."""
    if release.get("fullSeason"):
        return True
    return set(needed) <= set(release.get("mappedEpisodeNumbers") or release.get("episodeNumbers") or [])


def score(release: dict[str, Any], track: float, swarm: Swarm | None = None) -> float:
    """swarm: the trackers' own numbers, used instead of the site's."""
    seeders = swarm.seeders if swarm else int(release.get("seeders") or 0)
    leechers = swarm.leechers if swarm else int(release.get("leechers") or 0)
    return float(health_score(seeders, leechers)) * (float(track) ** TRACK_EXPONENT)


def reject_kind(reason: str) -> str:
    """The short name of a reject_reason, for the list of reasons the agent sees."""
    return {"not a torrent": "protocol", "cam/telesync/screener": "junk", "archive or executable": "dangerous",
            "foreign language": "language", "wrong language (Jev)": "language",
            "hardcoded subtitles": "language"}.get(reason, "size")


def only_tagged_foreign(item: dict[str, Any]) -> bool:
    """True for a judge_releases reject whose one fault is a language tag in its name: the one rule a
    sure opinion can lift."""
    return item["why"] == [("language", "foreign language")] and not _foreign_by_languages(item["release"])


def judge_releases(
    releases: list[dict[str, Any]],
    *,
    history_counts: dict[str, tuple[int, int]],
    current_resolution: int | None,
    current_seeders: int,
    current_dead: bool,
    current_title: str | None = None,
    runtime_minutes: int | None = None,
    episode_count: int = 1,
    prefer_full_season: bool = False,
    allow_foreign: bool = False,
    limit: int | None = None,
    opinions: dict[int, dict[str, bool]] | None = None,
    current_hash: str | None = None,
    failed: Mapping[str, str] | None = None,
    needed_episodes: Collection[int] = (),
    swarms: Mapping[str, Swarm] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(ranked, rejected). ranked: every grab-worthy release, best first, wrapped with its score.
    rejected: {"release", "why"} for each of the others, in search order; why is [(kind, text), ...],
    every rule it broke, in our own words (Sonarr/Radarr's own text stays in release["rejections"]).
    opinions: what Jev is sure about, by id(release): {"title": bool, "episode": bool, "language": bool}.
    A no rejects; a yes only matters for language (see reject_reason).
    current_hash, failed: the torrent being replaced, and those that failed for this title lately (hash ->
    release name). A torrent is recognised by its hash, whatever a site calls it, and another torrent of the
    same name is fine. Names are compared only where a hash is missing.
    needed_episodes: what the current season pack is for; a release with only some of them is refused.
    swarms: the trackers' seeder counts by hash. They replace the site's number, and once any tracker has
    answered, a release none of them knows counts for less (UNCONFIRMED)."""
    failed = failed or {}
    failed_names = {plain_name(name) for name in failed.values()} - {""}
    current_name = plain_name(current_title)
    current_hash = (current_hash or "").lower()
    current_hash = current_hash if HASH_RE.fullmatch(current_hash) else ""
    needed = seeders_needed(current_seeders, current_dead)
    ranked: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for rel in releases:
        why: list[tuple[str, str]] = []
        sure = (opinions or {}).get(id(rel)) or {}
        if sure.get("title") is False:
            why.append(("title", "another title (Jev)"))
        if sure.get("episode") is False:
            why.append(("episode", "another episode or season (Jev)"))
        h, name = info_hash(rel), plain_name(rel.get("title"))
        if h == current_hash if h and current_hash else (current_name and name == current_name):
            why.append(("same_title", "it is the current download"))
        elif h in failed if h else name in failed_names:
            why.append(("failed_before", "this torrent already failed for this title"))
        if needed_episodes and not covers_episodes(rel, needed_episodes):
            why.append(("part", "it holds only some of the episodes this download is for"))
        hard = reject_reason(
            rel,
            runtime_minutes=runtime_minutes,
            episode_count=episode_count,
            allow_foreign=allow_foreign,
            language_sure=sure.get("language"),
        )
        if hard:
            why.append((reject_kind(hard), hard))
        site_seeders = int(rel.get("seeders") or 0)
        swarm = (swarms or {}).get(h or "")
        seeders = swarm.seeders if swarm else site_seeders
        if seeders < needed:
            claim = f" (its site says {site_seeders}, its trackers {seeders})" if swarm and site_seeders >= needed else ""
            why.append(("seeders", f"{max(0, seeders)}, needs {needed}{claim}"))
        res = resolution_of(rel.get("quality"))
        if not quality_allowed(current_resolution, res):
            why.append(("quality", "unknown resolution" if res is None
                        else f"{res}p is more than one step below the current {current_resolution}p"))
        if rel.get("rejected") and not cutoff_only(rel.get("rejections") or []):
            why.append(("arr", "Sonarr/Radarr rejected it"))
        if why:
            rejected.append({"release": rel, "why": why})
            continue
        track = track_record(history_counts, rel.get("indexer"))
        size = rel.get("size")
        try:
            size_gb = round(float(size) / 1e9, 2) if size else None
        except (TypeError, ValueError):
            size_gb = None
        ranked.append({
            "release": rel,
            "score": score(rel, track, swarm) * (UNCONFIRMED if swarms and not swarm else 1.0),
            "seeders": seeders,
            "confirmed": swarm is not None,
            "track": track,
            "resolution": res,
            "size_gb": size_gb,
            "full_season": bool(rel.get("fullSeason")),
        })

    # Stable sort: equal keys keep search order (first wins).
    if prefer_full_season:
        ranked.sort(key=lambda r: (not r["full_season"], -r["score"]))
    else:
        ranked.sort(key=lambda r: -r["score"])
    if limit is not None:
        ranked = ranked[: max(0, int(limit))]
    return ranked, rejected


def rank_releases(releases: list[dict[str, Any]], **kw: Any) -> list[dict[str, Any]]:
    """Only the ranked half of judge_releases."""
    return judge_releases(releases, **kw)[0]


# --------------------------------------------------------------------------
# crawling downloads
# --------------------------------------------------------------------------

def slow_window(since: float | None, since_bytes: int, *, now_ts: float, downloaded: int,
                idle_s: float = 0) -> tuple[float, int, float | None]:
    """(since, since_bytes, average) of a download that is moving: the start of the stretch in which
    its average stayed under SLOW_BYTES_PER_S, and that average once the stretch is SLOW_FOR long
    (else None). A faster average starts a new stretch now, so a short burst does not hide a crawl
    and a fast start does not delay noticing one. idle_s: time nobody was watching (the stack was
    off), which does not count."""
    if since is None or downloaded < since_bytes:
        return now_ts, downloaded, None
    since = min(now_ts, since + max(0.0, idle_s))
    elapsed = now_ts - since
    if elapsed <= 0:
        return since, since_bytes, None
    average = (downloaded - since_bytes) / elapsed
    if average >= SLOW_BYTES_PER_S:
        return now_ts, downloaded, None
    return since, since_bytes, average if elapsed >= SLOW_FOR.total_seconds() else None


def swap_patience(downloaded: int) -> timedelta:
    """How long a stalled download may go without data before another copy is looked for."""
    return SWAP_AFTER if downloaded > 0 else SWAP_AFTER_NOTHING


# --------------------------------------------------------------------------
# swarm death
# --------------------------------------------------------------------------

# States where "no seeds connected" says nothing about the swarm. metaDL is
# deliberately NOT here: stuck fetching metadata with nobody around is dead.
_NOT_JUDGED_STATES = (
    DONE_STATES | PAUSE_STATES | IMPORTING_STATES | ERROR_STATES
    | (WAIT_STATES - {"metaDL"})
)


def swarm_dead(
    torrent: dict[str, Any],
    *,
    now_ts: float,
    first_seen_ts: float,
    dead_since_ts: float | None,
    grace_s: int = 600,
    window_s: int = 600,
) -> tuple[bool, float | None]:
    """(is_dead, new_dead_since_ts) for a qBittorrent torrent dict.

    Dead-looking = availability known and < 1 (no complete copy reachable) and
    zero connected seeds. It must look dead continuously for ``window_s``; any
    sign of life returns (False, None), which resets the clock.
    """
    # Grace counts from whichever is later, so a watcher restart (fresh
    # first_seen) never makes an old torrent instantly judgeable — and vice versa.
    try:
        added_on = float(torrent.get("added_on") or 0)
    except (TypeError, ValueError):
        added_on = 0.0
    start = max(float(first_seen_ts or 0), added_on)
    if now_ts - start < grace_s:
        return False, None

    if (torrent.get("state") or "") in _NOT_JUDGED_STATES:
        return False, None
    try:
        if float(torrent.get("progress") or 0) >= 1.0:
            return False, None
    except (TypeError, ValueError):
        pass

    try:
        availability = float(torrent.get("availability"))
    except (TypeError, ValueError):
        availability = -1.0
    seeds = torrent.get("num_seeds")
    if availability < 0 or seeds is None:
        return False, None  # unknown is not evidence of death

    if availability < 1 and int(seeds) == 0:
        since = dead_since_ts if dead_since_ts is not None else now_ts
        return (now_ts - since >= window_s), since
    return False, None


# --------------------------------------------------------------------------
# why a download is stuck
# --------------------------------------------------------------------------

_TRACKER_WORKS = 2
_TRACKER_FAILS = {4, 5, 6}   # not working; qBittorrent 5 splits off "tracker error" and "unreachable"
_URL_RE = re.compile(r"\b\w+://\S+")


def why_stuck(torrent: dict[str, Any] | None, trackers: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """(why, said) for a stalled download: the likely cause in our own words, safe in an alert, and up to
    three different messages from its trackers, which are written by strangers. An address in a message is
    dropped: a private tracker's holds the user's key."""
    if torrent is None:
        return "qBittorrent no longer has it.", []
    real = [t for t in trackers if "://" in str(t.get("url") or "")]     # not the DHT, PeX and LSD rows
    said = list(dict.fromkeys(m for t in real if (m := _URL_RE.sub("", str(t.get("msg") or "")).strip())))[:3]
    return _why(torrent, real), said


def _why(torrent: dict[str, Any], trackers: list[dict[str, Any]]) -> str:
    state = torrent.get("state")
    if state == "missingFiles":
        return "Its files are missing from the disk."
    if state == "error":
        return "qBittorrent stopped it with an error."
    if float(torrent.get("progress") or 0) >= 1:
        return "It finished downloading; Sonarr/Radarr reports the problem."
    seeds = int(torrent.get("num_seeds") or 0)
    if seeds > 0:
        return f"Connected to {seeds} seeder(s), but they are not sending anything."
    if trackers and all(t.get("status") in _TRACKER_FAILS for t in trackers):
        return f"None of its {len(trackers)} tracker(s) answers, and no seeder is connected."
    listed = int(torrent.get("num_complete") or 0)
    if listed > 0:
        return f"Its trackers list {listed} seeder(s), but none can be reached."
    if state == "metaDL":
        return "It never got its list of files: nobody who has it can be reached."
    if any(t.get("status") == _TRACKER_WORKS for t in trackers):
        return "Its trackers answer, but list nobody with a complete copy."
    return "No seeder is connected."


# --------------------------------------------------------------------------
# a lost connection
# --------------------------------------------------------------------------

TOGETHER_S = 900             # downloads that stopped within this long of each other stopped together
LOST_AFTER_S = 300           # nothing moved for this long
LOST_MAX_S = 6 * 3600        # after this long, they are treated as ordinary stalls again


def stopped_together(waiting: Collection[float], last_moved: float | None, peers: int, now_ts: float) -> bool:
    """True when it was probably the connection that stopped, not each torrent by itself.

    waiting: when each unfinished download that is trying to download last received data. last_moved: the
    same for any download at all, finished ones too. peers: everyone qBittorrent is connected to, on every
    torrent. One connected peer anywhere proves the connection works. Two torrents that died on different
    days did not stop together, and after LOST_MAX_S this stops holding them, so dead downloads can never
    keep each other from being replaced."""
    if peers > 0 or last_moved is None or not LOST_AFTER_S <= now_ts - last_moved < LOST_MAX_S:
        return False
    return sum(1 for moved in waiting if last_moved - moved <= TOGETHER_S) >= 2
