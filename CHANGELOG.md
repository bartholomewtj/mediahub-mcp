# Changelog

## 0.3.4 — 2026-12-30

The watch loop is patient, picks replacements that are really alive, and says why a download is stuck.

- Change: a stalled download is **kept, with its progress, for 24 hours** (6 if it never received anything) before
  the loop looks for another copy. It used to give up after 10 to 40 minutes and lose what was downloaded.
- Fix: the limit of 2 swaps was counted per torrent, so every replacement started again at 0. It is now
  **2 a week per title**, and so is the alert: one a week, for a stall only after 3 days.
- Change: a stalled download is only given up for a release with **at least 5 seeders**.
- Fix: **slow downloads held up the queue.** `setup wire` now has qBittorrent leave downloads under 50 KiB/s out of
  its limit, and allow 15 active torrents. Run it once after updating.
- Fix: time spent queued counted as a stall.
- Fix: a stalled **season pack** could be swapped for a single episode, and the rest of the season was dropped.
  A pack is now only replaced by a release with every episode it is for. When there are only parts, the pack
  stays and the problem says so.
- Fix: a dead torrent could be replaced by **the same torrent** listed under another name. It is now recognised
  by its hash, and so is one that failed for the same title in the last 14 days.
- Feature: seeder counts are **checked with the torrents' own trackers** before a release is chosen
  (`TRACKER_CHECK`). The question leaves from MediaHub's own address, so it is off by default with a VPN and in
  core mode.
- Feature: `status`, `library` and `problems` say **why** a stuck download is stuck, and what its trackers said.
- Feature: when all downloads stop together, the **connection** is reported once, and nothing is swapped.
- Feature: `LEAVING_SOON` names a **Plex collection** that shows the household the cleanup candidates. Taking a
  title out of it keeps that title. Off by default.

## 0.3.3 — 2026-12-24

**Update if you delete titles with MediaHub.** 0.3.2 and earlier could delete after a "no", and could call a
permanent delete undoable.

- Fix: a confirm form sent **without ticking the box** no longer deletes. `delete` and `remove_blocklist` never
  got the form's real outcome: an unticked form still ran the action, a declined one raised an error instead of
  the declined result, and a cancelled one fell over ("elicitation was cancel") instead of going bounded.
- Fix: MediaHub refuses to delete from Sonarr or Radarr while that app has **no recycle bin** (their own
  default), before any form or code. Such a delete can't be undone, yet it went ahead and `deleted()` offered an
  undo for 7 days. `deleted()` and `undo_delete` now say so for deletes already made that way. A full install
  isn't affected, because `setup wire` sets the folder. With your own apps, set one under Settings > Media
  Management > Recycling Bin.
- Feature: `GET /api/health`, the read-only daily health check for probes on this computer. It needs no token,
  returns no secrets and never sends a test alert.
- Change, cloud storage only: the playback cache can grow to **160 GB** instead of 50, and gives space back to keep
  50 GB of the disk free. Titles from the last 7 days keep their local copy after they upload (the newest 40 GB).
  For the old sizes, set `CLOUD_CACHE_MAX_SIZE=50G` and `CLOUD_RECENT_BYTES=0` in `stack.env`.
- Feature, cloud storage only: files are read in four parts at once. With `CLOUD_PREFETCH=true` (off by default)
  MediaHub also fetches the next two unwatched episodes of a show while someone is watching it.
- Docs: `request` and `set_rating` take a public TMDB ID. The README said every change needs a server-issued one.
- Fix: one failed chunk download no longer hangs a cloud episode forever (black screen in Plex, nothing in the
  logs). rclone's parallel reader (`CLOUD_READ_STREAMS`, on since the playback cache) never noticed a failed
  chunk and waited for it for good. `mediahub-cloud` now builds rclone 1.76.1 with the fix proposed in
  rclone PR #9916 (`compose/cloud/rclone-parallel-reader.patch`), so a failed chunk is logged and retried, and
  a dead remote gives a read error. The first cloud image build now compiles rclone and takes a few minutes.

