# One-time setup of the application runner on a Windows PC.
#
#   powershell -ExecutionPolicy Bypass -File setup-windows.ps1 -DataRepo you/your-data-repo
#   powershell -ExecutionPolicy Bypass -File setup-windows.ps1 -DataRepo you/your-data-repo -Schedule
#
# It needs Python 3.11+ and Git for Windows installed (python and git on PATH). It:
#   1. clones (or updates) this code and your private data repo under %USERPROFILE%\job-agent
#      (Git asks you to sign in to GitHub once, for the private repo);
#   2. makes a Python environment with the runner's packages and its browser;
#   3. with -Schedule (once dry runs look right): registers a scheduled task, "Job agent:
#      apply", that runs run-applications.ps1 -Submit every day at -At (default 10:00),
#      only while you are logged on, so a captcha can be handed to you in a visible window.
# Run it again any time: it only updates what is there.
param(
  [Parameter(Mandatory = $true)][string]$DataRepo,
  [string]$CodeRepo = "AdityaAji080/AI-Job-Agent",
  [string]$At = "10:00",
  [switch]$Schedule
)
$ErrorActionPreference = "Stop"
$root = Join-Path $env:USERPROFILE "job-agent"
New-Item -ItemType Directory -Force -Path $root | Out-Null
if (-not (Get-Command git -ErrorAction SilentlyContinue)) { throw "Git is not installed: get Git for Windows (winget install Git.Git)." }
# A real Python, not the Microsoft Store placeholder in WindowsApps (which only opens the Store).
$python = $null
foreach ($cand in @("py -3", "python")) {
  $exe, $rest = $cand.Split(" ")
  $cmd = Get-Command $exe -ErrorAction SilentlyContinue
  if (-not $cmd -or $cmd.Source -like "*\WindowsApps\*") { continue }
  $ver = & $exe $rest -c "import sys; print(sys.version_info >= (3, 11))" 2>$null
  if ($ver -eq "True") { $python = $cand; break }
}
if (-not $python) {
  throw ("Python 3.11 or newer is not installed (the 'python' command may be the Microsoft Store placeholder). " +
         "Install it with: winget install Python.Python.3.12  (or from python.org, ticking 'Add python.exe to PATH'), " +
         "then open a new PowerShell window and run this again.")
}
function Sync-Repo($repo, $dir) {
  if (Test-Path (Join-Path $dir ".git")) { git -C $dir pull --ff-only }
  else { git clone "https://github.com/$repo.git" $dir }
}
Sync-Repo $CodeRepo (Join-Path $root "code")
Sync-Repo $DataRepo (Join-Path $root "data")

$venv = Join-Path $root "venv"
$py = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $py)) {
  if (Test-Path $venv) { Remove-Item -Recurse -Force $venv }   # left half-made by an earlier attempt
  $exe, $rest = $python.Split(" ")
  & $exe $rest -m venv $venv
  if (-not (Test-Path $py)) { throw "Couldn't create the Python environment in $venv." }
}
& $py -m pip install --upgrade pip | Out-Null
& $py -m pip install -r (Join-Path $root "code\requirements.txt") playwright
& $py -m playwright install chromium

# Workday jobs need an account at each employer; the runner makes them with your email and
# one password, kept in Windows Credential Manager (never in the data repo).
Push-Location (Join-Path $root "code")
try {
  $env:JOBAGENT_HOME = Join-Path $root "data"
  $have = & $py -c "from jobagent import config; from jobagent.cv.content import load_source; from jobagent.apply import workday; e=(load_source(config.CV_SOURCE_PATH).get('contact') or {}).get('email',''); print('yes' if e and workday.password(e) else 'no')"
  if ($have -ne "yes") { & $py -m jobagent.apply workday-password }
} finally { Pop-Location }

@{ data_repo = $DataRepo; code_repo = $CodeRepo } | ConvertTo-Json | Set-Content (Join-Path $root "runner.json")

if ($Schedule) {
  $script = Join-Path $root "code\runner\run-applications.ps1"
  $action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$script`" -Submit"
  $trigger = New-ScheduledTaskTrigger -Daily -At $At
  $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 2)
  $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive
  Register-ScheduledTask -TaskName "Job agent - apply" -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Force | Out-Null
  Write-Host "Scheduled task 'Job agent - apply' runs daily at $At while you're logged on."
}
Write-Host "Done. Try a dry run (nothing is sent):"
Write-Host "  powershell -ExecutionPolicy Bypass -File `"$root\code\runner\run-applications.ps1`""
