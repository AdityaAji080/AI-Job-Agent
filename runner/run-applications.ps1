# Runs the application runner on this PC (see setup-windows.ps1).
#
#   run-applications.ps1            dry run: fills and photographs the forms, sends nothing
#   run-applications.ps1 -Submit    sends every approved application that passes all checks
#
# A visible browser opens. When a job stops (a captcha, a field that didn't take), its form
# stays open for -WaitMinutes for you to finish and submit; the runner notices the site's
# confirmation and records it. Results are pushed to your data repo, so the tracker page
# shows them after the next sync.
param([switch]$Submit, [int]$Max = 15, [int]$WaitMinutes = 10, [string[]]$Job = @())
$ErrorActionPreference = "Stop"
$root = Join-Path $env:USERPROFILE "job-agent"
$py = Join-Path $root "venv\Scripts\python.exe"
$code = Join-Path $root "code"
$data = Join-Path $root "data"
$log = Join-Path $root ("runner-" + (Get-Date -Format "yyyy-MM-dd") + ".log")

git -C $code pull --ff-only --quiet
git -C $data pull --rebase --quiet

$env:JOBAGENT_HOME = $data
$cli = @("-m", "jobagent.apply", "run", "--show", "--wait", $WaitMinutes, "--max", $Max,
          "--profile", (Join-Path $root "browser"))
if ($Submit) { $cli += "--submit" }
foreach ($j in $Job) { $cli += @("--job", $j) }
Push-Location $code
$ErrorActionPreference = "Continue"   # the runner reports its own problems
try { & $py @cli | Tee-Object -FilePath $log -Append } finally { Pop-Location }

git -C $data add data/runs data/packets data/jobs.csv
git -C $data diff --cached --quiet
if ($LASTEXITCODE -ne 0) {
  $what = if ($Submit) { "Applications sent" } else { "Runner dry run" }
  git -C $data commit --quiet -m "$what $(Get-Date -Format 'yyyy-MM-dd') (this PC)"
  git -C $data pull --rebase --quiet
  git -C $data push --quiet
}