## 0.3.2 — 2026-12-15

Weekly Plex library audit, refreshed neutral MCP-guardrail documentation, and lint/CI hygiene.

- Feature: weekly **Plex audit** (`app/ghosts.py`, `PLEX_AUDIT=SUN 10:30`, `off` disables) so Plex lists no
  show without files. After a Sonarr rescan it matches Plex shows to Sonarr series; a show with no episode
  files that is monitored with aired episodes missing gets a Sonarr search (3 a run, above the disk guard),
  one nothing wants is removed from Sonarr on the second audit that sees it empty (six or more days later,
  `delete_files=false`, so no file is ever touched), and Plex scans each TV library and empties its trash.
  Stops without changing anything when the media mount is down, Plex/Sonarr is unreadable, the rescan
  fails, or too many shows look empty at once. New `health()` row `plex audit`. Movies are not covered.
- `delete_series(series_id, *, delete_files=True)`; adapter methods `command_status`, `plex_scan`,
  `plex_scanning`, `plex_empty_trash`; `plex()` takes a `method` and accepts an empty reply.
- Docs: updated `README.md` and the interactive architecture guide (`docs/index.html`) — and regenerated
  `docs/architecture-preview.png` — to lead with the guarded MCP gateway (server-issued opaque IDs,
  untrusted-text fencing, one-time delete codes, 7-day undo bin) and neutral personal media-library
  framing throughout; added the Glama MCP server score badge to `README.md`.
- CI: added `ruff` lint checks (`ruff.toml`, `lint` job in `.github/workflows/ci.yml`), a local CI runner
  (`scripts/local-ci.ps1`, `scripts/Dockerfile.ci`), and a pre-commit hook (`tools/ci/pre-commit.sh`).

## 0.3.1 — 2026-12-06

Interactive architecture guide UX polish and strictly read-only `mh doctor` setup checks.

- Docs: redesigned the interactive architecture guide (`docs/index.html`) with a top **From your
  perspective / What you get** explainer, direct instructional copy (zero metaphors), click-to-inspect
  container cards, and collapsed technical reference menus; set **All containers** as the default
  view with a non-crossing layout highlighting the **Hybrid Storage (Local Disk → Encrypted Cloud)**
  tier (plus an optional **Simple** 6-block view); regenerated `docs/architecture-preview.png` and
  aligned `README.md`.
- Fix: `compose/scripts/doctor.{sh,ps1}` now passes `--no-deps` to `mh run --rm --no-deps -T setup check`
  so `mh doctor` never recreates running containers even mid-upgrade.

## 0.3.0 — 2026-12-06

Turnkey security, onboarding, diagnostics, cloud parity, 3-2-1 verified backups, one-command
restore, offline Emergency Recovery Kit, and the public interactive architecture guide.

- Security: universal DNS-rebinding (`Host`/`Origin`) middleware across all HTTP routes (`/`,
  `/api/*`, `/mcp`) in `app/main.py`; non-loopback hosts allowed via `MCP_ALLOWED_HOSTS` now require
  `Authorization: Bearer <MCP_TOKEN>` on `/` and `/api/*` as well while loopback (`127.0.0.1`,
  `localhost`, `[::1]`) keeps the read-only status page token-free (`docs/connect-remote.md`).
- Security: added `security_opt: ["no-new-privileges:true"]` to standard services (`net`, `mediahub`,
  `flaresolverr`, `prowlarr`, `sonarr`, `radarr`, `qbittorrent`, `plex`, `bazarr`) while leaving
  `mediahub-cloud` (FUSE) and `gluetun` (`NET_ADMIN`) untouched; added a `warning`-severity
  `secret file permissions` (`0600`) check to `compose/scripts/health-host.sh`.
