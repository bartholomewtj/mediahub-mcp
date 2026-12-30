"""Release search: from a target to ranked releases.

One interface, `find_releases(target, ...)`, for every place that looks for a release: the
`releases` and `search` tools, the watch loop's swap of a stalled download, and its rescue of a
request that never grabbed anything. Its implementation builds the search context for any target
kind (q: a download, m: a missing movie, s: a missing season, e: a missing episode), runs the
search (Sonarr/Radarr's own, or Prowlarr with a query) and ranks the results.
`health.judge_releases` is its internal seam: the pure filters and score. What the filters refused
comes back too, with the reasons.

The context is what the filters need: what to search for, the runtime and episode count the size
check reads, the show or movie that decides whether foreign-language releases are normal, and for
a download the current release (title, resolution, seeders, and whether it is dead). A download is
dead when qBittorrent or Sonarr/Radarr report an error, or when it has no seeders. A dead one takes any
release with a seeder; a missing item has no current release and needs the usual minimum.

The search sites' seeder numbers are checked with the torrents' own trackers (app/swarm.py), and a torrent
that already failed for the title is recognised by its hash, whatever name it is listed under. A season
pack is only replaced by a release that holds all the episodes it is for.

With a TypeSafe key, the releases that pass are shown to Jev (app/jev.py), which can refuse one whose name
is another title, episode or season, or has the wrong language, and can clear one that only looks foreign.

Callers keep their own options: `limit`, the indexer track records (the watch loop reads them once
per pass), the live queue records and torrent (the watch loop already has them). Minting release
keys and grabbing stay with the callers. This module must not import tools.py: the watch loop
imports it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Any

from . import config, health, ids, jev, stack, swarm

log = logging.getLogger("mediahub.releases")

# Prowlarr categories searched by `search`: movies, TV.
_CATEGORIES = {"radarr": [2000], "sonarr": [5000]}


class ReleaseError(Exception):
    """The target is gone, or is a kind that has no releases. The message is safe to show."""


@dataclass(frozen=True)
class Download:
    """A download's live state, for a caller that has already read it (the watch loop)."""

    records: list[dict[str, Any]]      # its *arr queue records (a season pack has one per episode)
    torrent: dict[str, Any] | None     # its qBittorrent torrent; None when qBittorrent has none


@dataclass(frozen=True)
class Context:
    """What a search for one target looks for, and what the found releases are measured against."""

    app: str
    search: dict[str, Any]                 # stack.release_search keywords
    runtime: int | None = None
    owner: dict[str, Any] | None = None    # the Radarr movie or Sonarr series
    episode_count: int = 1
    prefer_full_season: bool = False
    needed_episodes: tuple[int, ...] = ()  # for a season pack: the episodes it is for
    current_title: str | None = None
    current_hash: str | None = None
    title_id: int | None = None            # the movie or series id, for its download history
    current_resolution: int | None = None
    current_seeders: int = 0
    current_dead: bool = False
    queue_ids: tuple[int, ...] = ()
    wanted: jev.Wanted | None = None       # what Jev compares release names with


@dataclass(frozen=True)
class Found:
    context: Context
    results: list[dict[str, Any]]   # every release the search returned (stranger-written)
    ranked: list[dict[str, Any]]    # those that passed the filters, best first (health.judge_releases)
    rejected: list[dict[str, Any]]  # the others, each {"release", "why": [(kind, text), ...]}
    opinions: dict[int, dict[str, bool]]   # what Jev was sure about, by id(release); empty without a key


def failed(record: dict[str, Any], torrent: dict[str, Any] | None) -> bool:
    """qBittorrent or Sonarr/Radarr say this download is in error (the inputs of the `error` verdict)."""
    if (torrent or {}).get("state") in health.ERROR_STATES:
        return True
    if (record.get("status") or "").lower() == "failed":
        return True
    return (record.get("trackedDownloadStatus") or "").lower() == "error"


def is_dead(record: dict[str, Any], torrent: dict[str, Any] | None) -> bool:
    """Dead: in error, or no seeders (no torrent at all counts as no seeders)."""
    return failed(record, torrent) or int((torrent or {}).get("num_seeds") or 0) <= 0


def _wanted(owner: dict[str, Any] | None, season: Any = None, episode: Any = None) -> jev.Wanted | None:
    title = (owner or {}).get("title")
    if not title:
        return None
    language = "English"
    if health.foreign_ok(owner):
        language = f"{owner['originalLanguage']['name']} or English"
    return jev.Wanted(title=str(title), year=owner.get("year") or None, season=season, episode=episode,
                      language=language)


