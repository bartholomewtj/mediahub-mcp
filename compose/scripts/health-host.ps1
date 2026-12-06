# Host-side health checks that cannot run inside the mediahub container. Read only: it starts,
# stops and changes nothing. Prints one JSON object in the same shape as the health() MCP tool:
#   {"ok", "failed", "warnings", "checks": [{"ok", "severity", "check", "detail"}]}
# Exit 1 when an error-severity check fails.
#
#   - each container of the stack: running, health status (if it has one), restart count, uptime
#   - FlareSolverr answers on 127.0.0.1:8191 (MEDIAHUB_STACK=full)
#   - the "MediaHub backup" scheduled task (HEALTH_BACKUP_TASK): last run time and result; fails
#     when it is older than HEALTH_BACKUP_MAX_DAYS (default 8) or the result is not 0
#
# Settings: the environment first, then <MEDIAHUB_HOME>/stack.env (last KEY=value wins, like
# mh.ps1). MEDIAHUB_STACK, MEDIAHUB_VPN and MEDIAHUB_PREFIX pick the containers. Nothing else in
# MEDIAHUB_HOME is read.
#
#   .\health-host.ps1

[CmdletBinding()]
param()

$ErrorActionPreference = 'Continue'

$mhHome = if ($env:MEDIAHUB_HOME) { $env:MEDIAHUB_HOME } else { Join-Path $HOME '.mediahub' }
$stackEnv = Join-Path $mhHome 'stack.env'
function Setting($name, $default) {
    $v = [Environment]::GetEnvironmentVariable($name)
    if ($v) { return $v }
    $v = $default
    if (Test-Path $stackEnv) {
        foreach ($line in Get-Content $stackEnv) {
            if ($line -match "^\s*$name\s*=\s*(.*)$") { $v = $Matches[1].Trim().Trim('"', "'").Trim(); if (-not $v) { $v = $default } }
        }
    }
    $v
}

$prefix = Setting 'MEDIAHUB_PREFIX' ''
$stack = Setting 'MEDIAHUB_STACK' 'full'
$vpn = Setting 'MEDIAHUB_VPN' 'none'
$cloud = Setting 'MEDIAHUB_CLOUD' 'none'
$maxDays = [double](Setting 'HEALTH_BACKUP_MAX_DAYS' '8')
$taskName = Setting 'HEALTH_BACKUP_TASK' 'MediaHub backup'

$rows = [System.Collections.Generic.List[object]]::new()
function Add-Row([bool]$ok, [string]$check, [string]$detail, [string]$severity = 'error') {
    $rows.Add([ordered]@{ ok = $ok; severity = $severity; check = $check; detail = $detail })
}

# --- containers -------------------------------------------------------------
$names = @('mediahub-net', 'mediahub')
if ($stack -eq 'full') { $names += 'plex', 'sonarr', 'radarr', 'prowlarr', 'qbittorrent', 'bazarr', 'flaresolverr' }
if ($vpn -eq 'gluetun') { $names += 'gluetun' }
if ($cloud -eq 'rclone') { $names += 'mediahub-cloud' }
$fmt = '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}|{{.RestartCount}}|{{.State.StartedAt}}'
foreach ($n in $names) {
    $c = "$prefix$n"
    $out = docker inspect --format $fmt $c 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $out) { Add-Row $false "container $c" 'not found'; continue }
    $status, $health, $restarts, $started = "$out".Trim().Split('|')
    $uptime = ''
    try {
        $since = [DateTimeOffset]::Parse($started)
        $span = [DateTimeOffset]::UtcNow - $since
        $uptime = '{0}d {1}h {2}m' -f [int][math]::Floor($span.TotalDays), $span.Hours, $span.Minutes
    } catch { }
    $ok = $status -eq 'running' -and ($health -eq '' -or $health -eq 'healthy')
    $detail = "$status" + $(if ($health) { ", $health" } else { '' }) + ", restarts $restarts" + $(if ($uptime -and $status -eq 'running') { ", up $uptime" } else { '' })
    Add-Row $ok "container $c" $detail
}

# --- FlareSolverr -----------------------------------------------------------
if ($stack -eq 'full') {
    try {
        $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8191/health' -UseBasicParsing -TimeoutSec 5 -ErrorAction Stop
        Add-Row ($r.StatusCode -lt 400) 'flaresolverr reachable' "127.0.0.1:8191 HTTP $($r.StatusCode)"
    } catch { Add-Row $false 'flaresolverr reachable' '127.0.0.1:8191 did not answer' }
} else {
    Add-Row $true 'flaresolverr reachable' 'skipped: MEDIAHUB_STACK=core has no bundled FlareSolverr'
}

# --- backup task ------------------------------------------------------------
$info = $null
try { $info = Get-ScheduledTaskInfo -TaskName $taskName -ErrorAction Stop } catch { }
if (-not $info) {
    Add-Row $false 'backup task' "no scheduled task named '$taskName' (INSTALL.md sets one up)"
} elseif (-not $info.LastRunTime -or $info.LastRunTime.Year -lt 2000) {
    Add-Row $false 'backup task' "'$taskName' has never run"
} else {
    $days = ((Get-Date) - $info.LastRunTime).TotalDays
    $ok = $days -le $maxDays -and $info.LastTaskResult -eq 0
    Add-Row $ok 'backup task' ("last run {0:yyyy-MM-dd HH:mm} ({1:N1} days ago, limit {2:g}), result {3}" -f $info.LastRunTime, $days, $maxDays, $info.LastTaskResult)
}

$failed = @($rows | Where-Object { -not $_.ok -and $_.severity -eq 'error' }).Count
$warnings = @($rows | Where-Object { -not $_.ok -and $_.severity -eq 'warning' }).Count
[ordered]@{ ok = ($failed -eq 0); failed = $failed; warnings = $warnings; checks = $rows } | ConvertTo-Json -Depth 4
if ($failed) { exit 1 }
exit 0
