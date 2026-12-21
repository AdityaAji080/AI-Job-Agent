# Runs the application runner on this PC (see setup-windows.ps1).
#
#   run-applications.ps1            dry run: fills and photographs the forms, sends nothing
#   run-applications.ps1 -Submit    sends every approved application that passes all checks
#   ... -Approvals page-approvals.json   first applies approvals made on the tracker page
#                                         since the last sync (the page's Apply now button does this)
#
# A visible browser opens. When a job stops (a captcha, a field that didn't take), its form
# stays open for -WaitMinutes for you to finish and submit; the runner notices the site's
# confirmation and records it. Results are pushed to your data repo, so the tracker page
# shows them after the next sync.
param([switch]$Submit, [int]$Max = 15, [int]$WaitMinutes = 10, [string[]]$Job = @(), [string]$Approvals = "")
$ErrorActionPreference = "Stop"
$root = Join-Path $env:USERPROFILE "job-agent"
$py = Join-Path $root "venv\Scripts\python.exe"
$code = Join-Path $root "code"
$data = Join-Path $root "data"
$log = Join-Path $root ("runner-" + (Get-Date -Format "yyyy-MM-dd") + ".log")

# One run at a time: a second Apply now while one is running would send the same jobs twice.
$lock = Join-Path $root "run.lock"
if (Test-Path $lock) {
  $other = Get-Content $lock -ErrorAction SilentlyContinue
  if ($other -and (Get-Process -Id $other -ErrorAction SilentlyContinue)) {
    Write-Output "Another run is still going (process $other). Not starting a second one."
    exit 2
  }
}
Set-Content -Path $lock -Value $PID
try {

# Runs always use the merged code: a checkout left on a work branch would never get fixes.
git -C $code fetch --quiet origin main
git -C $code checkout --quiet -B main origin/main
git -C $data pull --rebase --quiet

$env:JOBAGENT_HOME = $data
# keyring holds the Workday password (added after setup on some PCs)
& $py -c "import keyring" 2>$null
if ($LASTEXITCODE -ne 0) { & $py -m pip install --quiet keyring | Out-Null }
$ErrorActionPreference = "Continue"   # from here the runner reports its own problems
if ($Approvals -and (Test-Path $Approvals)) {
    Push-Location $code
    try { & $py -m jobagent.tracker approvals $Approvals | Tee-Object -FilePath $log -Append } finally { Pop-Location }
    Remove-Item $Approvals -ErrorAction SilentlyContinue
}
$cli = @("-m", "jobagent.apply", "run", "--show", "--wait", $WaitMinutes, "--max", $Max,
          "--profile", (Join-Path $root "browser"))
if ($Submit) { $cli += "--submit" }
foreach ($j in $Job) { $cli += @("--job", $j) }
Push-Location $code
# 2>&1: errors go to the log too
try { & $py @cli 2>&1 | ForEach-Object { "$_" } | Tee-Object -FilePath $log -Append } finally { Pop-Location }

git -C $data add data/runs data/packets data/jobs.csv
if (Test-Path (Join-Path $data "data\forms")) { git -C $data add data/forms }
if (Test-Path (Join-Path $data "data\workday_accounts.json")) { git -C $data add data/workday_accounts.json }
if (Test-Path (Join-Path $data "data\workday_verify.json")) { git -C $data add data/workday_verify.json }
if (Test-Path (Join-Path $data "data\learned_answers.json")) { git -C $data add data/learned_answers.json }
git -C $data diff --cached --quiet
if ($LASTEXITCODE -ne 0) {
  $what = if ($Submit) { "Applications sent" } else { "Runner dry run" }
  git -C $data commit --quiet -m "$what $(Get-Date -Format 'yyyy-MM-dd') (this PC)"
  git -C $data pull --rebase --quiet
  git -C $data push --quiet
}

} finally { Remove-Item $lock -ErrorAction SilentlyContinue }
