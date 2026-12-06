# Apply plex-cloud-safe.py to the plex volume: stop Plex, edit Preferences.xml, start Plex.
#
#   .\compose\scripts\plex-cloud-safe.ps1

[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
$mh = Join-Path $repo 'mh.ps1'
$script = Join-Path $PSScriptRoot 'plex-cloud-safe.py'
$prefs = '/config/Library/Application Support/Plex Media Server/Preferences.xml'

Push-Location $repo
try {
    & $mh stop plex | Out-Null
    docker run --rm -v mediahub_plex-config:/config -v "${script}:/plex-cloud-safe.py:ro" python:3.12-slim `
        python /plex-cloud-safe.py --prefs "$prefs"
    if ($LASTEXITCODE -ne 0) { throw 'plex-cloud-safe.py failed' }
} finally {
    & $mh start plex | Out-Null
    Pop-Location
}
