# Offline passphrase-encrypted Emergency Recovery Kit for MediaHub.
# Bundles <MEDIAHUB_HOME>\{stack.env,secrets.env,rclone.conf,vpn.env} using PBKDF2-600k + AES-256-GCM.
# Prompts interactively for a passphrase (or reads from RECOVERY_PASSPHRASE_FILE); never echoes secrets.
#
#   .\compose\mh.ps1 recovery-kit create [-Out <path>]
#   .\compose\mh.ps1 recovery-kit verify <archive.tar.gz.enc>
#   .\compose\mh.ps1 recovery-kit restore [-Force] <archive.tar.gz.enc>

[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$Command = '',
    [Parameter(Position = 1)]
    [string]$Archive = '',
    [string]$Out = '',
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$mhHome = if ($env:MEDIAHUB_HOME) { $env:MEDIAHUB_HOME } else { Join-Path $HOME '.mediahub' }

if (-not $Command -or $Command -in '-h', '--help', 'help') {
    Write-Host 'usage:'
    Write-Host '  recovery-kit.ps1 create [-Out <path>]'
    Write-Host '  recovery-kit.ps1 verify <archive.tar.gz.enc>'
    Write-Host '  recovery-kit.ps1 restore [-Force] <archive.tar.gz.enc>'
    exit 0
}

function Find-LocalPython {
    $candidates = @(
        (Join-Path $repo '.venv\Scripts\python.exe'),
        (Join-Path $repo '.venv\bin\python'),
        'python',
        'python3'
    )
    foreach ($c in $candidates) {
        try {
            $cmdObj = Get-Command $c -ErrorAction Stop
            & $cmdObj.Source -c 'import cryptography' *> $null
            if ($LASTEXITCODE -eq 0) { return $cmdObj.Source }
        } catch { }
    }
    return $null
}

$pyArgs = @('-m', 'app.recovery_kit', $Command)
switch ($Command) {
    'create' {
        $pyArgs += @('--home', $mhHome)
        if ($Out) { $pyArgs += @('--out', $Out) }
    }
    'verify' {
        if (-not $Archive) { throw 'verify requires <archive.tar.gz.enc>' }
        $pyArgs += $Archive
    }
    'restore' {
        if (-not $Archive) { throw 'restore requires <archive.tar.gz.enc>' }
        $pyArgs += @('--home', $mhHome)
        if ($Force) { $pyArgs += '--force' }
        $pyArgs += $Archive
    }
    default { throw "unknown command: $Command (use create, verify, restore)" }
}

$localPy = if ($env:MEDIAHUB_RECOVERY_USE_DOCKER -ne '1') { Find-LocalPython } else { $null }
if ($localPy) {
    $prevPyPath = $env:PYTHONPATH
    try {
        $env:PYTHONPATH = if ($prevPyPath) { "$repo;$prevPyPath" } else { $repo }
        $env:MEDIAHUB_HOME = $mhHome
        & $localPy @pyArgs
        exit $LASTEXITCODE
    } finally {
        $env:PYTHONPATH = $prevPyPath
    }
}

# Docker fallback (zero host dependencies beyond Docker).
docker image inspect mediahub-dashboard:local *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Building mediahub-dashboard:local...'
    docker build -t mediahub-dashboard:local -f (Join-Path $repo 'compose\dashboard\Dockerfile') $repo
    if ($LASTEXITCODE -ne 0) { throw 'docker build failed' }
}

New-Item -ItemType Directory -Path $mhHome -Force | Out-Null
$dockerArgs = @('run', '--rm')
if (-not $env:RECOVERY_PASSPHRASE_FILE) { $dockerArgs += '-it' }
else {
    $passAbs = (Resolve-Path $env:RECOVERY_PASSPHRASE_FILE).Path
    $dockerArgs += @('-v', "${passAbs}:/tmp/mh-passphrase:ro", '-e', 'RECOVERY_PASSPHRASE_FILE=/tmp/mh-passphrase')
}
$dockerArgs += @('-v', "${mhHome}:/mh-home")

switch ($Command) {
    'create' {
        if ($Out) {
            $outParent = Split-Path ([System.IO.Path]::GetFullPath($Out)) -Parent
            $outBase = Split-Path $Out -Leaf
            New-Item -ItemType Directory -Path $outParent -Force | Out-Null
            $dockerArgs += @('-v', "${outParent}:/work", '--entrypoint', 'python', 'mediahub-dashboard:local',
                '-m', 'app.recovery_kit', 'create', '--home', '/mh-home', '--out', "/work/$outBase")
        } else {
            $dockerArgs += @('--entrypoint', 'python', 'mediahub-dashboard:local',
                '-m', 'app.recovery_kit', 'create', '--home', '/mh-home')
        }
    }
    'verify' {
        $archAbs = (Resolve-Path $Archive).Path
        $archDir = Split-Path $archAbs -Parent
        $archBase = Split-Path $archAbs -Leaf
        $dockerArgs += @('-v', "${archDir}:/work:ro", '--entrypoint', 'python', 'mediahub-dashboard:local',
            '-m', 'app.recovery_kit', 'verify', "/work/$archBase")
    }
    'restore' {
        $archAbs = (Resolve-Path $Archive).Path
        $archDir = Split-Path $archAbs -Parent
        $archBase = Split-Path $archAbs -Leaf
        $dockerArgs += @('-v', "${archDir}:/work:ro", '--entrypoint', 'python', 'mediahub-dashboard:local',
            '-m', 'app.recovery_kit', 'restore', '--home', '/mh-home')
        if ($Force) { $dockerArgs += '--force' }
        $dockerArgs += "/work/$archBase"
    }
}

& docker @dockerArgs
exit $LASTEXITCODE