- CI: added `full-vpn-cloud` to `.github/workflows/ci.yml` compose validation matrix and added
  `.github/workflows/release-images.yml` to publish opt-in multi-arch (`linux/amd64`, `linux/arm64`)
  GHCR images on public release tags (`v*`).
- New: one-command idempotent bootstrap (`compose/scripts/init.{sh,ps1}`, `mh init`) and strictly
  read-only self-diagnostics (`compose/scripts/doctor.{sh,ps1}`, `mh doctor`) with 1-line actionable
  fix hints; wired `init`, `doctor`, `backup`, `restore`, and `recovery-kit` as convenience
  subcommands in `compose/mh.{sh,ps1}` while keeping all Docker Compose passthrough commands intact.
- New: read-only "Finish Setup" checklist banner in `app/static/index.html` (auto-hides once Plex
  is claimed and Prowlarr has indexers) plus a prominent banner when `cloud mount` is offline, and
  actionable cloud-sentinel failure guidance in `app/checks.py`.
- New: Linux parity `compose/scripts/setup-cloud.sh` and `compose/scripts/plex-cloud-safe.sh`;
  safe `--reconnect` / `-Reconnect` OAuth refresh in both `setup-cloud.{sh,ps1}` (backs up
  `rclone.conf`, preserves crypt keys, verifies decryption before saving) with a clear Google OAuth
  "In production" guide; optional `CLOUD_MOUNT_EXTRA_FLAGS` / `CLOUD_MOVER_EXTRA_FLAGS` in
  `compose/cloud/{entrypoint,mover}.sh` for non-Drive rclone backends.
- New: 3-2-1 backup hardening and recovery — `tar -tzf` archive verification before pruning,
  degraded-cloud pre-stop guard (switches to hot backup unless `--force`/`-Force`), and optional
  `--offsite`/`-Offsite` (`BACKUP_OFFSITE=true`) encrypted mirror to `${CLOUD_REMOTE}:_backups/`
  in `compose/scripts/backup.{sh,ps1}`; one-command `compose/scripts/restore.{sh,ps1}` (`--list`,
  `--dry-run`, `--volume`, `--from-cloud`); offline passphrase-encrypted Emergency Recovery Kit
  (`app/recovery_kit.py`, `compose/scripts/recovery-kit.{sh,ps1}` using PBKDF2-600k + AES-256-GCM).
- Docs: added the interactive public architecture guide (`docs/index.html`, `docs/.nojekyll`,
  `docs/architecture-preview.png`), integrated `## How It Works` and `## Optional Cloud Storage`
  into `README.md`, and synced `INSTALL.md`, `UPDATE.md`, and `docs/connect-remote.md`.
- New: optional cloud-backed library overlay (`compose/cloud.yml`, enabled with `MEDIAHUB_CLOUD=rclone` in
  `MEDIAHUB_STACK=full`). Adds `mediahub-cloud` (`compose/cloud/`: pinned `rclone 1.68.2` + `mergerfs` +
  `fuse3`), merging local `MEDIA_ROOT` (first-found write target so downloads and hardlinks stay local) with
  an encrypted remote (`<MEDIAHUB_HOME>/rclone.conf`, copied into a writable container path for OAuth token
  refreshes) via `CLOUD_MOUNT_DIR` (`:rshared` → `:rslave`), plus a zero-gap offloader (`mover.sh`) that
  moves aged files (`CLOUD_MIN_AGE`, default `24h`) per-season/per-movie smallest first after refreshing the
  live VFS cache and verifying remote byte sizes.
- New: cloud-aware disk guard (`LOCAL_DISK_PATH`), `cloud mount` sentinel check (`CLOUD_SENTINEL`,
  `/media/.cloud-mounted`), `health-host.{ps1,sh}` check for `mediahub-cloud`, `*_cloud-cache` exclusion in
  `backup.{ps1,sh}`, and setup helpers (`compose/scripts/setup-cloud.ps1`,
  `compose/scripts/plex-cloud-safe.{py,ps1}`).
