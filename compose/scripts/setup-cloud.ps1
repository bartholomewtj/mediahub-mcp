# Interactive setup and safe OAuth reconnect for <MEDIAHUB_HOME>\rclone.conf (Google Drive + rclone crypt).
# Runs inside mediahub-cloud:local so rclone does not need to be installed on Windows.
# Secrets stay strictly in <MEDIAHUB_HOME>\rclone.conf (never written to the repo, never printed).
#
#   .\compose\scripts\setup-cloud.ps1
#   .\compose\scripts\setup-cloud.ps1 -Scope drive.file -RemoteFolder mediahub-vault
#   .\compose\scripts\setup-cloud.ps1 -Reconnect

[CmdletBinding()]
param(
    [switch]$Reconnect,
    [string]$Scope = 'drive.file',
    [string]$RemoteFolder = 'mediahub-vault',
    [string]$RawName = 'gdrive',
    [string]$CryptName = 'gdrive_crypt'
)

$ErrorActionPreference = 'Stop'
$mhHome = if ($env:MEDIAHUB_HOME) { $env:MEDIAHUB_HOME } else { Join-Path $HOME '.mediahub' }
$confPath = Join-Path $mhHome 'rclone.conf'
New-Item -ItemType Directory -Path $mhHome -Force | Out-Null
$repo = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent

function Write-OAuthNote {
    Write-Host ''
    Write-Host 'NOTE (Google OAuth — prevent 7-day token expiry):' -ForegroundColor Yellow
    Write-Host '  In Google Cloud Console -> Google Auth Platform -> Audience (OAuth consent screen),'
    Write-Host '  switch Publishing status from "Testing" to "In production".'
    Write-Host '  - Leaving an app in "Testing" causes Google to revoke OAuth tokens every 7 days.'
    Write-Host '  - Switching to "In production" (with scope drive.file) makes tokens long-lived and'
    Write-Host '    does NOT require Google app verification for personal use (click "Advanced ->'
    Write-Host '    Go to <app> (unsafe)" once during browser sign-in).'
    Write-Host ''
}

function Ensure-CloudImage {
    docker image inspect mediahub-cloud:local *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'Building mediahub-cloud:local...'
        docker build -t mediahub-cloud:local (Join-Path $repo 'compose\cloud')
        if ($LASTEXITCODE -ne 0) { throw 'docker build failed' }
    }
}

# Extract normalized INI section lines (never printed) for crypt-key invariance checks.
function Get-SectionLines([string]$path, [string]$section) {
    $lines = [System.Collections.Generic.List[string]]::new()
    $inSec = $false
    $target = "[$section]"
    foreach ($raw in Get-Content $path) {
        $line = $raw.TrimEnd("`r")
        if ($line -match '^\[.*\]$') {
            $inSec = ($line -eq $target)
            continue
        }
        if ($inSec -and $line.Trim().Length -gt 0) {
            $lines.Add($line)
        }
    }
    return ($lines -join "`n")
}

function Test-CryptSectionHasPassword([string]$sectionText) {
    return ($sectionText -match '(?m)^\s*password\s*=')
}

