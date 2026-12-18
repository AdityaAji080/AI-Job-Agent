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
foreach ($tool in "git", "python") {
  if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not installed or not on PATH." }
}
function Sync-Repo($repo, $dir) {
  if (Test-Path (Join-Path $dir ".git")) { git -C $dir pull --ff-only }
  else { git clone "https://github.com/$repo.git" $dir }
}
Sync-Repo $CodeRepo (Join-Path $root "code")
Sync-Repo $DataRepo (Join-Path $root "data")

$venv = Join-Path $root "venv"
if (-not (Test-Path $venv)) { python -m venv $venv }
$py = Join-Path $venv "Scripts\python.exe"
& $py -m pip install --upgrade pip | Out-Null
& $py -m pip install -r (Join-Path $root "code\requirements.txt") playwright
& $py -m playwright install chromium

@{ data_repo = $DataRepo; code_repo = $CodeRepo } | ConvertTo-Json | Set-Content (Join-Path $root "runner.json")

if ($Schedule) {
  $script = Join-Path $root "code\runner\run-applications.ps1"
  $action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$script`" -Submit"
  $trigger = New-ScheduledTaskTrigger -Daily -At $At
  $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 2)
  $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive
  Register-ScheduledTask -TaskName "Job agent: apply" -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Force | Out-Null
  Write-Host "Scheduled task 'Job agent: apply' runs daily at $At while you're logged on."
}
Write-Host "Done. Try a dry run (nothing is sent):"
Write-Host "  powershell -ExecutionPolicy Bypass -File `"$root\code\runner\run-applications.ps1`""