- Fix: with the cloud overlay, qBittorrent waits for `/media/.cloud-mounted` before it starts
  (`compose/cloud/wait-cloud-mount.sh`, up to 180 s, then Docker restarts it). Docker Desktop starts all
  containers together and ignores `depends_on: service_healthy`, so qBittorrent used to load its torrents
  before the mount was up and mark them `missingFiles`.
- Fix: the watch loop brings back a `missingFiles` torrent whose files are on disk (start, then one recheck)
  instead of swapping it, and does nothing while the cloud mount is not up.
- Fix: hours the PC or the stack was off no longer count as a stall. A download that had not reconnected yet
  was swapped and blocklisted within seconds of a start.
- Fix: the watch loop no longer grabs a second copy of a request after a restart. It rescues only once that
  app's queue and qBittorrent were loaded for two passes, and never a target whose grab is still in qBittorrent.
- New: `health()` warns about finished torrents that are force-started and past the seeding time limit
  (`force-started seeding`). qBittorrent does not apply its seeding limits to them.
- Fix: `GET /api/status` has a new `now_playing_ok` field. It is `false` when the Plex sessions could not be
  read (call failed or timed out, unreadable reply, Plex down or no token), so a script can tell an unknown
  state from nobody watching. `now_playing` is unchanged. The snapshot is still cached for up to 45 s.
- Changed: a dead download (no seeders, or in error) can be replaced by a release with 1 seeder; it needed
  3. Anything else still needs 3, and twice the seeders of a download that is alive.
- New: `releases()` and `search()` say why releases did not pass: `rejected_by` counts each rule (seeders,
  size, language, junk, dangerous, quality, protocol, same_title, arr) and `rejected` lists up to 15 of them,
  best seeded first, with every reason. Names and Sonarr/Radarr's own text stay in `untrusted`.
- New: an optional release judge. With `TYPESAFE_API_KEY` in secrets.env, TypeSafe's Jev classifier checks
  whether a release that passed the filters is the right title, the right episode or season, and in an
  acceptable language, in the watch loop's swaps and rescues and in `releases()`/`search()`. A sure "no"
  refuses it (`title`, `episode` or `language` in `rejected_by`); a sure "yes" only lifts the rule about
  language tags in the name. Not sure, an error, a timeout or no key: nothing changes. It sees the release
  name and the wanted title, year, season, episode and language. Answers are kept, beside the built-in
  rule's, in `data/jev-decisions.json`. The thresholds were set on 231 release names, nearly all real
  (1,292 labelled cases, 3 runs): no right release was refused. README, Release judge.
- Update: `setup config-diff` shows the new optional key `TYPESAFE_API_KEY`. The image needs a rebuild
  (`typesafe-sdk`).
- New: a download that stays under 0.1 MB/s on average for 12 hours becomes a problem and one alert
  (`slow_download`). It is never swapped for that, and time the stack was off does not count.
- New: `health(test_alert?)`, the daily health check (read-only MCP tool, `app/healthcheck.py`). It runs
  the deep checks of `status(deep=true)` and eight more, all on by default: Prowlarr indexers working (none
  disabled for failures), stale requests (`HEALTH_REQUEST_STALE_HOURS`, 6), watch loop alive
  (`HEALTH_WATCH_STALE_MINUTES`, 30), monitored but missing (`HEALTH_MISSING_HOURS`, 24), imported but not in
  Plex (`HEALTH_PLEX_LAG_HOURS`, 2), Plex movie/show counts (`HEALTH_COUNT_MISMATCH_PCT`, 50), the alert path
  and the disk margin above the guard (`HEALTH_DISK_MARGIN_GB`, 20). Returns `{ok, failed, warnings,
  checks: [{ok, severity, check, detail, untrusted?, fix?}]}`; titles and error text only in `untrusted`.
  `test_alert=true` sends one test note.