if ($Reconnect) {
    Write-Host ''
    Write-Host "=== MediaHub Cloud OAuth Reconnect ($RawName -> $CryptName) ===" -ForegroundColor Cyan
    if (-not (Test-Path $confPath) -or (Get-Item $confPath).Length -eq 0) {
        throw "$confPath does not exist or is empty. Run setup-cloud.ps1 without -Reconnect first."
    }

    $beforeCrypt = Get-SectionLines $confPath $CryptName
    if (-not (Test-CryptSectionHasPassword $beforeCrypt)) {
        throw "[$CryptName] section with crypt password not found in $confPath."
    }

    Write-OAuthNote
    Ensure-CloudImage

    $backupPath = "$confPath.bak-$(Get-Date -Format 'yyyyMMdd-HHmmss')"
    Copy-Item $confPath $backupPath -Force
    Write-Host "Backed up existing config to: $backupPath"

    $tmpDir = Join-Path $env:TEMP ('mh-rclone-reauth-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory -Path $tmpDir -Force | Out-Null
    try {
        $tmpConf = Join-Path $tmpDir 'rclone.conf'
        Copy-Item $confPath $tmpConf -Force

        Write-Host ''
        Write-Host "Step 1/2: Refreshing OAuth token for '${RawName}:' (crypt keys will NOT be touched)..." -ForegroundColor Yellow
        Write-Host "If prompted to refresh the token and use a web browser, answer 'y', then open the http://127.0.0.1:53682/auth?... link."
        Write-Host ''

        docker run --rm -it -p 127.0.0.1:53682:53683 `
            -e "RAW_NAME=$RawName" `
            -v "${tmpDir}:/out" `
            --entrypoint bash mediahub-cloud:local -c '
                set -euo pipefail
                socat TCP-LISTEN:53683,bind=0.0.0.0,reuseaddr,fork TCP:127.0.0.1:53682 &
                SOCAT_PID=$!
                trap "kill $SOCAT_PID 2>/dev/null || true" EXIT
                rclone --config /out/rclone.conf config reconnect "${RAW_NAME}:"
            '
        if ($LASTEXITCODE -ne 0) { throw 'rclone config reconnect failed' }

        Write-Host ''
        Write-Host 'Step 2/2: Verifying crypt keys are unchanged and remote decrypts cleanly...' -ForegroundColor Yellow
        $afterCrypt = Get-SectionLines $tmpConf $CryptName
        if ($beforeCrypt -cne $afterCrypt -or -not (Test-CryptSectionHasPassword $afterCrypt)) {
            throw "[$CryptName] section changed unexpectedly! Existing $confPath was NOT overwritten (backup: $backupPath)."
        }

        docker run --rm -v "${tmpConf}:/rclone.conf:ro" --entrypoint rclone mediahub-cloud:local `
            --config /rclone.conf lsf "${CryptName}:" *> $null
        if ($LASTEXITCODE -ne 0) {
            throw "Verification failed: could not list decrypted remote '${CryptName}:'. Existing $confPath was NOT overwritten (backup: $backupPath)."
        }

        Copy-Item $tmpConf $confPath -Force
    } finally {
        Remove-Item -Recurse -Force $tmpDir -ErrorAction SilentlyContinue
    }

    Write-Host ''
    Write-Host "Done! Refreshed OAuth token in $confPath (crypt keys verified unchanged)." -ForegroundColor Green
    Write-Host 'IMPORTANT: Cycle the full stack so all :rslave FUSE mounts rebind cleanly:' -ForegroundColor Yellow
    Write-Host '  .\compose\mh.ps1 down; .\compose\mh.ps1 up -d'
    exit 0
}

if (Test-Path $confPath) {
    Write-Host "$confPath already exists."
    Write-Host 'Tip: if you only need to refresh an expired OAuth token without changing crypt keys, cancel and run:' -ForegroundColor Yellow
    Write-Host '  .\compose\scripts\setup-cloud.ps1 -Reconnect'
    $ans = Read-Host "Overwrite existing $confPath? (y/N)"
    if ($ans -notin 'y', 'Y', 'yes', 'YES') {
        Write-Host 'Aborted; existing rclone.conf left untouched.'
        exit 0
    }
}

Write-Host ''
Write-Host '=== MediaHub Cloud Setup (Google Drive + rclone crypt) ===' -ForegroundColor Cyan
Write-Host "Scope:  $Scope (rclone can only see files created by this OAuth Client ID)"
Write-Host "Target: $confPath"
Write-OAuthNote

$clientId = (Read-Host 'Google Cloud OAuth Client ID').Trim()
$secretSec = Read-Host 'Google Cloud OAuth Client Secret' -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secretSec)
try { $clientSecret = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr).Trim() } finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
}
if (-not $clientId -or -not $clientSecret) {
    throw 'Both Client ID and Client Secret are required.'
}

Ensure-CloudImage

$tmpDir = Join-Path $env:TEMP ('mh-rclone-auth-' + [guid]::NewGuid().ToString('N').Substring(0, 8))
New-Item -ItemType Directory -Path $tmpDir -Force | Out-Null