def _wanted_for(ctx: Context, rel: dict[str, Any]) -> jev.Wanted:
    """The wanted item as this release would name it. An alternative title Sonarr/Radarr know replaces the
    main one. Where Sonarr matched the name's numbers to other ones (scene numbering), the numbers in the
    name are not ours to compare, and Jev is not asked about them."""
    owner, scene = ctx.owner or {}, rel.get("sceneMapping") or {}
    known = [a.get("title") for a in (*(owner.get("alternateTitles") or []), scene) if isinstance(a, dict)]
    wanted = replace(ctx.wanted, title=jev.title_for(str(rel.get("title") or ""), ctx.wanted.title,
                                                     tuple(str(k) for k in (*known, owner.get("originalTitle")) if k)))
    mapped = (rel.get("mappedSeasonNumber"), rel.get("mappedEpisodeNumbers"))
    renumbered = mapped[0] is not None and mapped != (rel.get("seasonNumber"), rel.get("episodeNumbers"))
    return replace(wanted, compare_numbers=False) if renumbered else wanted


async def _ask_jev(ctx: Context, ranked: list[dict[str, Any]], rejected: list[dict[str, Any]]
                   ) -> tuple[dict[int, dict[str, bool]], list[dict[str, Any]]]:
    """(opinions by id(release), rows for jev.record) for the releases whose fate Jev can change: those
    that passed, and those whose only fault is a language tag."""
    if not jev.enabled() or ctx.wanted is None:
        return {}, []
    tagged = sorted((i for i in rejected if health.only_tagged_foreign(i)),
                    key=lambda i: -int(i["release"].get("seeders") or 0))
    items = [(i["release"], "pass") for i in ranked] + [(i["release"], "language") for i in tagged]
    items = [(rel, old) for rel, old in items if rel.get("title")]
    pairs = [(str(rel["title"]), _wanted_for(ctx, rel)) for rel, _ in items]
    answers = await jev.judge(pairs)
    rows = [{"id": id(items[i][0]), "name": pairs[i][0], "wanted": pairs[i][1], "p": p, "old": items[i][1]}
            for i, p in sorted(answers.items())]
    return {r["id"]: jev.opinion(r["p"]) for r in rows}, rows


async def download_records(t: ids.Target) -> list[dict[str, Any]]:
    """The queue records of a q: target (one per episode for a season pack)."""
    recs = [r for r in await stack.queue(t.app)
            if (r.get("downloadId") or "").lower() == t.key.lower()]
    if not recs:
        raise ReleaseError("that download is no longer in the queue")
    return recs


async def _torrent(download_id: str) -> dict[str, Any] | None:
    try:
        torrents = await stack.qbit_torrents()
    except Exception:
        return None   # qBittorrent unreadable: no seeders known
    return next((x for x in torrents if (x.get("hash") or "").lower() == download_id.lower()), None)


async def context(t: ids.Target, download: Download | None = None) -> Context:
    """The search context for a target. For a q: target, `download` (records and torrent already
    read) saves reading the queue and qBittorrent again."""
    if t.kind == "q":
        if download is None:
            recs = await download_records(t)
            download = Download(recs, await _torrent(t.key))
        r0 = download.records[0]
        n = len(download.records)
        if t.app == "radarr":
            search: dict[str, Any] = {"movie_id": r0.get("movieId")}
            owner = r0.get("movie")
        elif n > 1:
            search = {"series_id": r0.get("seriesId"), "season": (r0.get("episode") or {}).get("seasonNumber")}
            owner = r0.get("series")
        else:
            search = {"episode_id": r0.get("episodeId")}
            owner = r0.get("series")
        pack = t.app == "sonarr" and n > 1
        ep = r0.get("episode") or {}
        season = ep.get("seasonNumber") if t.app == "sonarr" else None
        return Context(
            app=t.app, search=search, runtime=(owner or {}).get("runtime"), owner=owner,
            episode_count=n if pack else 1, prefer_full_season=pack, current_hash=t.key,
            title_id=r0.get("movieId" if t.app == "radarr" else "seriesId"),
            needed_episodes=tuple(int(e["episodeNumber"]) for r in download.records
                                  if (e := r.get("episode") or {}).get("episodeNumber")) if pack else (),
            current_title=r0.get("title"),
            current_resolution=((r0.get("quality") or {}).get("quality") or {}).get("resolution"),
            current_seeders=int((download.torrent or {}).get("num_seeds") or 0),
            current_dead=is_dead(r0, download.torrent),
            queue_ids=tuple(r["id"] for r in download.records),
            wanted=(None if t.app == "sonarr" and season is None
                    else _wanted(owner, season, None if pack else ep.get("episodeNumber"))))
    if t.kind == "m":
        m = await stack.get_movie(t.int_key)
        if not m:
            raise ReleaseError("that movie is no longer in Radarr")
        return Context(app=t.app, search={"movie_id": m["id"]}, runtime=m.get("runtime"), owner=m,
                       wanted=_wanted(m))
    if t.kind == "s":
        s = await stack.get_series(t.int_key)
        if not s:
            raise ReleaseError("that show is no longer in Sonarr")
        season = int(t.extra)
        count = next(((x.get("statistics") or {}).get("totalEpisodeCount") or 1
                      for x in s.get("seasons") or [] if x.get("seasonNumber") == season), 1)
        return Context(app=t.app, search={"series_id": s["id"], "season": season}, runtime=s.get("runtime"),
                       owner=s, episode_count=count, prefer_full_season=True, wanted=_wanted(s, season))
    if t.kind == "e":
        ep = await stack.get_episode(t.int_key)
        if not ep:
            raise ReleaseError("that episode is no longer in Sonarr")
        s = await stack.get_series(ep["seriesId"])
        return Context(app=t.app, search={"episode_id": ep["id"]}, runtime=(s or {}).get("runtime"), owner=s,
                       wanted=_wanted(s, ep.get("seasonNumber"), ep.get("episodeNumber")))
    raise ReleaseError("releases work on downloads and missing items only")


