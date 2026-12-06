# Read-only self-diagnostics for MediaHub. Changes nothing.
# Combines health-host.ps1, GET /api/checks, and optional `mh run --rm --no-deps -T setup check`,
# then prints a concise summary with 1-line actionable fix hints for every failing check.
#
#   .\compose\mh.ps1 doctor
#   .\compose\scripts\doctor.ps1 [-SkipSetup] [-Json]

[CmdletBinding()]
param(
    [switch]$SkipSetup,
    [switch]$Json
)

$ErrorActionPreference = 'Continue'
$composeDir = Split-Path $PSScriptRoot -Parent
$mh = if ($env:MEDIAHUB_MH) { $env:MEDIAHUB_MH } else { Join-Path $composeDir 'mh.ps1' }
$healthHost = if ($env:MEDIAHUB_HEALTH_HOST) { $env:MEDIAHUB_HEALTH_HOST } else { Join-Path $PSScriptRoot 'health-host.ps1' }
$mhHome = if ($env:MEDIAHUB_HOME) { $env:MEDIAHUB_HOME } else { Join-Path $HOME '.mediahub' }
$stackEnv = Join-Path $mhHome 'stack.env'

function Get-Setting([string]$name, [string]$default) {
    $v = [Environment]::GetEnvironmentVariable($name)
    if ($v) { return $v }
    $v = $default
    if (Test-Path $stackEnv) {
        foreach ($line in Get-Content $stackEnv) {
            if ($line -match "^\s*$name\s*=\s*(.*)$") {
                $cand = $Matches[1].Trim().Trim('"', "'").Trim()
                if ($cand) { $v = $cand }
            }
        }
    }
    $v
}

$stackMode = Get-Setting 'MEDIAHUB_STACK' 'full'
$base = Get-Setting 'MEDIAHUB_URL' ''
if (-not $base) {
    $bind = Get-Setting 'MEDIAHUB_PORT_BIND' '127.0.0.1:8000'
    $i = $bind.LastIndexOf(':')
    $bindHost = if ($i -gt 0) { $bind.Substring(0, $i) } else { '127.0.0.1' }
    $bindPort = $bind.Substring($i + 1)
    if ($bindHost -in '0.0.0.0', '[::]', '::', '') { $bindHost = '127.0.0.1' }
    $base = "http://${bindHost}:$bindPort"
}
$base = $base.TrimEnd('/')

function Get-FixHint([string]$check) {
    $c = $check.ToLower().Trim()
    if ($c -eq 'cloud mount' -or $c.EndsWith('mediahub-cloud')) {
        return 'Check logs (mh logs --tail 40 mediahub-cloud). If OAuth expired, run setup-cloud.ps1 -Reconnect, then cycle stack: mh down; mh up -d'
    }
    if ($c -in 'qbit disk i/o', 'qbit speed caps', 'qbit content layout', 'qbit save path', 'qbit seeding limits' -or $c.StartsWith('setup drift')) {
        return 'Run: mh run --rm setup wire'
    }
    if ($c -in 'prowlarr indexers', 'sonarr indexers', 'radarr indexers') {
        return 'Open http://localhost:9696 and add your indexers (Prowlarr syncs them automatically)'
    }
    if ($c -in 'plex claimed', 'plex') {
        return 'Set PLEX_CLAIM in stack.env (from https://plex.tv/claim) and run mh up -d'
    }
    if ($c -in 'backup', 'backup task', 'backup schedule') {
        return 'Run compose\scripts\backup.ps1 and schedule it weekly (see INSTALL.md)'
    }
    if ($c -eq 'media disk free') {
        return 'Free space on MEDIA_ROOT above DISK_GUARD_GB (or ask your agent for cleanup_candidates)'
    }
    if ($c -eq 'secret file permissions') {
        return 'Run: chmod 600 ~/.mediahub/secrets.env ~/.mediahub/rclone.conf ~/.mediahub/vpn.env'
    }
    if ($c -eq 'mediahub reachable') {
        return 'Start the stack with: mh up -d (and check mh logs --tail 40 mediahub)'
    }
    if ($c -eq 'flaresolverr reachable') {
        return 'Check logs (mh logs --tail 40 flaresolverr) and restart with: mh up -d flaresolverr'
    }
    if ($c.StartsWith('container ')) {
        $svc = $check.Substring(10)
        return "Check logs (mh logs --tail 40 $svc) and restart with: mh up -d"
    }
    if ($c.StartsWith('setup ')) {
        return 'Run: mh run --rm setup wire (or inspect mh logs for the failing service)'
    }
    return $null
}

