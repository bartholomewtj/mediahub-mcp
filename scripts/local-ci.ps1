<#
.SYNOPSIS
  Local CI merge gate for MediaHub (mirrors .github/workflows/ci.yml).
  Runs ruff, Windows pytest, Linux Docker pytest (clean git clone inside cached image),
  all 5 docker compose config variants, and bash -n syntax checks.

.EXAMPLE
  pwsh -NoProfile -File scripts/local-ci.ps1
  pwsh -NoProfile -File scripts/local-ci.ps1 -All
#>
param(
  [switch]$All,
  [switch]$RebuildImage
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo

$sha = (git rev-parse HEAD).Trim()
$shortSha = $sha.Substring(0, 7)
$dirty = git status --porcelain
if ($dirty) {
  Write-Warning "Working tree has uncommitted changes; Docker Linux job tests committed HEAD ($shortSha)."
}

# 1. Ensure Windows .venv has test + lint deps (needed for both docs-only checks and full runs)
$venvPy = Join-Path $repo ".venv\Scripts\python.exe"
$venvRuff = Join-Path $repo ".venv\Scripts\ruff.exe"
if (-not (Test-Path $venvPy)) {
  Write-Host "Creating .venv..."
  python -m venv .venv
}
& $venvPy -c "import pytest, pytest_asyncio, xdist, yaml, typesafe, mcp" 2>$null
if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvRuff)) {
  Write-Host "Installing Windows test & lint deps into .venv..."
  & $venvPy -m pip install -q -r requirements.txt pytest pytest-asyncio pytest-xdist pyyaml ruff
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

# Docs-only fast path (unless -All): pure markdown outside executable skill/compose/templates trees.
# Still runs playbook and repository-hygiene test suites when present so docs cannot break invariants.
if (-not $All) {
  $changed = @(git diff --name-only origin/main...HEAD 2>$null)
  if ($changed.Count -gt 0) {
    $nonDoc = $changed | Where-Object {
      ($_ -notmatch '\.md$') -or ($_ -match '^(skill|compose|templates)/')
    }
    if ($nonDoc.Count -eq 0) {
      Write-Host "Docs-only fast path ($shortSha): $($changed.Count) markdown file(s) changed; running doc & hygiene checks..."
      $docTests = @("tests/test_playbooks.py")
      $docTests += @(Get-ChildItem (Join-Path $repo "tests") -Filter "test_*pub*.py" -ErrorAction SilentlyContinue | ForEach-Object { "tests/$($_.Name)" })
      $docOut = & $venvPy -m pytest -q @docTests
      $docRc = $LASTEXITCODE
      $docOut | Write-Host
      if ($docRc -ne 0) { exit $docRc }
      $docSummary = ($docOut | Select-Object -Last 1).ToString().Trim()
      Write-Host "CI SUMMARY ($sha): docs-only fast path PASS ($docSummary; full Linux/compose suites skipped)"
      exit 0
    }
  }
}

# 2. Windows ruff
Write-Host "`n=== [1/5] ruff check (Windows) ==="
& $venvRuff check .
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

# 3. Windows pytest
Write-Host "`n=== [2/5] pytest (Windows) ==="
$winOut = & $venvPy -m pytest -q -n 6 --dist worksteal
$winRc = $LASTEXITCODE
$winOut | Write-Host
if ($winRc -ne 0) { exit $winRc }
$winSummary = ($winOut | Select-Object -Last 1).ToString().Trim()

# 4. Build/reuse cached Linux Docker CI image keyed by requirements.txt + Dockerfile.ci hash
$h1 = (Get-FileHash (Join-Path $repo "requirements.txt") -Algorithm SHA256).Hash.Substring(0, 8)
$h2 = (Get-FileHash (Join-Path $repo "scripts\Dockerfile.ci") -Algorithm SHA256).Hash.Substring(0, 8)
$imageTag = "mediahub-ci:py312-$h1-$h2"

$existing = docker images -q $imageTag 2>$null
if ($RebuildImage -or -not $existing) {
  Write-Host "`n=== Building cached Docker CI image $imageTag ==="
  docker build -f scripts/Dockerfile.ci -t $imageTag .
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
  Write-Host "`n=== Reusing cached Docker CI image $imageTag ==="
}

# 5. Linux ruff + pytest + bash -n inside clean clone from a temp git bundle
# (works identically from both main checkouts and git worktrees, and guarantees clean Linux LF)
Write-Host "`n=== [3/5] ruff + pytest + bash -n (Linux Docker) ==="
$tmpBundle = Join-Path ([System.IO.Path]::GetTempPath()) ("mh-ci-" + [guid]::NewGuid().ToString("N") + ".bundle")
git bundle create $tmpBundle HEAD | Out-Null
if ($LASTEXITCODE -ne 0) { throw "git bundle create failed." }
try {
  $linuxScript = @'
set -euo pipefail
git clone --quiet /repo.bundle /tmp/repo
cd /tmp/repo
git checkout --quiet "$TARGET_SHA"
ruff check .
python -m pytest -q -n 4 --dist worksteal
find . -name '*.sh' -not -path './.git/*' -print0 | xargs -0 -n1 bash -n
echo "LINUX_OK"
'@ -replace "`r`n", "`n"

  $linuxOut = docker run --rm `
    -e "TARGET_SHA=$sha" `
    -v "${tmpBundle}:/repo.bundle:ro" `
    $imageTag `
    bash -c $linuxScript
  $linuxRc = $LASTEXITCODE
  $linuxOut | Write-Host
  if ($linuxRc -ne 0) { exit $linuxRc }
  $linuxPytestLine = ($linuxOut | Where-Object { $_ -match 'passed' } | Select-Object -Last 1)
} finally {
  Remove-Item -LiteralPath $tmpBundle -Force -ErrorAction SilentlyContinue
}

# 6. All 5 compose variants via host Docker + Git Bash (avoid WSL system32\bash.exe)
Write-Host "`n=== [4/5] docker compose config (5 variants) ==="
$gitBash = @("C:\Program Files\Git\bin\bash.exe", "C:\Program Files\Git\usr\bin\bash.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $gitBash) { $gitBash = "bash" }
$variants = @("full", "core", "full-vpn", "full-cloud", "full-vpn-cloud")
foreach ($v in $variants) {
  $tmpHome = Join-Path ([System.IO.Path]::GetTempPath()) ("mh-ci-" + [guid]::NewGuid().ToString("N"))
  New-Item -ItemType Directory -Force $tmpHome | Out-Null
  try {
    Copy-Item (Join-Path $repo "compose\stack.env.example") (Join-Path $tmpHome "stack.env")
    New-Item -ItemType File -Force (Join-Path $tmpHome "secrets.env") | Out-Null
    New-Item -ItemType File -Force (Join-Path $tmpHome "vpn.env") | Out-Null
    New-Item -ItemType File -Force (Join-Path $tmpHome "rclone.conf") | Out-Null
    $extra = @("", "MEDIA_ROOT=/tmp/media")
    switch ($v) {
      "full" { $extra += "MEDIAHUB_STACK=full" }
      "core" { $extra += "MEDIAHUB_STACK=core" }
      "full-vpn" { $extra += @("MEDIAHUB_STACK=full", "MEDIAHUB_VPN=gluetun", "VPN_SERVICE_PROVIDER=mullvad") }
      "full-cloud" { $extra += @("MEDIAHUB_STACK=full", "MEDIAHUB_CLOUD=rclone", "CLOUD_MOUNT_DIR=/tmp/media-mount") }
      "full-vpn-cloud" { $extra += @("MEDIAHUB_STACK=full", "MEDIAHUB_VPN=gluetun", "VPN_SERVICE_PROVIDER=mullvad", "MEDIAHUB_CLOUD=rclone", "CLOUD_MOUNT_DIR=/tmp/media-mount") }
    }
    Add-Content (Join-Path $tmpHome "stack.env") $extra
    $env:MEDIAHUB_HOME = $tmpHome
    & $gitBash compose/mh.sh config --quiet
    if ($LASTEXITCODE -ne 0) { throw "compose config failed for variant $v" }
    Write-Host "  ok: $v"
  } finally {
    Remove-Item Env:\MEDIAHUB_HOME -ErrorAction SilentlyContinue
    Remove-Item -Recurse -Force $tmpHome -ErrorAction SilentlyContinue
  }
}

Write-Host "`n=== [5/5] Summary (commit $sha) ==="
Write-Host "- ruff (Windows & Linux): PASS"
Write-Host "- pytest (Windows): PASS ($winSummary)"
Write-Host "- pytest (Linux Docker $imageTag): PASS ($linuxPytestLine)"
Write-Host "- compose config (5 variants): PASS"
Write-Host "- bash -n (all *.sh): PASS"
