# One-command idempotent bootstrap for MediaHub.
# Safe to re-run at any time; never prints secret values.
#
#   .\compose\mh.ps1 init
#   .\compose\scripts\init.ps1 [-Fresh] [-AllowLowDisk]

[CmdletBinding()]
param(
    [switch]$Fresh,
    [switch]$AllowLowDisk
)

$ErrorActionPreference = 'Stop'
$composeDir = Split-Path $PSScriptRoot -Parent
$mh = Join-Path $composeDir 'mh.ps1'
$mhHome = if ($env:MEDIAHUB_HOME) { $env:MEDIAHUB_HOME } else { Join-Path $HOME '.mediahub' }
$stackEnv = Join-Path $mhHome 'stack.env'
$secretsEnv = Join-Path $mhHome 'secrets.env'

New-Item -ItemType Directory -Path $mhHome -Force | Out-Null

# 1. Ensure stack.env exists.
if (-not (Test-Path $stackEnv)) {
    Copy-Item (Join-Path $composeDir 'stack.env.example') $stackEnv
    Write-Host "Created $stackEnv from compose\stack.env.example."
    Write-Host ''
    Write-Host "Edit these settings in $stackEnv before starting the stack:"
    Write-Host '  1. MEDIA_ROOT=D:/Media             (folder holding Movies, TV, Downloads)'
    Write-Host '  2. TZ=Your/Timezone                (IANA name, e.g. America/New_York, Europe/London)'
    Write-Host '  3. PLEX_CLAIM=claim-...            (optional, from https://plex.tv/claim, valid 4 min)'
    Write-Host ''
    Write-Host 'Then re-run:'
    Write-Host '  .\compose\mh.ps1 init'
    exit 2
}

# 2. Ensure secrets.env exists.
if (-not (Test-Path $secretsEnv)) {
    New-Item -ItemType File -Path $secretsEnv -Force | Out-Null
    Write-Host "Created empty $secretsEnv."
}

function Get-StackSetting([string]$name, [string]$default) {
    $v = $default
    foreach ($line in Get-Content $stackEnv) {
        if ($line -match "^\s*$name\s*=\s*(.*)$") {
            $cand = $Matches[1].Trim().Trim('"', "'").Trim()
            if ($cand) { $v = $cand }
        }
    }
    $v
}

# Presence/length check only — never stores or prints the value.
function Test-SecretSet([string]$key) {
    if (-not (Test-Path $secretsEnv)) { return $false }
    $isSet = $false
    foreach ($line in Get-Content $secretsEnv) {
        if ($line -match "^\s*(?:export\s+)?$key\s*=\s*(.*)$") {
            $isSet = ($Matches[1].Trim().Trim('"', "'").Trim().Length -gt 0)
        }
    }
    $isSet
}

$stackMode = Get-StackSetting 'MEDIAHUB_STACK' 'full'
$firstRun = -not (Test-SecretSet 'MCP_TOKEN')

Write-Host "== Starting stack ($stackMode mode)"
& $mh up -d
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$stoppedQbit = $false
try {
    if ($stackMode -eq 'full' -and -not (Test-SecretSet 'QBIT_PASS')) {
        Write-Host '== Stopping qbittorrent so setup can set its initial WebUI login'
        & $mh stop qbittorrent | Out-Null
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        $stoppedQbit = $true
    }

    Write-Host '== Syncing secrets (key names only)'
    & $mh run --rm setup secrets
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} finally {
    if ($stoppedQbit) {
        Write-Host '== Starting qbittorrent'
        & $mh start qbittorrent | Out-Null
    }
}

Write-Host '== Recreating mediahub with current secrets'
& $mh up -d --force-recreate mediahub
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($stackMode -eq 'full') {
    Write-Host '== Wiring bundled apps'
    & $mh run --rm setup wire
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    Write-Host '== Checking wiring'
    & $mh run --rm setup check
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$verifyArgs = @()
if ($Fresh -or $firstRun) { $verifyArgs += '-Fresh' }
if ($AllowLowDisk) { $verifyArgs += '-AllowLowDisk' }

Write-Host '== Verifying stack'
$verifyOut = & (Join-Path $PSScriptRoot 'verify-stack.ps1') @verifyArgs 2>&1
$verifyRc = $LASTEXITCODE
$verifyText = ($verifyOut | ForEach-Object { "$_" }) -join "`n"
Write-Host $verifyText

Write-Host ''
Write-Host '== Next steps'
if ($verifyText -match '(PENDING|FAIL) (plex claimed|plex -)') {
    Write-Host "  - Claim Plex: set PLEX_CLAIM in $stackEnv (from https://plex.tv/claim) and run: .\compose\mh.ps1 up -d; .\compose\mh.ps1 init"
}
if ($verifyText -match '(PENDING|FAIL) prowlarr indexers') {
    Write-Host '  - Add indexers: open http://127.0.0.1:9696 and add your indexers (Prowlarr syncs them to Sonarr & Radarr)'
}
Write-Host '  - Status page:   http://127.0.0.1:8000 (read-only)'
Write-Host '  - Connect agent: .\compose\scripts\register-mcp.ps1 claude|codex|json'
Write-Host '  - Diagnostics:   .\compose\mh.ps1 doctor'

exit $verifyRc
