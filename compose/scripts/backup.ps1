# Tar every named volume into <MEDIAHUB_HOME>\backups\<stamp>\ (default ~/.mediahub).
# Stops the stack first so SQLite files are consistent, verifies every archive with
# `tar -tzf` before pruning older backups, and restarts the stack. Keeps the newest
# -Keep backups. The weekly scheduled task "MediaHub backup" runs this.
#
#   .\backup.ps1                # stop, back up, verify, start
#   .\backup.ps1 -NoStop        # hot copy (WAL files included; fine for a quick safety net)
#   .\backup.ps1 -Keep 8
#   .\backup.ps1 -Offsite       # also mirror verified backup to ${CLOUD_REMOTE}:_backups/<stamp>/
#   .\backup.ps1 -Force         # stop even if mediahub-cloud is unhealthy

[CmdletBinding()]
param(
    [switch]$NoStop,
    [int]$Keep = 4,
    [switch]$Offsite,
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$mhHome = if ($env:MEDIAHUB_HOME) { $env:MEDIAHUB_HOME } else { Join-Path $HOME '.mediahub' }
$mh = if ($env:MEDIAHUB_MH) { $env:MEDIAHUB_MH } else { Join-Path $repo 'mh.ps1' }
$stackEnv = Join-Path $mhHome 'stack.env'
$project = if ($env:COMPOSE_PROJECT_NAME) { $env:COMPOSE_PROJECT_NAME } else { 'mediahub' }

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

$prefix = Get-Setting 'MEDIAHUB_PREFIX' ''
$cloud = Get-Setting 'MEDIAHUB_CLOUD' 'none'
$cloudRemote = Get-Setting 'CLOUD_REMOTE' 'gdrive_crypt'
$backupOffsite = (Get-Setting 'BACKUP_OFFSITE' 'false').ToLower()
$offsiteExplicit = [bool]$Offsite
$doOffsite = $Offsite -or ($backupOffsite -in '1', 'true', 'yes', 'on')
$doStop = -not $NoStop

# Degraded-cloud pre-stop guard: switch to hot backup instead of knocking down an unhealthy cloud mount.
if ($cloud -eq 'rclone' -and $doStop -and -not $Force) {
    $cloudBox = "${prefix}mediahub-cloud"
    $stateRaw = docker inspect --format '{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{end}}' $cloudBox 2>$null
    $cStatus = 'missing'; $cHealth = ''
    if ($LASTEXITCODE -eq 0 -and $stateRaw) {
        $parts = "$stateRaw".Trim().Split('|')
        $cStatus = $parts[0]
        if ($parts.Length -gt 1) { $cHealth = $parts[1] }
    }
    if ($cStatus -ne 'running' -or $cHealth -ne 'healthy') {
        $detail = if ($cHealth) { "$cStatus, $cHealth" } else { $cStatus }
        Write-Warning "$cloudBox is unhealthy or not running ($detail). Switching to -NoStop hot backup to avoid knocking down a degraded cloud mount (pass -Force to override)."
        $doStop = $false
    }
}

$root = Join-Path $mhHome 'backups'
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$dest = Join-Path $root $stamp
New-Item -ItemType Directory -Path $dest -Force | Out-Null

$stopped = $false
Push-Location $repo
try {
    if ($doStop) {
        & $mh stop | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'mh stop failed' }
        $stopped = $true
    }
    $vols = docker volume ls --format '{{.Name}}' | Where-Object { $_ -like "${project}_*" -and $_ -notlike '*_cloud-cache' }
    foreach ($v in $vols) {
        docker run --rm -v "${v}:/src:ro" -v "${dest}:/dst" alpine:3.20 `
            sh -c "tar -czf '/dst/$v.tgz' -C /src . && tar -tzf '/dst/$v.tgz' >/dev/null"
        if ($LASTEXITCODE -ne 0) { throw "backup or integrity check of $v failed; aborting before pruning" }
        Write-Host ("{0,-32} {1,8:N1} MB  [verified]" -f $v, ((Get-Item (Join-Path $dest "$v.tgz")).Length / 1MB))
    }
} finally {
    if ($stopped) { & $mh start | Out-Null }
    Pop-Location
}
Write-Host "Backup in $dest"

# Optional encrypted off-site mirror to ${CLOUD_REMOTE}:_backups/<stamp>/ (never includes rclone.conf or secrets.env).
if ($doOffsite) {
    $rcloneConf = Join-Path $mhHome 'rclone.conf'
    if ($cloud -ne 'rclone' -or -not (Test-Path $rcloneConf) -or (Get-Item $rcloneConf).Length -eq 0) {
        $msg = "offsite backup requires MEDIAHUB_CLOUD=rclone and a valid $rcloneConf"
        if ($offsiteExplicit) { throw $msg }
        Write-Warning "$msg (skipping offsite mirror)"
    } else {
        Write-Host "Mirroring verified backup to ${cloudRemote}:_backups/${stamp}/..."
        docker run --rm `
            -v "${rcloneConf}:/config/rclone-src/rclone.conf:ro" `
            -v "${dest}:/src:ro" `
            -e "CLOUD_REMOTE=$cloudRemote" `
            -e "STAMP=$stamp" `
            -e "KEEP=$Keep" `
            --entrypoint bash mediahub-cloud:local -c '
                set -euo pipefail
                cp /config/rclone-src/rclone.conf /tmp/rclone.conf
                chmod 600 /tmp/rclone.conf
                rclone --config /tmp/rclone.conf copy /src "${CLOUD_REMOTE}:_backups/${STAMP}"
                old_dirs="$(rclone --config /tmp/rclone.conf lsf --dirs-only "${CLOUD_REMOTE}:_backups" 2>/dev/null | sed "s#/$##" | grep -E "^[0-9]{8}-[0-9]{6}$" | sort -r | tail -n +"$((KEEP + 1))" || true)"
                for d in $old_dirs; do
                    rclone --config /tmp/rclone.conf purge "${CLOUD_REMOTE}:_backups/${d}"
                    echo "pruned remote _backups/$d"
                done
            '
        if ($LASTEXITCODE -ne 0) { throw 'offsite backup mirror failed; aborting before local prune' }
        Write-Host "Offsite mirror complete: ${cloudRemote}:_backups/${stamp}/"
    }
}

Get-ChildItem $root -Directory |
    Where-Object { $_.Name -match '^\d{8}-\d{6}$' } |
    Sort-Object Name -Descending |
    Select-Object -Skip $Keep |
    ForEach-Object { Remove-Item $_.FullName -Recurse -Force; Write-Host "pruned $($_.Name)" }
