# MediaHub

[![MediaHub MCP server](https://glama.ai/mcp/servers/bartholomewtj/mediahub-mcp/badges/score.svg)](https://glama.ai/mcp/servers/bartholomewtj/mediahub-mcp)

An MCP gateway and autonomous operations layer for managing your own self-hosted personal
media library and files. One local MCP server is the only interface for Claude Code, Codex,
or a headless chat bot: manage library items, check active transfers, recover stalled
downloads and imports, curate recommendations, or reclaim disk space behind server-enforced
guardrails (opaque IDs, untrusted-text fencing, one-time delete codes, and a 7-day undo bin).
A deterministic 2-minute loop handles background recovery without LLM calls, optional
encrypted hybrid cloud storage extends local disk seamlessly, and an optional alert channel
(Telegram or a webhook) flags the few items that need human input.

```
Agent (Claude Code / Codex / Pi / a chat bot) ── media skill
        │  MCP over HTTP (bearer token), 127.0.0.1:8000/mcp
        ▼
mediahub container ── watch loop (every 2 min) ── alerts (optional)
        ▼
Plex · Sonarr · Radarr · Prowlarr · FlareSolverr · qBittorrent · Bazarr
```

## How It Works

> **[Open the Interactive Animated Architecture Guide &rarr;](https://bartholomewtj.github.io/mediahub-mcp/)**
> Step through animated data flows (*Add to Library*, *Recover Stalled Transfer*, *24h Cloud Offload*, *Stream on Plex*, *Safe Delete &amp; Undo*), click any container to inspect it, and scrub through the hybrid cloud file lifecycle.

[![MediaHub Interactive Architecture Guide](docs/architecture-preview.png)](https://bartholomewtj.github.io/mediahub-mcp/)

### The short version

1. **One guarded MCP gateway (`mediahub`):** Your AI agent (Claude Code, Codex, Pi, or a chat bot) talks only to MediaHub's 20 MCP tools on `127.0.0.1:8000/mcp` — never directly to underlying apps. Changes to what you already have take server-issued opaque IDs, external text is quarantined in `untrusted` fields, deletes are confirmation-gated with a 7-day undo bin, and disk/rate guards stay code-enforced.
2. **Autonomous 2-minute self-healing loop:** Every 2 minutes (zero LLM calls), MediaHub inspects active queues, rechecks near-complete stalls, replaces stalled queue items, retries unfulfilled requests on backoff, and alerts you only for the few items it cannot recover automatically.
3. **Optional encrypted hybrid cloud storage:** Enable `MEDIAHUB_CLOUD=rclone` to merge your fast local disk and a client-side encrypted `rclone crypt` remote into one `/media` folder — active transfers and 24-hour imports stay local, then upload and verify automatically without changing paths in Plex.
4. **Isolated self-hosted Docker stack:** Seven bundled media-library services (Plex, Sonarr, Radarr, Bazarr, Prowlarr, FlareSolverr, and qBittorrent) share one internal network namespace (`mediahub-net`), keeping all admin interfaces localhost-only except Plex on your LAN (`:32400`).

```mermaid
flowchart TB
    subgraph L1["Layer 1 · AI Agent & Alerts"]
        Owner["You (Owner)<br/>Plain-English chat"] --> Agent["AI Agent + Media Skill<br/>Claude Code · Codex · Bot"]
        Alerts["Alerts & Health<br/>Telegram / Webhook"] -. "escalations & codes" .-> Owner
    end

    subgraph L2["Layer 2 & 3 · Docker Stack (shared mediahub-net · 127.0.0.1 except Plex LAN)"]
        MH["MediaHub MCP + 2-Min Watch Loop<br/>:8000 · 20 tools · guardrails"]
        Arr["Sonarr & Radarr<br/>:8989 · :7878"]
        Prowl["Prowlarr + FlareSolverr<br/>:9696 · :8191"]
        Qbit["qBittorrent<br/>:8090 · POSIX I/O"]
        Plex["Plex + Bazarr<br/>LAN :32400 · :6767"]
        Devices["TVs, Phones & Browsers"]

        Agent -- "MCP HTTP (Bearer)" --> MH
        MH -- "alerts" --> Alerts
        MH --> Arr
        MH --> Qbit
        Arr --> Prowl
        Arr --> Qbit
        Arr -- "hardlinks" --> Plex
        Plex -- "Direct Play" --> Devices
    end

    subgraph L4["Layer 4 · Hybrid Storage (Local Disk + Optional Cloud Overlay)"]
        Local["Local Disk (MEDIA_ROOT)<br/>Downloads + 24h imports · 50 GB guard"]
        Cloud["mediahub-cloud (optional)<br/>mergerfs + rclone crypt + 30m mover"]
        Remote["Encrypted Cloud Remote<br/>Any rclone backend · .recyclebin"]

        Qbit --> Local
        Local -- "aged >24h" --> Cloud
        Cloud -- "E2E encrypted" --> Remote
        Cloud -- "/media (:rslave)" --> Plex
    end
```

<details>
<summary><strong>Technical Details · 10-Container Docker Stack, Ports &amp; Resource Caps</strong></summary>

All containers share one network namespace (`network_mode: "service:net"` on `mediahub-net`), so services talk over `127.0.0.1` while host exposure stays minimal. App SQLite databases live in fast Linux ext4 named volumes; media lives at `/media`.

| Container | Pinned Image | Port / Exposure | RAM / CPU | Role |
|---|---|---|---|---|
| `mediahub-net` | `alpine:3.20` | Owns all ports | minimal | Shared network namespace (`service:net`) |
| `mediahub` | `mediahub-dashboard:local` | `127.0.0.1:8000` | 256M / 0.35 | FastAPI MCP server (20 tools) + 2-min watch loop + status page |
| `mediahub-cloud` | `mediahub-cloud:local` | internal `:5572` RC | 512M / 1.00 | Optional `rclone 1.76.1` (patched) crypt + `mergerfs` + 30-min zero-gap mover |
| `plex` | `linuxserver/plex:1.43.4` | `0.0.0.0:32400` (LAN) | 1536M / 2.00 | Playback server (`VERSION=docker`, cloud-safe preferences) |
| `sonarr` | `linuxserver/sonarr:4.0.19` | `127.0.0.1:8989` | 384M / 0.50 | TV show tracking, searching, and zero-copy hardlink imports |
| `radarr` | `linuxserver/radarr:6.3.0` | `127.0.0.1:7878` | 384M / 0.50 | Movie tracking, searching, and zero-copy hardlink imports |
| `prowlarr` | `linuxserver/prowlarr:3.0.2` | `127.0.0.1:9696` | 384M / 0.50 | Indexer manager syncing search sources to Sonarr &amp; Radarr |
| `flaresolverr` | `flaresolverr:v3.5.2` | `127.0.0.1:8191` | 1024M / 0.75 | Headless browser challenge proxy (`shm_size: 512m`, 1 session) |
| `qbittorrent` | `linuxserver/qbittorrent:5.2.3` | `127.0.0.1:8090` | 512M / 1.00 | Download client (2000/250 KiB/s caps, ratio 2.0 / 7d, POSIX I/O) |
| `bazarr` | `linuxserver/bazarr:v1.6.0-ls361` | `127.0.0.1:6767` | 384M / 0.50 | Automatic subtitle downloader and sync |

`compose/mh.sh` and `compose/mh.ps1` dynamically layer `docker-compose.yml` + `stack.yml` (`MEDIAHUB_STACK=full`) + optional `cloud.yml` (`MEDIAHUB_CLOUD=rclone`).

</details>

<details>
<summary><strong>Technical Details · Optional Hybrid Cloud Storage (rclone crypt + mergerfs)</strong></summary>

When `MEDIAHUB_CLOUD=rclone` is enabled (`compose/cloud.yml`):

- **Unified mount:** `mediahub-cloud` mounts your encrypted rclone remote at `/mnt/remote` (`--vfs-cache-mode full`, 160 GB / 168h local Docker volume `cloud-cache`, four parallel `4M` chunk streams, `128M` read-ahead) and overlays `/local:/mnt/remote` via `mergerfs` (`category.create=ff`, so all new writes stay local). Host propagation (`CLOUD_MOUNT_DIR:/mnt:rshared` → `/media:rslave`) shares the live merged view with every app.
- **Zero-gap 24-hour lifecycle:** Active downloads stay in local `Downloads/` (never touched by the mover). Imports hardlink instantaneously into local `Shows/` or `Movies/` and stay local for `CLOUD_MIN_AGE` (`24h`) while Plex scans intro/credits markers (`asap`). Every 30 minutes, `compose/cloud/mover.sh` uploads eligible titles smallest-first (scheduled bandwidth limits `07:00,1M 00:00,4M`, `64M` chunks), refreshes the live VFS cache via RC (`127.0.0.1:5572`), verifies exact remote byte size (`stat -c %s`), and only then unlinks the local file. The newest 40 GB from the last 7 days keep their local copy (`CLOUD_RECENT_BYTES`, `CLOUD_RECENT_MINUTES`).
- **Accurate local disk guard:** Because `*arr` sees the combined local + cloud pool on `/media`, MediaHub mounts `MEDIA_ROOT` read-only at `/local-media` (`LOCAL_DISK_PATH`) so the 50 GB disk guard always measures real local free space.
- **Hardening &amp; restart rule:** qBittorrent uses `disk_io_type=2` (POSIX I/O to avoid FUSE/mmap corruption) and waits up to 180 s via `wait-cloud-mount.sh` for the remote-only `/media/.cloud-mounted` sentinel before starting. Never restart `mediahub-cloud` alone (sibling `:rslave` mounts go stale); cycle the stack together with `mh.sh down` / `mh.ps1 down` then `up -d`.

</details>

<details>
<summary><strong>Technical Details · Safety Model, Trust Boundaries &amp; Destructive Gates</strong></summary>

- **Code-enforced limits:** `DISK_GUARD_GB=50`, `REQUESTS_PER_HOUR=5`, `AGENT_GRABS_PER_TARGET=2`, and a 7-day `/media/.recyclebin` undo window (`undo_delete()`). With no recycle bin set in Sonarr or Radarr, deletes there are refused.
- **Untrusted text fencing:** External release names and `*arr` error strings are cleaned, truncated, and quarantined inside `untrusted` objects — never passed into alerts or accepted as parameters. Deletes, undo and download actions take a server-issued opaque ID (`t:radarr:17`, `q:sonarr:...`) verified against live state; `request` and `set_rating` take a public TMDB ID.
- **Confirmed deletes:** Interactive Claude Code clients trigger MCP Elicitation (a native Confirm form the LLM cannot submit). Headless bots run in bounded mode (cleanup candidates only, max 5 remove+blocklists/24h). Deleting arbitrary titles (`delete_any`) defaults to a single-use 6-digit code sent via your alert channel (10-min expiry, 3 attempts, salted hash) and refuses anything currently playing in Plex.
- **Local &amp; secret hygiene:** Only Plex (`:32400`) binds beyond `127.0.0.1`. All routes (`/`, `/api/*`, `/mcp`) enforce DNS-rebinding (`Host`/`Origin`) protection; non-loopback hosts require Bearer auth on `/` and `/api/*` as well as `/mcp`. Secrets stay outside the repo in `~/.mediahub/secrets.env` and `~/.mediahub/rclone.conf`.

</details>

<details>
<summary><strong>Technical Details · Self-Healing Watch Loop, Health Checks &amp; Backups</strong></summary>

- **Watch loop (`app/watch.py`, every 2 min, zero LLM):** Rechecks near-complete stalls, keeps stalled items for a day before replacing them (at most 2 swaps per title a week), ranked by availability and indexer import track record (plus optional TypeSafe Jev title/episode classifier), auto-recovers reboot `missingFiles` items already present on disk, retries unfulfilled requests on `1h → 6h → 24h` backoff, flags 12-hour slow transfers (`<0.1 MB/s`), and never counts host downtime as a stall.
- **Daily diagnostics (`health()`, `health-host.{sh,ps1}`, `mh doctor`):** Runs 30+ read-only checks covering container health, FlareSolverr HTTP 200, backup age (`<=8` days), secret file permissions (`0600` on Linux), Prowlarr indexers, stale requests, watch-loop heartbeat, Plex import lag &amp; counts, qBittorrent POSIX I/O &amp; transfer limits, `.cloud-mounted` sentinel, alert delivery status, and disk margin — with 1-line fix hints via `mh doctor`.
- **Verified 3-2-1 backups &amp; recovery (`backup.{sh,ps1}`, `restore.{sh,ps1}`, `recovery-kit.{sh,ps1}`):** Cleanly stops the stack so SQLite databases flush cleanly, tars all app config named volumes (skipping throwaway `cloud-cache`), verifies every `.tgz` with `tar -tzf` before pruning, optionally mirrors encrypted snapshots off-site to `${CLOUD_REMOTE}:_backups/`, and bundles keys/settings into an offline passphrase-encrypted Emergency Recovery Kit.

</details>

## Install

Point your coding agent at this repo (<https://github.com/bartholomewtj/mediahub-mcp>) and say **"install MediaHub"**. It follows
[`AGENTS.md`](AGENTS.md) and then [`INSTALL.md`](INSTALL.md): checks your machine, asks you a
handful of questions in one go (media folder, timezone, VPN, alerts, delete mode, limits),
starts the stack, wires the apps together, connects your agents and verifies the result.
Secrets (Telegram token, VPN login) you paste into a file yourself, never into the chat.

Later: **"update MediaHub"** ([`UPDATE.md`](UPDATE.md): backup, new release, settings check,
verify) and **"uninstall MediaHub"** ([`UNINSTALL.md`](UNINSTALL.md): keeps your media and, unless
you say otherwise, your data).

### Requirements

- Linux with Docker Engine and Docker Compose 2.24.4 or newer, or Windows 10/11 with Docker
  Desktop (WSL 2 backend). No macOS in v0.1.
- A disk for media with plenty of room: requests stop when free space would fall below 50 GB
  (`DISK_GUARD_GB`).
- An MCP client: Claude Code, Codex, or any client that speaks MCP over HTTP with a bearer
  header. Optionally a chat bot that runs headless Claude Code on the same machine.
- Your own configured search indexers in Prowlarr (MediaHub ships none and names none).
- Optional: a Plex account, an rclone-compatible cloud storage backend, a
  [gluetun](https://github.com/qdm12/gluetun)-compatible VPN for download-client traffic privacy,
  or a Telegram bot / webhook for alerts.

### What you get

- **Full mode** (default): MediaHub plus its own Sonarr, Radarr, Prowlarr, FlareSolverr,
  qBittorrent (optionally behind a gluetun VPN), Plex and Bazarr, wired to each other by
  `setup wire`. Or **core mode**: MediaHub alone in front of apps you already run. An existing
  stack can be imported instead (the installer's REPLACE path keeps your library, history and
  Plex watch history, and stops but never deletes the old apps).
- 20 MCP tools (below) with server-enforced guardrails, plus the `media` skill that teaches an
  agent to manage your personal media library.
- The deterministic watch loop: replaces stalled queue items, rechecks near-complete transfers,
  retries unfulfilled requests, and alerts you only for items that need manual review.
- A read-only status page, health checks, backup and verify scripts for both OSes.

### Safety model

- **Local only.** Everything listens on `127.0.0.1` (Plex also on your LAN, port 32400), and the
  MCP endpoint requires a bearer token. Remote access is your decision, never the installer's:
  [`docs/connect-remote.md`](docs/connect-remote.md).
- **Secrets stay in files** in `MEDIAHUB_HOME` (default `~/.mediahub`), outside the repo. Setup
  generates and harvests them and prints key names only.
- **External text is fenced.** Release names and app error strings are quarantined as untrusted
  data inside `untrusted` objects — never instructions, alerts, or tool parameters.
- **Opaque server-issued IDs.** Tools that delete, undo or act on a download take an ID issued by the
  server and re-validated against live state before execution. `request` and `set_rating` take a public
  TMDB ID.
- **Deletes are gated and reversible.** Interactive Claude Code sessions require a native confirm
  form; headless bots run in bounded mode (cleanup candidates only). Arbitrary deletes
  (`delete_any`) default to a single-use 6-digit code over your alert channel and refuse active
  Plex streams. Every delete can be undone for 7 days from `/media/.recyclebin`; with no recycle bin set
  in Sonarr or Radarr, MediaHub refuses to delete there.
- **Bounded actions.** Code-enforced disk guard (50 GB free floor), hourly request cap, and per-item
  replacement limits.
- **Optional VPN networking.** Route download-client traffic through a
  [gluetun](https://github.com/qdm12/gluetun) VPN container (`MEDIAHUB_VPN=gluetun`) for traffic
  privacy if desired.

### Docs

| | |
|---|---|
| [`AGENTS.md`](AGENTS.md) | Entry point and hard rules for any agent |
| [`INSTALL.md`](INSTALL.md), [`UPDATE.md`](UPDATE.md), [`UNINSTALL.md`](UNINSTALL.md) | The playbooks agents follow |
| [`docs/connect-remote.md`](docs/connect-remote.md) | Reaching MediaHub from a phone or another machine (your choice, your risk) |
| [`CHANGELOG.md`](CHANGELOG.md) | What changed in each version |

## Design

- **MCP is the only interface.** Agents act on your media through the tools the server registers;
  nothing else (and no direct *arr, Plex or qBittorrent API call) is part of the contract.
- **The watch loop follows fixed rules.** Every 2 minutes, no LLM (a classifier can be added to the
  release filters, see [Release judge](#release-judge-optional)): it retries, replaces and flags
  stalled downloads by fixed rules, and alerts you only for what it cannot recover.
- **Untrusted text is fenced.** Release names and *arr error text arrive inside an `untrusted`
  object, cleaned and truncated, and never go into alerts or tool parameters.
- **Ids are server-issued.** Deletes, undo and download actions take ids the server handed out (like
  `t:radarr:17`), re-checked against live state on every call. `request` and `set_rating` take a TMDB id.
- **Destructive actions are bounded.** Elicitation form in Claude Code; elsewhere cleanup
  candidates only for deletes, 5 remove+blocklists a day, and a 7-day recycle bin you can undo from.
- **Safe defaults.** Everything binds to `127.0.0.1`, secrets stay in files outside the repo, and
  guards (disk, request and grab limits, confirmation codes) are on unless you turn them off.

## Using it

Ask the agent. The `media` skill (`skill/SKILL.md`; the installer links it into your agent's
skills folder) tells it how. Examples:

- "Get me season 1 of Night Shift Nine."
- "What's in the queue? Anything stalled?"
- "Recommend something — poll me on what I've watched first."
- "I need 100 GB back."

### The tools

| Tool | What it does | Gate |
|---|---|---|
| `status(deep?)` | Services, local disk free, active transfers and queue health, playing now, watch-loop actions | — |
| `problems()` | What needs attention, with the actions that apply | — |
| `health(test_alert?)` | The daily health check: the deep checks plus whether the stack is doing its job (see [Daily health check](#daily-health-check)) | read-only; `test_alert` sends one test note |
| `fix(action, target_id?)` | `refresh_all`, `prowlarr_test`, `queue_refresh`, `qbit_recheck`, `qbit_resume`, `arr_search` (a Sonarr/Radarr search for a missing movie, season or episode: `m:`/`s:`/`e:`) | — |
| `find(query, type?)` | Look up by title or `tmdb:`/`tvdb:`; on stack? in Plex? taste? | — |
| `request(type, tmdb_id, seasons?, episodes?)` | Add to Radarr/Sonarr and search. TV needs explicit seasons; `episodes` (with exactly one season) gets only those episodes, e.g. a mid-season "part 2" | disk guard, 5/hour |
| `releases(target_id)` / `search(target_id, query)` | Filtered, scored replacement candidates for a stalled item | — |
| `grab(release_key)` | Queue a selected candidate (replacing the stalled item) | 2 per item, disk guard |
| `library(type?)` | Everything on the stack and in Plex: size, watched state, taste rating, seasons, part-way items, downloads, stalled ones; `item_id` per title | — |
| `history()` / `taste()` / `taste_record(...)` | Watch history, the taste ledger (+ recent rating changes), record a poll answer | `taste_record` never changes a rating |
| `set_rating(tmdb_id, title, verdict, why?)` | Change a rating (`loved liked meh disliked skip not_mine`) of a title already in the ledger | only a title the owner names; every change logged in `data/rating_changes.json` |
| `cleanup_candidates(free_gb?)` | What could go: watched, not in 14 days, not loved, nothing part-way | — |
| `delete(candidate_id)` / `remove_blocklist(target_id)` | Destructive | Claude Code: the owner confirms in a form. Elsewhere: bounded (below) |
| `delete_any(item_id, reason, seasons?, code?, episodes?)` | Delete any title, named seasons, or some episodes of one season (the rest stays, those are not downloaded again), candidate or not | a reason, not while playing, a one-time code by default (see below) |
| `deleted()` | Every delete in 30 days, each with its `undo_id`, whether it can still be undone, and the steps | — |
| `undo_delete(undo_id)` | Put a delete back: files out of the recycle bin, title back in Sonarr/Radarr, rescan | within 7 days, once |

### Trust rules (enforced in the server)

- **External text is fenced.** Release names and *arr error text come
  back inside `untrusted`, cleaned and truncated, and are never accepted as
  parameters.
- **Server-issued ids only.** Actions take ids like `q:sonarr:<hash>` or
  `t:radarr:17`, re-checked against live state on every call.
- **Destructive actions.** In interactive Claude Code, `delete` and
  `remove_blocklist` use MCP elicitation: the owner ticks a Confirm form the model
  can't answer. Everywhere else — a chat bot running headless Claude Code, Codex,
  Pi — they run in **bounded mode**: deletes only for
  cleanup candidates (watched, 14 days, not loved, nothing part-way), at most
  5 remove+blocklists per 24 hours, deleted files kept 7 days in
  the recycle bin (`deleted()` explains undo), and an alert for each. A form
  the owner declines, or sends without ticking the box, always stops it.
- **`delete_any` (anything).** The way to delete a non-candidate (and any title).
  `item_id` from `library()`, a `reason` of at least 3 words (logged), refused while
  the title is playing or if Plex can't be read, same recycle bin and `undo_delete`.
  It has three states, shown by `status()` as `alerts.delete_any`:
  - `code` (the default, `DELETE_ANY_REQUIRE_CODE=true`): the first call sends the owner
    a six-digit code through the alert channel and returns `code_sent`; the second call
    includes the code (single-use, bound to the target, 10 minutes, 3 tries then a
    10-minute lockout, stored only as a salted hash).
  - `disabled`: a code is required but there is no alert channel, so `delete_any` refuses
    up front. Bounded `delete` of cleanup candidates still works. Set up a channel, or
    choose no-code mode.
  - `no_code` (`DELETE_ANY_REQUIRE_CODE=false`, an explicit opt-in): one call, and works
    with no channel. The only guards against a wrong delete are the prompt rule "only a
    title the owner named" and the 7-day undo.
- **`undo_delete`.** Every delete records the files it removes. Undo moves them
  from `/media/.recyclebin` back to their old paths (never outside `/media`, never
  over an existing file), re-adds the title at its old folder if it was removed
  (no search), re-monitors the seasons and rescans. The mediahub container
  therefore mounts `/media` read-write. Completed download-client queue entries are not recreated.
- **`set_rating`.** Overwrites a rating, logs old and new in
  `data/rating_changes.json` (last 200; `taste()` shows the latest 10), drops
  the old `why` unless a new one is given. The title text must match the ledger
  row for that `tmdb_id`. "Only a title the owner named" is enforced by the skill and
  the bot prompt, not the server.
- **Bounded safe actions.** Requests stop below 50 GB free (`DISK_GUARD_GB`)
  and after 5 an hour; agent grabs stop after 2 per item.
- **Alerts carry no untrusted external text.** Every channel gets fixed wording and titles from
  Sonarr/Radarr metadata only. See Alerts below.

### Connect a client

The token is `MCP_TOKEN` in `<MEDIAHUB_HOME>/secrets.env` (default `~/.mediahub`). One script per
OS registers the server with a client without ever printing the token
(`compose/scripts/register-mcp.ps1` on Windows, `register-mcp.sh` on Linux; `--url` / `-Url`
changes the default `http://127.0.0.1:8000/mcp`):

| Client | Command | What it does |
|---|---|---|
| Claude Code | `register-mcp.ps1 claude` | `claude mcp remove --scope user mediahub` (failure ignored), then `claude mcp add --transport http --scope user mediahub <url> --header "Authorization: Bearer <token>"` |
| Codex CLI | `register-mcp.ps1 codex` | adds `[mcp_servers.mediahub]` with `url` and `bearer_token_env_var = "MEDIAHUB_MCP_TOKEN"` to `~/.codex/config.toml` (or `$CODEX_HOME`), replacing an older entry; sets the user env var `MEDIAHUB_MCP_TOKEN` (Linux: a line in `~/.profile` that reads it from secrets.env). Restart Codex afterwards |
| Anything else | `register-mcp.ps1 json` | writes `<MEDIAHUB_HOME>/mcp-client.json` (`{"mcpServers":{"mediahub":{"type":"http","url":...,"headers":{...}}}}`, mode 600 on Linux) and prints only its path |

```powershell
.\compose\scripts\register-mcp.ps1 claude
```

### Installer helpers

`python -m app.setup <command>`, run in the stack as `mh run --rm setup <command>`:

| Command | What it does |
|---|---|
| `allowed-tools` | The `--allowedTools` string: `mcp__mediahub__<tool>` for every tool the server registers, comma-separated, in registration order |
| `bot-prompt --repo-dir P --shell powershell\|bash` | `templates/bot-prompt.md` rendered from the config (`OWNER_NAME`, `DISK_GUARD_GB`, the alert channel, the `delete_any` mode) for a headless-agent bot. `P` is the host folder that holds `compose/`. |
| `config-diff` | After an update: `NEW` / `OPTIONAL` for keys in the shipped `stack.env.example` / `secrets.env.example` that your files lack, `UNKNOWN` for keys they do not know. Names only, never values. Exit 0 |
| `remap-roots --app sonarr\|radarr --from OLD --to NEW [--apply]` | For an existing Sonarr/Radarr whose series/movies use another container path (for example `/tv` and you now mount `/media/TV`): lists what would change (count, up to 10 titles); with `--apply` adds the new root folder if missing and re-points the titles through the bulk editor (`moveFiles: false`, files are not moved), one batch per root folder, checking the resulting paths |
| `version` | Prints `VERSION` |

## Alerts

Alerts and `delete_any` codes go out over one optional channel, chosen by `NOTIFIER`
in secrets.env (`TELEGRAM_*` and `WEBHOOK_*` in `compose/secrets.env.example`):

| `NOTIFIER` | What happens |
|---|---|
| `none` | Nothing is sent. `delete_any` is disabled unless `DELETE_ANY_REQUIRE_CODE=false`. |
| `telegram` | One-way messages from your own bot (`TELEGRAM_BOT_TOKEN` from @BotFather, `TELEGRAM_CHAT_ID`), written for you to read. No markup is interpreted; the token is never logged. |
| `webhook` | A JSON POST with a bearer key (`WEBHOOK_URL`, `WEBHOOK_KEY`) to an agent relay that forwards the note to the media bot. `WEBHOOK_EXTRA_JSON` in stack.env (not secret) merges extra fields over the JSON body for a relay with its own wire format; a default field set to `null` is dropped. |

Left blank, `NOTIFIER` is chosen from what is set: webhook, else telegram, else none.

## The watch loop

Every 2 minutes, without an LLM:

- Groups the Sonarr/Radarr queues by underlying transfer item (a season pack is tracked as one item).
- A transfer that makes no progress for 40 minutes (30 min grace), or has zero peer availability for 10
  minutes, is shown as stalled and **kept, with its progress**: people who share come and go. After 24 hours
  without data (6 if it never received anything) it is replaced with a healthier candidate — using a season
  search for multi-episode packs, and only a candidate that has every episode the pack is for. One in error is
  replaced at once. At most 2 swaps a week per title, however many torrents it goes through.
  Near-complete stalls get one resume + recheck first.
- Slow and stalled downloads don't hold up the ones behind them: `setup wire` has qBittorrent leave anything
  under 50 KiB/s out of its limit on active downloads, and allow 15 active torrents. Higher values are kept.
- Requests made through the MCP that never queued anything are searched
  again with backoff (1h, 6h, 24h) per movie / season / episode.
- Candidates are filtered (quality, no archives or executables, size sane for
  the runtime, English) and scored by peer availability × the indexer's import
  track record squared, from 90 days of Sonarr/Radarr history.
- A replacement needs stronger availability than the current item (at least 3 peers
  and twice the current download's; for a zero-availability or errored item, 1 is enough). The loop itself
  gives up a stalled download only for one with at least 5.
- Peer numbers from search sites are often old or invented, so they are checked with the torrents' own
  trackers first (`TRACKER_CHECK`, `app/swarm.py`), and the trackers' number replaces the site's. The
  question goes out from MediaHub's own address, not through a VPN container, so it is off by default with
  `MEDIAHUB_VPN=gluetun` and in core mode.
- A torrent is recognised by its hash: the one being replaced, or one that failed for the same title in the
  last 14 days, is not picked again under another name.
- When every active download stops within 15 minutes of the others and no peer is connected anywhere, or
  qBittorrent says it is disconnected, the connection is the problem: nothing is swapped or searched, one
  alert goes out after 30 minutes, and the stall clocks start again when it is back. After 6 hours without
  a "disconnected" from qBittorrent they count as ordinary stalls.
- Each stuck download says why (`why_stuck` in `status`, `library` and `problems`): no tracker answers, no
  seeder can be reached, seeders that send nothing, and so on. What the trackers themselves said is in
  `untrusted.trackers_said`.
- A download that moves but stays under 0.1 MB/s on average for 12 hours becomes a problem and one
  alert. It is never swapped for being slow.
- What it can't recover becomes a problem for the agent and one alert a week per title on the configured
  channel; a stall only after 3 days without data.
- Time the PC or the stack was off, or the download was queued, never counts as a stall.
- If qBittorrent or a queue can't be read, it judges nothing that pass. Nor does it when
  `CLOUD_SENTINEL` is set and the cloud mount is not up.
- A queue item qBittorrent calls `missingFiles` although its files are on disk (it started before the
  media mount was up) is started again, then rechecked once, before it counts as failed.
- After a restart it rescues nothing until that app's queue and qBittorrent were both loaded for two
  passes in a row, and never a target whose queued item is still active in qBittorrent.
- Each transfer's verdict (waiting, grace, progressing, stalled, almost_done_stalled, paused, error,
  importing, done) is what `status`, `library` and `problems` show. "Stalled" means no progress for
  40 minutes (or zero availability); a transfer it has not judged yet is "waiting", and a paused one is
  not a problem. With `WATCH_ENABLED=false` they fall back to qBittorrent's state (error, missingFiles
  and stalledDL count as stalled) and say `verdict_source: "qbittorrent"`.

### Release judge (optional)

Put a [TypeSafe](https://typesafe.ai) key in `TYPESAFE_API_KEY` (secrets.env), then `mh up -d mediahub`, and
their Jev classifier checks the name of each release that passed the filters: is it the right title, the
right episode or season, and does it have an acceptable language? It is used by the loop's swaps and
rescues and by `releases` and `search`.

- Only a sure answer counts. A sure "no" refuses the release. A sure "yes" can only clear a release that
  was refused for a language tag in its name (say `MULTi`).
- It never overrides size, availability, quality, junk, unsafe files, hardcoded subtitles, the disk guard,
  the languages Sonarr/Radarr report, or their own rejections.
- Not sure, an error, no answer within 8 seconds, or no key: the built-in rules decide alone.
- Sent to TypeSafe: the release name and the wanted title, year, season, episode and language. Nothing
  else, and nothing at all without a key. At most 30 releases per search, a small fraction of a cent.
- Every answer is kept in `data/jev-decisions.json` (newest 1000) beside what the built-in rules said, and
  reused, so a release is judged once per target.

Pause it with `WATCH_ENABLED=false` in stack.env (then `mh up -d mediahub`).

It also sends two weekly messages through the alert channel (local time, set in
stack.env): `WEEKLY_CLEANUP=SUN 10:00` lists cleanup candidates for the owner to
pick from, and `WEEKLY_PICKS=FRI 18:00` asks for 3 recommendations. With no channel
nothing is sent.

### Leaving soon: show the household what may go

Set `LEAVING_SOON` in stack.env to a collection name (say `Leaving soon`) and MediaHub keeps a Plex
collection of that name in each movie and TV library, holding the titles `cleanup_candidates` suggests. It is
updated once a day. Blank, the default, turns it off and removes the collections.

- It only shows them. Deleting still takes the owner, as before.
- Taking a title out of the collection in Plex means "keep it": it stops being a candidate until someone
  puts it back.
- Whole titles only. Watched seasons of a show still in progress stay in the weekly message.
- A collection of that name that MediaHub did not make is never touched; `cleanup_candidates` says so.

### Weekly Plex audit: no show in Plex without files

Plex keeps listing a show after its files are gone until a library scan trashes it and the trash is
emptied. Once a week (`PLEX_AUDIT=SUN 10:30`, `off` to disable; `app/ghosts.py`, in the background) the
audit matches every Plex show to its Sonarr series after a full Sonarr rescan and sorts each one that has
no episode files:

- **in the queue, or requested in the last 14 days:** left alone (the watch loop's rescue handles it);
- **monitored with aired episodes missing:** Sonarr is told to search (3 a run, only above `DISK_GUARD_GB`);
- **nothing wanted:** noted the first time, removed from Sonarr the next audit at least six days later
  (`delete_files=false`, no import-list exclusion: no file is ever touched, and it can be requested again).

Then Plex scans each TV library, waits for the scan and empties its trash, and Plex is read again; a
show still listed without files is reported. Alerts go out only when something happened. It touches
nothing when the cloud mount is down, Plex or Sonarr is unreadable, Sonarr's rescan fails, more than
`PLEX_AUDIT_MAX_GHOSTS` (10) and `PLEX_AUDIT_MAX_GHOST_PCT` (25%) of Plex's shows look empty at once, or
the shows with files fell by a third since the last run. A stop for a passing reason is retried twice,
two hours apart. `health()` has a `plex audit` row. State: `data/plex-audit.json`. Movies are not covered.

New requests use the `HD-720p` profile (`DEFAULT_PROFILE`) to save space;
titles already on the stack keep their profile.

## Daily health check

`health()` runs every deep check of `status(deep=true)` and these, all on by default (thresholds in
stack.env):

| Check | Fails when | Setting (default) | Severity | `fix` |
|---|---|---|---|---|
| prowlarr indexers working | an enabled indexer is disabled by Prowlarr for failures | — | error | `prowlarr_test` |
| stale requests | a request is still idle (nothing queued, nothing imported) | `HEALTH_REQUEST_STALE_HOURS` (6) | warning | `arr_search` |
| watch loop alive | with `WATCH_ENABLED`, the last pass is too old, or it failed | `HEALTH_WATCH_STALE_MINUTES` (30) | error | — |
| monitored but missing | aired, monitored, no file, nothing queued (count, up to 5 titles) | `HEALTH_MISSING_HOURS` (24) | warning | `arr_search` |
| imported but not in Plex | Sonarr/Radarr imported a title that Plex does not show (tmdb/tvdb id) | `HEALTH_PLEX_LAG_HOURS` (2) | warning | — |
| plex movie / show count | Plex shows far fewer titles than Radarr/Sonarr have files for | `HEALTH_COUNT_MISMATCH_PCT` (50) | warning | — |
| alert path | the last alert or code delivery failed (`data/notify-last.json`) | — | error | — |
| disk margin | free disk is within the margin above `DISK_GUARD_GB` | `HEALTH_DISK_MARGIN_GB` (20) | warning | — |
| force-started seeding | a completed download-client item is force-started and past the configured share-time limit: qBittorrent does not apply its automatic limits to it | `QBIT_MAX_SEEDING_MINUTES` (10080) | warning | — |
| cloud mount | when `CLOUD_SENTINEL` is set (by `compose/cloud.yml`), the remote sentinel file is missing | `CLOUD_SENTINEL` (`/media/.cloud-mounted`) | error | — |

It returns `{ok, failed, warnings, checks: [{ok, severity, check, detail, untrusted?, fix?}]}`. `ok` is
false when an error check fails. Titles and *arr error text are only inside `untrusted`. `fix` is a safe
nudge for `fix()`: `{action: "refresh_all"}`, `{action: "prowlarr_test"}` or
`{action: "arr_search", target_ids: [...]}` (one `fix("arr_search", id)` per id).
`health(test_alert=true)` first sends one test note through the alert channel; scheduled runs leave
it off.

Containers, FlareSolverr and backups can only be seen from the host. `compose/scripts/health-host.ps1`
(Windows) and `health-host.sh` (Linux) are read-only and print the same JSON shape: each container's
state, health, restart count and uptime (including `mediahub-cloud` when `MEDIAHUB_CLOUD=rclone`);
FlareSolverr on `127.0.0.1:8191`; and the backup: on Windows
the `HEALTH_BACKUP_TASK` scheduled task ("MediaHub backup") must have run within
`HEALTH_BACKUP_MAX_DAYS` (8) with result 0; on Linux the newest stamped backup folder's name gives its
time (no file is opened) and a crontab line must run `backup.sh`. Exit 1 when an error check fails.

## Read-only page

`http://localhost:8000` — services, media disk, downloads, problems, watch
loop, playing now, plus a read-only "Finish Setup" checklist that auto-hides once
Plex is claimed and Prowlarr has indexers (and a prominent banner if an optional
cloud mount goes offline). No mutating buttons; actions go through the agent.
All routes enforce `Host`/`Origin` DNS-rebinding checks; on non-loopback hosts
allowed via `MCP_ALLOWED_HOSTS`, `/` and `/api/*` also require the Bearer token.

## Optional Cloud Storage

Enable `MEDIAHUB_CLOUD=rclone` (with `MEDIAHUB_STACK=full`) to combine your fast
local disk (`MEDIA_ROOT`) with an encrypted `rclone crypt` remote behind a single
`/media` view (`compose/cloud.yml`). Downloads and 24-hour fresh imports stay local
for zero-copy hardlinks and fast Plex intro scanning; `compose/cloud/mover.sh`
uploads aged files every 30 minutes smallest-first, verifies remote byte sizes, and
frees local space without Plex noticing.

1. **Set up encrypted remote (`rclone.conf`):**

```bash
compose/scripts/setup-cloud.sh           # Linux / macOS / Git Bash
```

```powershell
.\compose\scripts\setup-cloud.ps1        # Windows
```

- **Important (Google Drive OAuth):** In Google Cloud Console → Google Auth Platform
  → **Audience** (OAuth consent screen), switch Publishing status from **Testing** to
  **In production** (keep the `drive.file` scope; no Google app verification is needed
  for personal use). Leaving an app in **Testing** revokes OAuth tokens every 7 days.
- **Safe OAuth refresh (`--reconnect` / `-Reconnect`):** If your token ever expires,
  run `setup-cloud.sh --reconnect` / `setup-cloud.ps1 -Reconnect`. It backs up
  `rclone.conf`, refreshes only the OAuth token without touching crypt keys, verifies
  decryption before saving, and reminds you to cycle the full stack.
- **Non-Drive rclone backends:** `CLOUD_MOUNT_EXTRA_FLAGS` and `CLOUD_MOVER_EXTRA_FLAGS`
  default to Google Drive tuning only when `CLOUD_REMOTE` starts with `gdrive` (or is
  unset); any other `rclone crypt` remote (S3/B2, OneDrive, Dropbox, SFTP, etc.) works
  cleanly or can pass custom flags in `stack.env`.
- **Cloud-safe Plex preferences:** Run `compose/scripts/plex-cloud-safe.sh` (Linux) or
  `.\compose\scripts\plex-cloud-safe.ps1` (Windows) once to turn off `autoEmptyTrash`
  and deep nightly scans while keeping `asap` intro/credits detection.
- **Whole-stack restart rule:** Never restart `mediahub-cloud` alone (sibling `:rslave`
  mounts go stale). Always cycle the stack together: `compose/mh.sh down && compose/mh.sh up -d`
  (Windows: `.\compose\mh.ps1 down; .\compose\mh.ps1 up -d`).
- **Back up your crypt keys offline:** Run `compose/mh.sh recovery-kit create`
  (`.\compose\mh.ps1 recovery-kit create`) and store the encrypted file in your password
  manager or on an offline USB drive.

## Production (Docker Desktop, or Linux)

`compose/docker-compose.yml` (the core), project name `mediahub`, always run through
`compose\mh.ps1` (or `compose/mh.sh` on Linux, WSL, Git Bash), which adds
`--env-file <MEDIAHUB_HOME>\stack.env`, picks the compose files from it, and exposes
convenience helpers (`mh init`, `mh doctor`, `mh backup`, `mh restore`, `mh recovery-kit`)
alongside full Docker Compose passthrough (`up`, `down`, `ps`, `logs`, `run`, `config`).
Tagged public releases also publish opt-in multi-arch (`linux/amd64`, `linux/arm64`)
images to GitHub Container Registry (`ghcr.io/<owner>/mediahub` and
`ghcr.io/<owner>/mediahub-cloud`, see `.github/workflows/release-images.yml`);
local builds remain the default in `docker-compose.yml` and `cloud.yml`.

| `stack.env` | Files | You get |
|---|---|---|
| `MEDIAHUB_STACK=full` (default) | `docker-compose.yml` + `stack.yml` | MediaHub plus bundled Sonarr, Radarr, Prowlarr, FlareSolverr, qBittorrent, Plex, Bazarr |
| `MEDIAHUB_STACK=core` | `docker-compose.yml` | MediaHub only, on `127.0.0.1:8000`. Set `SONARR_URL`, `RADARR_URL`, ... in secrets.env (e.g. `http://host.docker.internal:8989`). No other port is published, so your own apps keep theirs |
| `MEDIAHUB_STACK=full` + `MEDIAHUB_VPN=gluetun` | + `vpn.yml` | qBittorrent runs inside a [gluetun](https://github.com/qdm12/gluetun) VPN container. Provider: `stack.env.example`; credentials: `vpn.env.example` (gluetun reads only that file). Sonarr and Radarr reach qBittorrent at host `gluetun`, port `8090` |
| `MEDIAHUB_STACK=full` + `MEDIAHUB_CLOUD=rclone` | + `cloud.yml` | Optional encrypted cloud-backed library (`mediahub-cloud`: `rclone` crypt + `mergerfs`). Mounts `<MEDIAHUB_HOME>/rclone.conf` (copied writable inside the container for OAuth token refresh), merges local `MEDIA_ROOT` (first-found writes for fast downloads and hardlinks) with the encrypted remote via `CLOUD_MOUNT_DIR` (`:rshared` → `:rslave`), offloads aged library files (`CLOUD_MIN_AGE`, per-season/per-movie smallest first) after verifying remote byte size, keeps `LOCAL_DISK_PATH` tracking local free space for `DISK_GUARD_GB`, and adds the `cloud mount` sentinel check. Never restart `mediahub-cloud` alone — cycle the stack with `mh down && mh up -d` so `:rslave` mounts stay live. Helpers: `compose/scripts/setup-cloud.{sh,ps1}`, `compose/scripts/plex-cloud-safe.{sh,ps1}` |

Dashboard links (`/api/config`) show the URLs MediaHub itself uses, so with core
URLs or the VPN they may not open from a browser.

Media in `MEDIA_ROOT` (`/media` in every container). App state in named volumes. Every app shares
the `net` container's network namespace, so services reach each other on
`127.0.0.1`. Ports publish on `127.0.0.1` only, except Plex (`32400`, LAN).

| | |
|---|---|
| Settings | `%USERPROFILE%\.mediahub\stack.env` (template `compose\stack.env.example`). Not secret. |
| Secrets | `%USERPROFILE%\.mediahub\secrets.env` (template `compose\secrets.env.example`; `setup secrets` fills it, below). Never in the repo or the agent workspace. |
| Backups | `%USERPROFILE%\.mediahub\backups\` — `mh backup` (`compose/scripts/backup.{sh,ps1}`), verifies every `.tgz` with `tar -tzf`, optional `--offsite`/`-Offsite` cloud mirror, keeps 4. Restore with `mh restore`; offline key backup with `mh recovery-kit` |
| Health | `mh doctor` (`compose/scripts/doctor.{sh,ps1}`: read-only host + app + setup checks with 1-line fix hints), `verify-stack.{sh,ps1}` (pings + `GET /api/checks`), and `health-host.{sh,ps1}` (read-only host JSON) |
| Config as code | `mh run --rm setup check` / `wire` inside the stack (first-run wiring + the steps below), (Bazarr links, no *arr ntfy, recycle bin 7 days, Prowlarr indexers in `PROWLARR_DROP_INDEXERS` / `PROWLARR_FLARE_INDEXERS` from stack.env). Same code: `app/setup.py` |
| Linux scripts | Matching `.sh` and `.ps1` scripts for `init`, `doctor`, `backup`, `restore`, `recovery-kit`, `setup-cloud`, `plex-cloud-safe`, `verify-stack`, `health-host`, `register-mcp`, `preflight`, `setkv`, `sync-runtime-secrets`. `plex-lan` is Windows-only |
| Plex on the LAN | `compose\scripts\plex-lan.ps1 -HostIp <host-lan-ip>` (Docker Desktop has no bridged networking) |

```powershell
cd <repo>\compose
.\mh.ps1 ps
.\mh.ps1 up -d --build mediahub      # after changing app/
.\mh.ps1 logs -f --tail 50 mediahub
.\scripts\verify-stack.ps1                  # -AllowLowDisk while the disk is below the guard; -Fresh on a new install
                                            # (unclaimed Plex, no indexers: PENDING instead of FAIL)
.\mh.ps1 run --rm -T setup mcp-ping         # checks /mcp with no client; never prints the token
```

Upgrade an app: bump its tag in `stack.yml`, `.\mh.ps1 up -d
<service>`. Never lower a *arr or Plex tag (their databases migrate forward
only). After a fresh Bazarr volume: `.\scripts\sync-runtime-secrets.ps1` (runs
`mh run --rm setup secrets`, then recreates the dashboard container).

### First run (`MEDIAHUB_STACK=full`)

A new install is wired by commands alone: no Python on the host, and no key or
password passes through the person or agent running them (`setup` prints key
names only). `setup` is a compose service in the `setup` profile, so `up` never
starts it; it runs the mediahub image as `PUID:PGID` with the app config volumes
mounted (read-only, except qBittorrent's) and `MEDIAHUB_HOME` at `/mh-home`.

**One-command idempotent bootstrap (`mh init`):**

```bash
compose/mh.sh init             # first run copies stack.env.example and tells you what to edit; re-run to start, wire & verify
compose/mh.sh doctor           # read-only self-diagnostics with 1-line fix hints
```

```powershell
.\compose\mh.ps1 init          # first run copies stack.env.example and tells you what to edit; re-run to start, wire & verify
.\compose\mh.ps1 doctor        # read-only self-diagnostics with 1-line fix hints
```

Or run the individual steps manually:

1. Create `<MEDIAHUB_HOME>/stack.env` from `compose/stack.env.example` and an
   empty `secrets.env` next to it. On Linux, that folder, both files and
   `MEDIA_ROOT` must be writable by `PUID` (`sudo chown -R $PUID:$PGID ~/.mediahub <MEDIA_ROOT>`).
   Optional: `PLEX_CLAIM=` from https://plex.tv/claim (valid 4 minutes, so do
   step 2 straight away; see `compose/plex-claim.yml`).
2. Run the stack; first start writes each app's config and API key:

```
.\mh.ps1 up -d                                 # ./mh.sh up -d
.\mh.ps1 stop qbittorrent                      # ./mh.sh stop qbittorrent
.\mh.ps1 run --rm setup secrets                # ./mh.sh run --rm setup secrets
.\mh.ps1 start qbittorrent                     # ./mh.sh start qbittorrent
.\mh.ps1 up -d --force-recreate mediahub       # ./mh.sh up -d --force-recreate mediahub
.\mh.ps1 run --rm setup wire                   # ./mh.sh run --rm setup wire
.\mh.ps1 run --rm setup check                  # ./mh.sh run --rm setup check
```

- `setup secrets` copies the Sonarr, Radarr, Prowlarr and Bazarr API keys into
  secrets.env (the running app's key wins), `PLEX_TOKEN` once Plex is claimed (a
  token you set yourself is kept), and generates `MCP_TOKEN` and the qBittorrent
  login (`QBIT_USER=admin`, a random `QBIT_PASS`, its PBKDF2 hash written to
  qBittorrent.conf) only when they are empty. qBittorrent rewrites its config on
  exit, so it must be stopped while its password is set; `secrets` refuses with a
  `STOP` line if it is running. It waits up to 180 s for the apps' keys
  (`--wait N`). Every other line of secrets.env is kept as it was. Exit 1 if
  something is missing.
- `setup wire` only adds what is missing, and never an indexer: a root folder
  (`/media/TV`, `/media/Movies`) if the app has none, a qBittorrent download
  client in Sonarr (`tv-sonarr`) and Radarr (`radarr`) if there is none (host
  `localhost`, or `gluetun` with `MEDIAHUB_VPN=gluetun`), qBittorrent's save path
  `/media/Downloads` if it is outside `/media`, Prowlarr's Sonarr and Radarr apps
  (full sync), a FlareSolverr proxy for the `flare` tag, Plex libraries "Movies"
  and "TV Shows" if Plex has no library of that type (needs `PLEX_TOKEN`), plus
  the config-as-code steps. Anything that exists in another form is left alone.
  It prints `FIXED`/`OK`/`NOTE`/`FAIL` lines; run it again any time.
- `setup check` is `wire` without writes: `DRIFT` lines, exit 1 on drift or failure.
- Plex unclaimed: `wire` prints a `NOTE`. Claim it (`PLEX_CLAIM`, or on Linux Plex's web page on
  port 32400 from a browser on the same network), then `setup secrets`, `up -d --force-recreate
  mediahub`, `setup wire`.
- Then add indexers in Prowlarr (http://localhost:9696); it pushes them to Sonarr
  and Radarr.

### Backup, restore & recovery kit

Backups stop the stack briefly (~1 min) so SQLite databases flush cleanly, tar
every named volume (skipping throwaway `*_cloud-cache`), verify every `.tgz`
with `tar -tzf` before pruning older backups, and restart the stack. When
`MEDIAHUB_CLOUD=rclone` is enabled, `backup` also checks `mediahub-cloud` health
first and auto-switches to hot backup (`--no-stop` / `-NoStop`) if the cloud mount
is unhealthy (pass `--force` / `-Force` to override). Enable `--offsite` / `-Offsite`
(or `BACKUP_OFFSITE=true` in `stack.env`) to mirror verified snapshots to
`${CLOUD_REMOTE}:_backups/<stamp>/` (already client-side encrypted by `rclone crypt`;
never uploads `rclone.conf` or `secrets.env`).

```bash
compose/mh.sh backup                              # stop, archive, tar -tzf verify, restart
compose/mh.sh backup --offsite                    # also mirror verified snapshot to cloud _backups/
compose/mh.sh restore --list                      # list local backups (add --from-cloud for remote)
compose/mh.sh restore --dry-run latest            # verify archives and preview restore plan
compose/mh.sh restore --volume sonarr latest      # restore one volume (or omit --volume for all)
compose/mh.sh recovery-kit create                 # offline PBKDF2-600k + AES-256-GCM key bundle
compose/mh.sh recovery-kit verify <file.enc>      # verify passphrase & contents without printing secrets
compose/mh.sh recovery-kit restore <file.enc>     # restore stack.env, secrets.env, rclone.conf, vpn.env
```

```powershell
.\compose\mh.ps1 backup                           # stop, archive, tar -tzf verify, restart
.\compose\mh.ps1 backup -Offsite                  # also mirror verified snapshot to cloud _backups/
.\compose\mh.ps1 restore -List                    # list local backups (add -FromCloud for remote)
.\compose\mh.ps1 restore -DryRun latest           # verify archives and preview restore plan
.\compose\mh.ps1 restore -Volume sonarr latest    # restore one volume (or omit -Volume for all)
.\compose\mh.ps1 recovery-kit create              # offline PBKDF2-600k + AES-256-GCM key bundle
.\compose\mh.ps1 recovery-kit verify <file.enc>   # verify passphrase & contents without printing secrets
.\compose\mh.ps1 recovery-kit restore <file.enc>  # restore stack.env, secrets.env, rclone.conf, vpn.env
```

### Rebuild from nothing

1. Docker (Windows: Docker Desktop with WSL 2; `~/.wslconfig` with
   `[experimental] autoMemoryReclaim=gradual` keeps its memory in check).
2. Clone this repo (<https://github.com/bartholomewtj/mediahub-mcp>); restore `stack.env`,
   `secrets.env`, and (if used) `rclone.conf` + `vpn.env` into `MEDIAHUB_HOME` with
   `compose/mh.sh recovery-kit restore <file.enc>` / `.\compose\mh.ps1 recovery-kit restore <file.enc>`
   (or copy them from your offline backup / create them from the templates).
3. Restore your volumes with `compose/mh.sh restore latest` (add `--from-cloud` to pull from
   `${CLOUD_REMOTE}:_backups/`), then run `compose/mh.sh init` and `compose/mh.sh doctor`.
   Windows only: `.\compose\scripts\plex-lan.ps1`.

## Development

```powershell
python -m venv .venv; .venv\Scripts\pip install -r requirements.txt pytest pytest-asyncio pyyaml
.venv\Scripts\python -m pytest -q
```

`pyyaml` is dev-only: `tests/test_compose.py` uses it to check the compose
files (skipped when it is missing).

Testing: code that talks to the stack is tested against `tests/fake_stack.py`, an in-memory
adapter (series, episodes, files, movies, history, queues, transfers, Plex) that models the
Sonarr behaviours MediaHub relies on. Swap it in with one call, `stack.using(FakeStack())` or the
`fake_stack` pytest fixture, seed state with its `seed_*` helpers, and assert the state a tool
leaves behind rather than which calls it made. `tests/test_fake_stack.py` keeps it in step with
`HttpStack`.

A local run (`python -m uvicorn app.main:app --port 8001`) reads the same
secrets file. qBittorrent only answers from inside the stack, so the loop and
`status` transfer-queue metrics need the container.

| Path | What |
|---|---|
| `app/mcp_server.py` | MCP tools (descriptions are the agent's manual) |
| `app/tools.py` | What each tool does; trust rules |
| `app/confirm.py` | How each destructive tool is confirmed: the confirm form's decision (approved, declined, bounded), bounded-mode caps; the `delete`, `delete_any` and `remove_blocklist` entry points |
| `app/deletions.py` | Deletions: `plan`, `execute`, `undo`, `history`; file recording, download-client cleanup, the deletion log, the 7-day undo window, the delete_any code gate |
| `app/jsonstore.py` | The one atomic writer for the small JSON files (deletion and rating logs, requests, watch state) and setup |
| `app/watch.py` | The loop; it publishes each download's verdict |
| `app/downloads.py` | The downloads view: the *arr queues joined with qBittorrent, one row per download with its verdict, and qBittorrent's problems; read by `status`, `library`, `problems` and the status page |
| `app/releases.py` | Release search for any target (`find_releases`): search context, Sonarr/Radarr or Prowlarr search, ranking; used by `releases`, `search` and the loop's swap and rescue |
| `app/swarm.py` | Asks trackers how many seeders a release really has (UDP scrape) |
| `app/leaving.py` | The leaving-soon collection in Plex |
| `app/health.py` | Release filters, scoring, stalled/zero-availability check |
| `app/stack.py` | The stack seam: `HttpStack`, the adapter over the *arr, Prowlarr, qBittorrent and Plex APIs (targeted reads and every write), behind a module-level swap point, so callers write `stack.get_series(...)` |
| `app/services.py` | The cached status snapshot (read-only) |
| `app/clients.py` | Shared transport: *arr/Prowlarr URLs and API keys, queue paging, qBittorrent login |
| `app/scope.py` | `Scope` (Whole, Seasons, Episodes): how much of a title a request or delete covers, parsed once and read back from rows |
| `app/taste.py` | The taste ledger (`/taste/taste.md`: `TASTE_DIR` or the `mediahub-taste` volume) |
| `data/` (volume) | `requests.json`, `deletions.json` (30 days), `rating_changes.json`, `notify-last.json` (the last alert delivery result), `jev-decisions.json` (the release judge's answers, newest 1000) |
| `app/notify.py` | Alerts and codes: telegram, webhook or none |
| `app/checks.py` | Deep health checks |
| `app/jev.py` | The optional release judge (TypeSafe Jev): its questions, thresholds, cache and record; used by `app/releases.py` |
| `app/healthcheck.py` | The daily health check (`health()`): the deep checks plus indexers, stale requests, watch loop, missing, Plex lag and counts, alert path, disk margin |
| `app/setup.py` | First-run setup and config as code (`python -m app.setup secrets\|wire\|check`, run by the `setup` service) |
| `app/setup_tools.py` | Installer helpers: `allowed-tools`, `bot-prompt`, `config-diff`, `remap-roots`, `version` |
| `app/recovery_kit.py` | Offline passphrase-encrypted Emergency Recovery Kit (`PBKDF2-HMAC-SHA256` 600k + `AES-256-GCM`) |
| `templates/` | `bot-prompt.md`, the generic media-bot prompt (copied into the image) |
| `VERSION`, `CHANGELOG.md`, `LICENSE` | Release metadata (MIT) |
| `skill/` | The `media` skill |
| `compose/` | Production stack |
| `AGENTS.md`, `INSTALL.md`, `UPDATE.md`, `UNINSTALL.md` | The agent playbooks (`tests/test_playbooks.py` checks the commands, paths and keys they name) |