- New: `fix("arr_search", target_id)` asks Sonarr/Radarr to search for a missing movie, season or episode
  (`m:`/`s:`/`e:`), the nudge `health()` suggests for stale requests and missing items.
- New: the result of every alert and code delivery (time, channel, kind, ok, HTTP status or error class;
  never a URL or key) is kept in `data/notify-last.json`; the alert path check fails when the last one
  failed.
- New: `compose/scripts/health-host.ps1` and `health-host.sh`, read-only host checks printed as JSON in the
  same shape: each container's state, health, restarts and uptime; FlareSolverr on 127.0.0.1:8191; the
  backup (Windows: the `HEALTH_BACKUP_TASK` scheduled task, default "MediaHub backup"; Linux: the newest
  stamped backup folder and a crontab line), at most `HEALTH_BACKUP_MAX_DAYS` (8) old.
- The `media` skill has a Daily health check section: `health()`, the host script as the one local step,
  safe nudges only, one re-check, a summary.
- Update: run `setup config-diff` to see the new optional `HEALTH_*` keys (defaults apply when absent), and
  re-render headless bot prompts so their allowed tools include `health` (UPDATE.md step 9).

## 0.2.0 — 2026-11-21

Episode-level requests and deletes, a fix for new shows that never downloaded, one "stalled" verdict
everywhere, and a restructure into deeper modules (scope, deletions, releases, downloads, clients,
jsonstore) with an in-memory stack adapter for tests. Tool names and parameters are unchanged apart from
the new optional `episodes` on `request` and `delete_any`; re-render headless bot prompts (UPDATE.md step 9).


- Changed: "stalled" now means what the watch loop means by it: no progress for 40 minutes (after 30
  minutes of grace), or a dead swarm. `status()`, `library()`, `problems()` and the status page all show the
  loop's verdict for each download (`verdict`: waiting, grace, progressing, stalled, almost_done_stalled,
  paused, error, importing or done); a download the loop has not looked at yet is "waiting". Before,
  `library()` called a download stalled the moment qBittorrent said stalledDL or metaDL, or it had no speed
  and no seeds, and `problems()` listed every stalledDL torrent. A qBittorrent stalledDL is now a problem only
  when the loop says stalled; error and missingFiles are still problems at once. A torrent in no Sonarr/Radarr
  queue (never judged by the loop) keeps the instant rule: error, missingFiles and stalledDL are problems,
  marked `verdict_source: "qbittorrent"`. `library()` keeps its
  `stalled` flag (and `counts.stalled_downloads`), true for stalled and almost_done_stalled.
- Changed: a paused download (qBittorrent pausedDL) shows as "paused" and is no longer a problem.
- With `WATCH_ENABLED=false` downloads fall back to qBittorrent's state (error, missingFiles and stalledDL
  count as stalled) and say `verdict_source: "qbittorrent"` (else `"watch"`).
- Fixed: `library()` reported a season pack's size as the torrent's size times its episodes (it added up
  every episode's queue record, and each carries the whole torrent's size). It now shows the torrent's size.
- Internal: one downloads module (`app/downloads.py`) joins the *arr queues with qBittorrent once and gives
  each download its verdict and title; status, library, problems, the page and the watch loop use it
  instead of three groupings and three stalled rules. The status page's queue gets a State column. The page,
  `status()` and `problems()` reuse the join for the status snapshot's 45 s (dropped by deletes, fixes and
  grabs), so they read the stack no more often than before; the watch loop and `library()` read live.

- Changed: `releases` and `search` on a download now treat it as dead when qBittorrent or Sonarr/Radarr
  report an error, even if it still has seeders, as the watch loop already did. A dead download's
  replacement no longer needs twice its seeders, so more healthy releases are offered for a download in error.