try {
    Write-Host ''
    Write-Host 'Step 1/3: Generating random rclone crypt keys...' -ForegroundColor Yellow
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $b1 = New-Object byte[] 32; $b2 = New-Object byte[] 32
    $rng.GetBytes($b1); $rng.GetBytes($b2)
    $rawPw1 = [Convert]::ToBase64String($b1)
    $rawPw2 = [Convert]::ToBase64String($b2)
    $obsPw1 = (docker run --rm --entrypoint rclone mediahub-cloud:local obscure $rawPw1).Trim()
    $obsPw2 = (docker run --rm --entrypoint rclone mediahub-cloud:local obscure $rawPw2).Trim()
    if (-not $obsPw1 -or -not $obsPw2) { throw 'Failed to generate obscured crypt keys.' }

    $envFile = Join-Path $tmpDir 'auth.env'
    @(
        "CLIENT_ID=$clientId"
        "CLIENT_SECRET=$clientSecret"
        "SCOPE=$Scope"
        "RAW_NAME=$RawName"
        "CRYPT_NAME=$CryptName"
        "REMOTE_FOLDER=$RemoteFolder"
        "OBS_PW1=$obsPw1"
        "OBS_PW2=$obsPw2"
    ) | Set-Content -Encoding Ascii $envFile

    Write-Host ''
    Write-Host 'Step 2/3: Open the http://127.0.0.1:53682/auth?... link printed below in your browser and click Allow.' -ForegroundColor Yellow
    Write-Host ''

    # socat bridges Docker port 53683 (published as host 127.0.0.1:53682) to rclone's loopback listener 127.0.0.1:53682.
    docker run --rm -it -p 127.0.0.1:53682:53683 `
        --env-file $envFile `
        -v "${tmpDir}:/out" `
        --entrypoint bash mediahub-cloud:local -c '
            set -euo pipefail
            socat TCP-LISTEN:53683,bind=0.0.0.0,reuseaddr,fork TCP:127.0.0.1:53682 &
            SOCAT_PID=$!
            trap "kill $SOCAT_PID 2>/dev/null || true" EXIT
            printf "n\nn\nn\n" | rclone --config /out/rclone.conf config create "$RAW_NAME" drive \
                client_id "$CLIENT_ID" \
                client_secret "$CLIENT_SECRET" \
                scope "$SCOPE" \
                config_is_local true
            rclone --config /out/rclone.conf config create "$CRYPT_NAME" crypt \
                remote "${RAW_NAME}:${REMOTE_FOLDER}" \
                filename_encryption standard \
                directory_name_encryption true \
                password "$OBS_PW1" \
                password2 "$OBS_PW2" \
                --no-obscure
        '
    if ($LASTEXITCODE -ne 0) { throw 'rclone config create failed' }
    Copy-Item (Join-Path $tmpDir 'rclone.conf') $confPath -Force
} finally {
    Remove-Item -Recurse -Force $tmpDir -ErrorAction SilentlyContinue
}

Write-Host ''
Write-Host 'Step 3/3: Verifying drive.file isolation and encrypted remote...' -ForegroundColor Yellow
$existing = docker run --rm -v "${confPath}:/rclone.conf:ro" --entrypoint rclone mediahub-cloud:local `
    --config /rclone.conf lsf "${RawName}:"
if ($LASTEXITCODE -ne 0) { throw 'Verification failed: could not list remote' }
$count = @($existing | Where-Object { $_ -and $_.Trim() }).Count
Write-Host "Visible items in Drive root via '$Scope': $count (0 confirms personal Drive files are invisible to rclone)" -ForegroundColor Green

docker run --rm -v "${confPath}:/rclone.conf:ro" --entrypoint rclone mediahub-cloud:local `
    --config /rclone.conf mkdir "${CryptName}:Shows"
if ($LASTEXITCODE -ne 0) { throw 'Verification failed: could not create encrypted folder' }

Write-Host ''
Write-Host "Done! Saved encrypted rclone config to: $confPath" -ForegroundColor Green
Write-Host 'IMPORTANT: Back up your keys offline now with:' -ForegroundColor Yellow
Write-Host '  .\compose\mh.ps1 recovery-kit create'
Write-Host 'Losing rclone.conf crypt keys or deleting the Google Cloud OAuth Client ID makes cloud files unreadable.' -ForegroundColor Yellow
