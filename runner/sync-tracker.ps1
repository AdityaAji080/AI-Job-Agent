# Syncs the tracker page with your data repo from this PC (see jobagent/page_sync.py).
# The page's Sync button runs this in its desktop app:
#
#   sync-tracker.ps1 -In page-sync-in.json -Out page-sync-out.json
#
# Exit code 2: an application run (or another sync) is going, so nothing was done.
param([Parameter(Mandatory = $true)][string]$In, [Parameter(Mandatory = $true)][string]$Out)
$ErrorActionPreference = "Stop"
$root = Join-Path $env:USERPROFILE "job-agent"
$py = Join-Path $root "venv\Scripts\python.exe"
$code = Join-Path $root "code"

# The same lock as run-applications.ps1: both write the data repo.
$lock = Join-Path $root "run.lock"
if (Test-Path $lock) {
  $other = Get-Content $lock -ErrorAction SilentlyContinue
  if ($other -and (Get-Process -Id $other -ErrorAction SilentlyContinue)) {
    Write-Output "Another run is still going (process $other)."
    exit 2
  }
}
Set-Content -Path $lock -Value $PID
$failed = 1
try {
  $ErrorActionPreference = "Continue"   # git and python report their own problems
  git -C $code fetch --quiet origin main
  git -C $code checkout --quiet -B main origin/main
  $env:JOBAGENT_HOME = Join-Path $root "data"
  Push-Location $code
  try { & $py -m jobagent.page_sync $In $Out; $failed = $LASTEXITCODE } finally { Pop-Location }
} finally { Remove-Item $lock -ErrorAction SilentlyContinue }
exit $failed