- Internal: one release search module (`app/releases.py`, `find_releases`) builds the search context for any
  target and ranks the results; the `releases` and `search` tools and the watch loop's swap and rescue all use
  it instead of three copies. `stack.get_episode` replaces a raw Sonarr call.
- Changed: `cleanup_candidates()` no longer says "Each delete needs the code sent to <owner>'s phone",
  which was wrong. Its note now says what is true: deleting a candidate with `delete` needs no code (the
  owner confirms it in a form, or it runs bounded), and `delete_any` follows its mode (a one-time code,
  no code, or disabled when a code is required but there is no alert channel).
- Internal: deletes, undo and the deletion log are one module (`app/deletions.py`: `plan`, `execute`,
  `undo`, `history`); a delete reads the show and its episode files once instead of up to three times.
  The confirm-form decision and bounded-mode caps are `app/confirm.py`, used by `delete` and
  `remove_blocklist`. Every data file (requests, deletions, rating log, watch state) and setup's files are
  written by one atomic writer (`app/jsonstore.py`: fsync, file mode kept, unique temporary name).

- An `episodes` request now means "of this season, exactly these": other episodes of that season that
  are not on disk yet are unmonitored (episodes already on disk keep their monitoring). Before, episodes an
  earlier request had left monitored stayed monitored and were downloaded too.

- Changed: every qBittorrent login (status, watch loop, deletes, `fix`, deep checks) now uses the strict
  check first-run setup already used: success is HTTP 204, or 200 with the body "Ok.". Anything else, such as
  200 "Fails." from older qBittorrent versions, is a failed login with a clear "qBittorrent login refused"
  error. Before, some paths ignored a refused login and failed later with a less helpful error.
- Internal: removed dead code (unused *arr/Prowlarr helpers in the status module, an unused queue-remove
  wrapper and old release/episode pickers), moved the `fix` actions' writes into `stack.py`, and gave
  Sonarr/Radarr/Prowlarr/qBittorrent one shared connection module (`app/clients.py`).
- Internal: `stack.py` is now an adapter (`HttpStack`) behind a module-level swap point; callers are
  unchanged. Tests swap in an in-memory adapter (`tests/fake_stack.py`) and check the state a tool
  leaves instead of patching stack functions one by one.
- Fixed: a `delete` (bounded or confirmed in the form) that failed part-way left no entry in the deletion
  log, so `deleted()` and `undo_delete` could not see files that may already be in the recycle bin. It now
  logs a `[FAILED part-way]` entry with the recorded files and raises a clear error, as `delete_any` does.
- Fixed: requesting a show that was not yet in Sonarr left it unmonitored, so nothing ever downloaded.
  The show was added with Sonarr's monitor option `none` and episodes were monitored after a fixed 2-second
  sleep, before Sonarr had created them. It is now added with `skip`, MediaHub waits (up to ~30 s) for the
  episode rows, sets the show, season and episode monitoring explicitly, and re-reads Sonarr to check the
  monitoring stuck before searching; if it did not, the request fails with a clear message instead of
  silently doing nothing. `undo_delete` re-adds shows the same way.
- `request` and `delete_any` take an optional `episodes` list, used with exactly one season, so part of a
  season (a mid-season "part 2", one missing episode) can be requested or deleted without touching the rest.
  A request monitors and searches only those episodes (`EpisodeSearch`, never a season pack), and the watch
  loop's retries stay on those episodes. A delete removes only those episodes' files, unmonitors them so they
  are not downloaded again, keeps the season monitored, drops a seeding torrent only if every episode it
  holds is being deleted, and refuses a file that also holds an episode being kept. `undo_delete` brings back
  only those episodes. Season-level calls behave as before.

## 0.1.2 — 2026-11-01

- Removed the daily deletion cap on `delete_any` (`DELETE_ANY_PER_DAY`) and bounded `delete`.
  All other guards remain: cleanup-candidate check on `delete`, stated reason and not-playing check
  (plus optional confirmation code via `DELETE_ANY_REQUIRE_CODE`) on `delete_any`, 5/day cap on
  bounded `remove_blocklist`, and the 7-day recycle bin (`undo_delete`).

