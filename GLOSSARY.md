# MediaHub glossary

The words MediaHub's code, tools and docs use for its domain. One short entry each; when you
introduce or rename a concept, add or update its entry here.

**Request.** Asking for a movie or for named seasons (or some episodes of one season) of a show
through `request`. MediaHub adds or re-monitors the title in Radarr/Sonarr, starts a search, and
records it in `data/requests.json` (kept 14 days). Requests are bounded by the disk guard and an
hourly cap, and the watch loop rescues those that never grab anything.

**Scope.** How much of a title a request or a delete is about: **Whole** (a movie, or a show
entirely), **Seasons** (the named seasons of a show) or **Episodes** (some episodes of exactly one
season). It is a value (`app/scope.py`): parsed once from a tool's `seasons`/`episodes` arguments
(episodes need exactly one season), read back from a requests.json or deletions.json row (the
`seasons` and `episodes` keys, plus the legacy `season_numbers` that undo uses after a whole-show
delete), or from a cleanup candidate id (`w:` is Seasons, `t:` is Whole). It answers which seasons
and episodes it covers, how to describe itself in an alert, and the key a delete_any confirmation
code is bound to. It is written back under the same row keys, so nothing on disk changes.

**Deletion.** Removing a title, some of its seasons or some episodes: the files go to the *arr
recycle bin, the seeding torrent that holds the same files is removed, and a row goes into
`data/deletions.json` (kept 30 days). Two tools make one: `delete` takes a cleanup candidate
(confirmed in a form, or in bounded mode without one), and `delete_any` takes anything the owner
names (a stated reason, plus a one-time code when that gate is on). A delete that fails part-way is logged too,
with "[FAILED part-way]" and the files it recorded, however it was confirmed. The module is `app/deletions.py`:
`plan` checks the target against live state and reads what the delete needs once (title, scope, size, the files
to record), `execute` carries the plan out under a Confirmation, and `history` is what `deleted()` returns.

**Undo.** Bringing a deletion back within 7 days with `undo_delete`: the recorded files move back
out of the recycle bin, the title is added back to Sonarr/Radarr (or its seasons re-monitored) and
rescanned. Seeding torrents are not restored. After the window, `deleted()` says how to request
the title again. Each delete in `deleted()` carries its undo steps: the `undo_delete` call while it can
still be undone automatically, else what to move by hand or what to request again (`deletions.undo`,
`deletions.history`).

**Confirmation.** How the owner OKs a destructive action before it runs (`app/confirm.py`). `delete`
and `remove_blocklist` ask in a confirm form: **approved** (ticked), **declined** (nothing happens) or
**bounded** (no human answered: a client that cannot show a form, or nobody at one). Bounded actions
are capped per rolling 24 hours (5 remove+blocklists; deletes have no cap but only ever take cleanup
candidates). `delete_any` instead needs a stated reason and, when `DELETE_ANY_REQUIRE_CODE` is on, a
one-time code the server sends the owner through the alert channel (the code gate in
`app/deletions.py`: 6 digits, 10 minutes, 3 tries, single use, bound to the item and its Scope). Its mode
is `code`, `no_code` or `disabled` (a code is required but there is no alert channel).

**Cleanup candidate.** A title or some seasons that `cleanup_candidates` suggests deleting:
fully watched on the owner's Plex account and not recently, not playing or part-way, not rated
loved, and not watched recently by another account. Its id is `t:` (a whole title) or
`w:sonarr:<id>:<seasons>` (watched seasons). Bounded-mode deletes may only take candidates.

**Target.** An opaque, deterministic id the server hands the agent (`app/ids.py`): `q:` a
download, `m:` a missing movie, `s:` a missing season, `e:` a missing episode, `t:` a whole title,
`w:` watched seasons. Actions accept only these (or a release key), never raw *arr ids or hashes,
and re-check them against live state before acting.

**Release.** One indexer search result for a target: a torrent someone else named, so its title
and any error text stay fenced as `untrusted`. Reads mint a short-lived `release_key` for each;
`grab` takes only that key. Every release search goes through one module, `app/releases.py`
(`find_releases`): the `releases` and `search` tools and the watch loop's swap and rescue. It builds
the target's search context (what to search for, runtime and episode count for the size check, and
for a download the current release), searches Sonarr/Radarr (or Prowlarr with a query), and ranks:
filters (junk, size, archives, language) and a score weighted by the indexer's track record, in
`app/health.py`. A replacement for a download must have at least 3 seeders and twice the download's,
unless the download is **dead** (qBittorrent or Sonarr/Radarr report an error, or it has no seeders):
then one seeder is enough, though the watch loop gives up a stalled one only for a release with five. Seeder counts come from the torrent's trackers where they answer
(`app/swarm.py`), else from the search site. A season pack is only replaced by a release with every episode
it is for. Each release that did not pass comes back with every reason why.

**Release judge.** An optional classifier (TypeSafe's Jev, `app/jev.py`) that reads a release's name and
says whether it is the wanted title, episode or season, and in an acceptable language. Only an answer it is
**sure** of counts: a no refuses the release, a yes can only clear one refused for a language tag in its
name. Every other rule, and Sonarr/Radarr's own rejections, stand whatever it says.

**Ghost show.** A show Plex lists that has no episode files on disk (`app/ghosts.py`). The weekly Plex
audit finds them (Plex shows matched to Sonarr series after a rescan), fixes the cause where the files
should exist (a search), removes from Sonarr what nothing wants (the second audit that sees it empty, at
least six days after the first; no file is touched), and has Plex scan and empty its trash.

**Watch loop.** The background loop (`app/watch.py`, every two minutes, never calls an LLM) that
keeps downloads moving: it checks each download against qBittorrent, rechecks nearly finished stalls,
keeps a stalled download and its progress for a day before it swaps it for a healthier release (at most
twice a week per title), rescues requests that never grabbed anything, and raises a
problem plus one alert for what it cannot fix. While the **connection is lost** (the downloads stopped
together, or qBittorrent is disconnected) it holds everything instead.

**Leaving soon.** The optional Plex collection (`app/leaving.py`, `LEAVING_SOON`) that shows the household
the whole-title cleanup candidates. Taking a title out of it keeps that title from being a candidate.

**Download verdict.** The state MediaHub gives one download (one torrent; a season pack is one
download of many queue records): waiting, grace, progressing, stalled, almost_done_stalled, paused,
error, importing or done. The watch loop gives it each pass (`health.classify_download`; stalled means
no progress for 40 minutes after 30 minutes of grace, or a dead swarm), keeps it in its state file and
publishes it; `status()`, `library()`, `problems()` and the status page read it through one module,
`app/downloads.py`, which joins the Sonarr/Radarr queues with qBittorrent. A download the loop has not
judged yet is waiting. qBittorrent's error and missingFiles are problems at once; stalledDL is a
problem only when the verdict is stalled or almost_done_stalled; paused is not a problem. A torrent in
no Sonarr/Radarr queue is never judged by the loop, so qBittorrent's state alone decides its problems. With the loop off
(`WATCH_ENABLED=false`) the verdict is the instant rule instead (error, missingFiles and stalledDL are
stalled) and rows say `verdict_source: "qbittorrent"` (else `"watch"`). `library()` keeps a `stalled`
flag: true for stalled and almost_done_stalled.