$rows = [System.Collections.Generic.List[object]]::new()
function Add-Row([string]$source, [bool]$ok, [string]$severity, [string]$check, [string]$detail) {
    $fix = if ($ok) { $null } else { Get-FixHint $check }
    $rows.Add([ordered]@{
        source   = $source
        ok       = $ok
        severity = $severity
        check    = $check
        detail   = if ($detail) { $detail } else { '' }
        fix      = $fix
    })
}

# 1. Host checks
try {
    $hostRaw = (& $healthHost 2>$null) -join "`n"
    if ($hostRaw.Trim()) {
        $hostObj = $hostRaw | ConvertFrom-Json
        foreach ($r in $hostObj.checks) {
            $sev = if ($r.severity) { "$($r.severity)" } else { 'error' }
            Add-Row 'host' ([bool]$r.ok) $sev "$($r.check)" "$($r.detail)"
        }
    } else {
        Add-Row 'host' $false 'error' 'health-host output' 'health-host.ps1 produced no output'
    }
} catch {
    Add-Row 'host' $false 'error' 'health-host output' "failed to read health-host.ps1: $_"
}

# 2. App deep checks
try {
    $appObj = Invoke-RestMethod -Uri "$base/api/checks" -TimeoutSec 60 -ErrorAction Stop
    foreach ($r in $appObj.checks) {
        $sev = if ($r.severity) { "$($r.severity)" } else { 'error' }
        Add-Row 'app' ([bool]$r.ok) $sev "$($r.check)" "$($r.detail)"
    }
} catch {
    Add-Row 'app' $false 'error' 'mediahub reachable' "could not reach $base/api/checks"
}

# 3. Optional setup drift check
if (-not $SkipSetup -and $stackMode -eq 'full') {
    $setupLines = @(& $mh run --rm --no-deps -T setup check 2>&1 | ForEach-Object { "$_" })
    $setupRc = $LASTEXITCODE
    $drifts = @()
    $fails = @()
    $okCount = 0
    foreach ($line in $setupLines) {
        $s = $line.Trim()
        if ($s.StartsWith('DRIFT ')) { $drifts += $s.Substring(6).Trim() }
        elseif ($s.StartsWith('FAIL ')) { $fails += $s.Substring(5).Trim() }
        elseif ($s.StartsWith('OK ')) { $okCount++ }
    }
    foreach ($d in $drifts) { Add-Row 'setup' $false 'warning' 'setup drift' $d }
    foreach ($f in $fails) { Add-Row 'setup' $false 'error' 'setup check' $f }
    if ($drifts.Count -eq 0 -and $fails.Count -eq 0) {
        if ($setupRc -eq 0) {
            Add-Row 'setup' $true 'error' 'setup check' "$okCount wiring checks ok"
        } else {
            $last = ($setupLines | Where-Object { $_.Trim() } | Select-Object -Last 1)
            if (-not $last) { $last = 'non-zero exit' }
            Add-Row 'setup' $false 'warning' 'setup check' ("could not run setup check ({0})" -f $last.Substring(0, [math]::Min(160, $last.Length)))
        }
    }
}

$failed = @($rows | Where-Object { -not $_.ok -and $_.severity -eq 'error' }).Count
$warnings = @($rows | Where-Object { -not $_.ok -and $_.severity -ne 'error' }).Count
$passed = @($rows | Where-Object { $_.ok }).Count

if ($Json) {
    [ordered]@{ ok = ($failed -eq 0); failed = $failed; warnings = $warnings; checks = $rows } | ConvertTo-Json -Depth 5
} else {
    foreach ($r in $rows) {
        $tag = if ($r.ok) { '[OK]  ' } elseif ($r.severity -ne 'error') { '[WARN]' } else { '[FAIL]' }
        $detail = if ($r.detail) { " - $($r.detail)" } else { '' }
        Write-Host "$tag $($r.check)$detail"
        if (-not $r.ok -and $r.fix) {
            Write-Host "       Fix: $($r.fix)"
        }
    }
    Write-Host "Summary: $passed passed, $warnings warnings, $failed failed"
}

if ($failed -gt 0) { exit 1 }
exit 0