## 0.1.1 — 2026-11-01

First public release.

### What it is
- One MCP server in front of a home media stack (Plex, Sonarr, Radarr, Prowlarr, FlareSolverr,
  qBittorrent, Bazarr), driven by asking an agent (Claude Code, Codex, Pi, or a chat bot that runs one).
- Install, update and uninstall are playbooks an agent follows: point it at the repo and say
  "install MediaHub" (`AGENTS.md`, `INSTALL.md`, `UPDATE.md`, `UNINSTALL.md`). Every step has bash and
  PowerShell versions; secrets are pasted into files, never into chat.

### Tools and the media skill
- 19 MCP tools: `status`, `problems`, `fix`, `find`, `request`, `releases`, `search`, `grab`, `library`,
  `history`, `taste`, `taste_record`, `set_rating`, `cleanup_candidates`, `delete`, `remove_blocklist`,
  `delete_any`, `deleted`, `undo_delete`. The `media` skill teaches an agent to use them.
- `OWNER_NAME` is templated into the instructions, tool descriptions and messages.
- A taste ledger (`taste.md`) in `TASTE_DIR` or the `mediahub-taste` volume; the server is its only writer.

### Safety
- Everything listens on `127.0.0.1` (Plex also on the LAN); the MCP needs a bearer token.
- Text written by strangers (release names, *arr errors) is fenced in `untrusted`, cleaned, truncated and
  never accepted as a parameter. Actions take server-issued ids, re-checked against live state.
- Deletes: a confirm form in Claude Code; elsewhere a bounded mode (cleanup candidates only, daily caps).
  `delete_any` needs a reason, has its own daily cap and, by default, a one-time code sent through the alert
  channel (`DELETE_ANY_REQUIRE_CODE`). Every delete is kept 7 days and `undo_delete` brings it back.
- Disk guard, requests per hour and grabs per title are capped.

### Watch loop and alerts
- A deterministic loop (every 2 minutes, no LLM) swaps dead torrents, rechecks nearly-done ones and retries
  requests that never grabbed. Optional weekly cleanup and picks prompts.
- `NOTIFIER=none|telegram|webhook` (auto-detected when blank). Telegram is one-way plain text. The webhook
  posts a generic JSON body (`source`, `from`, `id`, `thread`, `sent_at`, `sent_ns`, `kind`, `message`);
  `WEBHOOK_EXTRA_JSON` (stack.env) merges extra fields over it for a relay with its own wire format.
  Alerts never carry stranger-written text.

### Stack and setup
- `MEDIAHUB_STACK=full|core`: the bundled apps, or MediaHub alone in front of apps you already run.
  `MEDIAHUB_VPN=gluetun` runs qBittorrent behind a gluetun VPN. Linux (`mh.sh`) and Windows (`mh.ps1`).
- `python -m app.setup secrets|wire|check`, run as `mh run --rm setup ...`: harvests the apps' API keys,
  generates the MCP token, wires the apps to each other, applies config as code (Bazarr, recycle bin,
  qBittorrent policy, Prowlarr tags). Idempotent, prints key names only, never adds an indexer.
- Installer helpers: `allowed-tools`, `bot-prompt`, `config-diff`, `remap-roots`, `mcp-ping`, `version`;
  `compose/scripts/` has preflight, backup, verify-stack, register-mcp, setkv and sync-runtime-secrets for
  both shells, and `plex-lan` for Windows.
- Remote access (`MCP_ALLOWED_HOSTS`, `docs/connect-remote.md`) is the user's own choice.

### Project
- MIT licence. Continuous integration runs the tests on Linux and Windows and validates the compose files.

## 0.1.0 — 2026-11-01

Internal pre-release; not published.
