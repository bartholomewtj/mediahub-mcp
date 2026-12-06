# One-command verified restore for MediaHub named volumes.
# Always validates EVERY selected .tgz archive with `tar -tzf` BEFORE stopping any container
# or clearing any volume.
#
#   .\compose\mh.ps1 restore -List [-FromCloud]
#   .\compose\mh.ps1 restore -DryRun [latest|<stamp>] [-Volume <name>] [-FromCloud]
#   .\compose\mh.ps1 restore [latest|<stamp>] [-Volume <name>] [-FromCloud]

[CmdletBinding()]
param(
    [switch]$List,
    [switch]$DryRun,
    [string]$Volume = '',
    [switch]$FromCloud,
    [Parameter(Position = 0)]
    [string]$Stamp = 'latest'
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$mh = if ($env:MEDIAHUB_MH) { $env:MEDIAHUB_MH } else { Join-Path $repo 'mh.ps1' }
$mhHome = if ($env:MEDIAHUB_HOME) { $env:MEDIAHUB_HOME } else { Join-Path $HOME '.mediahub' }
$stackEnv = Join-Path $mhHome 'stack.env'
$backupsRoot = Join-Path $mhHome 'backups'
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

$cloud = Get-Setting 'MEDIAHUB_CLOUD' 'none'
$cloudRemote = Get-Setting 'CLOUD_REMOTE' 'gdrive_crypt'
$rcloneConf = Join-Path $mhHome 'rclone.conf'

function Assert-RcloneConf {
    if (-not (Test-Path $rcloneConf) -or (Get-Item $rcloneConf).Length -eq 0) {
        throw "-FromCloud requires $rcloneConf"
    }
}

if ($List) {
    Write-Host "Local backups ($backupsRoot):"
    if (Test-Path $backupsRoot) {
        $dirs = Get-ChildItem $backupsRoot -Directory | Where-Object { $_.Name -match '^\d{8}-\d{6}$' } | Sort-Object Name -Descending
        if (-not $dirs) {
            Write-Host '  (none)'
        } else {
            foreach ($d in $dirs) {
                $tgzs = @(Get-ChildItem $d.FullName -File -Filter '*.tgz')
                $bytes = ($tgzs | Measure-Object -Property Length -Sum).Sum
                if (-not $bytes) { $bytes = 0 }
                Write-Host ("  {0,-18} {1,2} archive(s)  {2,6:N1} MB" -f $d.Name, $tgzs.Count, ($bytes / 1MB))
            }
        }
    } else {
        Write-Host '  (none)'
    }
    if ($FromCloud) {
        Assert-RcloneConf
        Write-Host ''
        Write-Host "Remote cloud backups (${cloudRemote}:_backups/):"
        $remoteStamps = docker run --rm `
            -v "${rcloneConf}:/config/rclone-src/rclone.conf:ro" `
            -e "CLOUD_REMOTE=$cloudRemote" `
            --entrypoint bash mediahub-cloud:local -c '
                set -euo pipefail
                cp /config/rclone-src/rclone.conf /tmp/rclone.conf && chmod 600 /tmp/rclone.conf
                rclone --config /tmp/rclone.conf lsf --dirs-only "${CLOUD_REMOTE}:_backups" 2>/dev/null | sed "s#/$##" | grep -E "^[0-9]{8}-[0-9]{6}$" | sort -r || true
            '
        if ($LASTEXITCODE -ne 0) { throw 'Failed to list remote cloud backups' }
        $items = @($remoteStamps | Where-Object { $_ -and $_.Trim() })
        if ($items.Count -eq 0) { Write-Host '  (none)' }
        else { foreach ($s in $items) { Write-Host "  $($s.Trim())" } }
    }
    exit 0
}

$tmpDir = $null
$stoppedMode = ''
$stoppedSvc = ''
$srcDir = ''

try {
    if ($FromCloud) {
        Assert-RcloneConf
        if ($Stamp -eq 'latest') {
            $Stamp = (docker run --rm `
                -v "${rcloneConf}:/config/rclone-src/rclone.conf:ro" `
                -e "CLOUD_REMOTE=$cloudRemote" `
                --entrypoint bash mediahub-cloud:local -c '
                    set -euo pipefail
                    cp /config/rclone-src/rclone.conf /tmp/rclone.conf && chmod 600 /tmp/rclone.conf
                    rclone --config /tmp/rclone.conf lsf --dirs-only "${CLOUD_REMOTE}:_backups" 2>/dev/null | sed "s#/$##" | grep -E "^[0-9]{8}-[0-9]{6}$" | sort -r | head -n1 || true
                ' | Select-Object -First 1)
            if ($LASTEXITCODE -ne 0 -or -not $Stamp) { throw "No cloud backups found under ${cloudRemote}:_backups/" }
            $Stamp = "$Stamp".Trim()
        }
        $tmpDir = Join-Path $env:TEMP ('mh-restore-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
        New-Item -ItemType Directory -Path $tmpDir -Force | Out-Null
        Write-Host "Downloading cloud backup ${cloudRemote}:_backups/${Stamp}/ for verification..."
        docker run --rm `
            -v "${rcloneConf}:/config/rclone-src/rclone.conf:ro" `
            -v "${tmpDir}:/dst" `
            -e "CLOUD_REMOTE=$cloudRemote" `
            -e "STAMP=$Stamp" `
            --entrypoint bash mediahub-cloud:local -c '
                set -euo pipefail
                cp /config/rclone-src/rclone.conf /tmp/rclone.conf && chmod 600 /tmp/rclone.conf
                rclone --config /tmp/rclone.conf copy "${CLOUD_REMOTE}:_backups/${STAMP}" /dst
            '
        if ($LASTEXITCODE -ne 0) { throw "Failed to download cloud backup $Stamp" }
        $srcDir = $tmpDir
    } else {
        if ($Stamp -eq 'latest') {
            if (-not (Test-Path $backupsRoot)) { throw "No local backups found in $backupsRoot" }
            $latestDir = Get-ChildItem $backupsRoot -Directory | Where-Object { $_.Name -match '^\d{8}-\d{6}$' } | Sort-Object Name -Descending | Select-Object -First 1
            if (-not $latestDir) { throw "No local backups found in $backupsRoot" }
            $Stamp = $latestDir.Name
        }
        $srcDir = Join-Path $backupsRoot $Stamp
        if (-not (Test-Path $srcDir)) { throw "Backup folder not found: $srcDir" }
    }

    # Resolve selected .tgz archives.
    $archives = @()
    if ($Volume) {
        $cand = $null
        foreach ($try in @("$Volume.tgz", "${project}_${Volume}.tgz", "${project}_${Volume}-config.tgz")) {
            if (Test-Path (Join-Path $srcDir $try)) { $cand = $try; break }
        }
        if (-not $cand) {
            $avail = (Get-ChildItem $srcDir -File -Filter '*.tgz' | ForEach-Object Name) -join ', '
            throw "Volume '$Volume' not found in backup $Stamp. Available: $avail"
        }
        $archives = @($cand)
    } else {
        $archives = @(Get-ChildItem $srcDir -File -Filter '*.tgz' | Sort-Object Name | ForEach-Object Name)
    }

    if ($archives.Count -eq 0) { throw "No .tgz archives found in $srcDir" }

    # Validate EVERY archive with tar -tzf BEFORE stopping any container or clearing any volume.
    Write-Host "Verifying $($archives.Count) archive(s) from $Stamp..."
    foreach ($a in $archives) {
        docker run --rm -v "${srcDir}:/src:ro" alpine:3.20 tar -tzf "/src/$a" *> $null
        if ($LASTEXITCODE -ne 0) {
            throw "Archive integrity check failed for $a; nothing was stopped or modified"
        }
        Write-Host "  OK  $a"
    }

    function Get-ServiceForVolume([string]$archiveName) {
        $v = $archiveName -replace '\.tgz$', ''
        switch -Wildcard ($v) {
            '*_sonarr-config'      { return 'sonarr' }
            '*_radarr-config'      { return 'radarr' }
            '*_prowlarr-config'    { return 'prowlarr' }
            '*_qbittorrent-config' { return 'qbittorrent' }
            '*_plex-config'        { return 'plex' }
            '*_bazarr-config'      { return 'bazarr' }
            '*_mediahub-data'      { return 'mediahub' }
            '*_mediahub-taste'     { return 'mediahub' }
            default                { return '' }
        }
    }

    $stopAction = 'stop-all'
    $targetSvc = ''
    if ($Volume) {
        $targetSvc = Get-ServiceForVolume $archives[0]
        if ($targetSvc) { $stopAction = 'stop-svc' }
    } elseif ($cloud -eq 'rclone') {
        $stopAction = 'down-all'
    }

    if ($DryRun) {
        Write-Host ''
        Write-Host 'Dry run — nothing stopped or modified.'
        $srcLabel = if ($FromCloud) { "cloud:${cloudRemote}:_backups/$Stamp" } else { $srcDir }
        Write-Host "  Source:  $Stamp ($srcLabel)"
        switch ($stopAction) {
            'stop-svc' { Write-Host "  Stop:    mh stop $targetSvc (then mh start $targetSvc)" }
            'down-all' { Write-Host '  Stop:    mh down (cloud active; then mh up -d)' }
            'stop-all' { Write-Host '  Stop:    mh stop (then mh start)' }
        }
        Write-Host '  Volumes to clear & restore:'
        foreach ($a in $archives) {
            Write-Host "    - $($a -replace '\.tgz$', '') <- $a"
        }
        exit 0
    }

    switch ($stopAction) {
        'stop-svc' {
            Write-Host "Stopping $targetSvc..."
            & $mh stop $targetSvc | Out-Null
            if ($LASTEXITCODE -ne 0) { throw "mh stop $targetSvc failed" }
            $stoppedMode = 'svc'; $stoppedSvc = $targetSvc
        }
        'down-all' {
            Write-Host 'Stopping full stack (cloud active)...'
            & $mh down | Out-Null
            if ($LASTEXITCODE -ne 0) { throw 'mh down failed' }
            $stoppedMode = 'down'
        }
        'stop-all' {
            Write-Host 'Stopping stack...'
            & $mh stop | Out-Null
            if ($LASTEXITCODE -ne 0) { throw 'mh stop failed' }
            $stoppedMode = 'stop'
        }
    }

    foreach ($a in $archives) {
        $vol = $a -replace '\.tgz$', ''
        Write-Host "Restoring $vol from $a..."
        docker volume create $vol | Out-Null
        docker run --rm -v "${vol}:/dst" -v "${srcDir}:/src:ro" alpine:3.20 `
            sh -c "find /dst -mindepth 1 -maxdepth 1 -exec rm -rf {} + && tar -xzf '/src/$a' -C /dst"
        if ($LASTEXITCODE -ne 0) { throw "Restore of $vol failed" }
    }

    Write-Host "Restore complete ($Stamp, $($archives.Count) volume(s))."
} finally {
    if ($stoppedMode -eq 'down') { & $mh up -d | Out-Null }
    elseif ($stoppedMode -eq 'stop') { & $mh start | Out-Null }
    elseif ($stoppedMode -eq 'svc' -and $stoppedSvc) { & $mh start $stoppedSvc | Out-Null }
    if ($tmpDir -and (Test-Path $tmpDir)) { Remove-Item -Recurse -Force $tmpDir -ErrorAction SilentlyContinue }
}