async def _track_records(app: str) -> dict[str, tuple[int, int]]:
    try:
        return await stack.indexer_track_record(app)
    except Exception:
        return {}


async def _failed(ctx: Context) -> dict[str, str]:
    """The torrents that failed for this title lately; {} when history can't be read."""
    title_id = ctx.title_id or (ctx.owner or {}).get("id")
    if not title_id:
        return {}
    try:
        return await stack.failed_downloads(ctx.app, int(title_id))
    except Exception as exc:
        log.warning("failed-download history unreadable: %s", exc)
        return {}


async def _swarms(results: list[dict[str, Any]], ranked: list[dict[str, Any]],
                  rejected: list[dict[str, Any]]) -> dict[str, health.Swarm]:
    """The trackers' counts for the releases whose fate they can change: those that passed, best first,
    then those with too few seeders and no other fault."""
    if not config.TRACKER_CHECK:
        return {}
    thin = [i for i in rejected if {kind for kind, _ in i["why"]} == {"seeders"}]
    hashes = [h for i in [*ranked, *thin] if (h := health.info_hash(i["release"]))]
    if not hashes:
        return {}
    try:
        torrents = await stack.qbit_torrents()
    except Exception:
        torrents = []
    return await swarm.check(hashes, swarm.trackers_from(results, torrents))


async def find_releases(target: ids.Target | str, *, query: str | None = None,
                        download: Download | None = None,
                        history_counts: dict[str, tuple[int, int]] | None = None,
                        limit: int | None = None) -> Found:
    """Search for releases for a target and rank them, best first.

    query: search Prowlarr with this text instead of Sonarr/Radarr's own search; then a full season
    is not preferred. download: a q: target's live queue records and torrent, when already read.
    history_counts: indexer -> (imported, failed); read from *arr history when not given.
    limit: keep at most this many ranked releases.
    Raises ReleaseError when the target is gone; search failures propagate."""
    t = ids.decode(target) if isinstance(target, str) else target
    ctx = await context(t, download)
    if query is None:
        results = await stack.release_search(t.app, **ctx.search)
    else:
        results = await stack.prowlarr_search(query, categories=_CATEGORIES[t.app])
        for r in results:  # Prowlarr results have no parsed quality; give the filters a name to read
            r.setdefault("quality", {"quality": {"name": r.get("title") or ""}})
            r.setdefault("rejected", False)
    rules = dict(
        history_counts=await _track_records(t.app) if history_counts is None else history_counts,
        current_resolution=ctx.current_resolution, current_seeders=ctx.current_seeders,
        current_dead=ctx.current_dead, current_title=ctx.current_title,
        runtime_minutes=ctx.runtime, episode_count=ctx.episode_count,
        prefer_full_season=ctx.prefer_full_season and query is None,
        needed_episodes=ctx.needed_episodes if query is None else (),   # Prowlarr does not parse names
        current_hash=ctx.current_hash, failed=await _failed(ctx),
        allow_foreign=health.foreign_ok(ctx.owner))
    ranked, rejected = health.judge_releases(results, **rules)
    rules["swarms"] = await _swarms(results, ranked, rejected)
    if rules["swarms"]:
        ranked, rejected = health.judge_releases(results, **rules)
    opinions, rows = await _ask_jev(ctx, ranked, rejected)
    if opinions:
        ranked, rejected = health.judge_releases(results, opinions=opinions, **rules)
        now = {id(i["release"]): "+".join(k for k, _ in i["why"]) for i in rejected}
        await jev.record([{**r, "new": now.get(r["id"], "pass")} for r in rows])
    return Found(ctx, results, ranked if limit is None else ranked[:limit], rejected, opinions)
