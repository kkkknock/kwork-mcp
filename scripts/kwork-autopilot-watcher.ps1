param(
  [switch]$RunOnce
)

$ErrorActionPreference = 'Continue'
$root = 'D:\studio\opencode-chat\work\kwork-mcp'
$python = Join-Path $root '.venv\Scripts\python.exe'
$logDir = Join-Path $root 'autopilot\logs'
if (-not (Test-Path $logDir)) {
  New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}
$log = Join-Path $logDir 'watcher.log'

function Write-Log([string]$msg) {
  $line = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss') + ' ' + $msg
  Add-Content -Path $log -Value $line -Encoding ASCII
}

function Invoke-Scan([string]$why) {
  Write-Log ("scan start: " + $why)
  try {
    Push-Location $root
    & $python -m autopilot scan --pages 31 --dry-run 2>&1 | Out-File -Append -FilePath $log -Encoding UTF8
    & $python -m autopilot queue --top 5 --dry-run 2>&1 | Out-File -Append -FilePath $log -Encoding UTF8
    Write-Log "scan done"
  } catch {
    Write-Log ("scan error: " + $_.Exception.Message)
    Write-Log ("scan error at: " + $_.InvocationInfo.PositionMessage)
  } finally {
    Pop-Location
  }
}

function Get-OpenCodeIds {
  try {
    return @(Get-Process -Name 'opencode-desktop' -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Id)
  } catch {
    return @()
  }
}

Invoke-Scan 'watcher start'
if ($RunOnce) { exit 0 }

$seen = @{}
foreach ($id in Get-OpenCodeIds) { $seen[[string]$id] = $true }
$last = Get-Date
Write-Log ("watcher running; opencode pids: " + (($seen.Keys) -join ','))

while ($true) {
  Start-Sleep -Seconds 5
  $now = Get-Date
  $elapsed = ($now - $last).TotalSeconds
  if ($elapsed -gt 90) {
    Write-Log ("resume detected after " + [int]$elapsed + "s")
    Invoke-Scan 'resume from sleep'
  }

  $ids = Get-OpenCodeIds
  $current = @{}
  foreach ($id in $ids) { $current[[string]$id] = $true }
  $newIds = @()
  foreach ($k in $current.Keys) {
    if (-not $seen.ContainsKey($k)) { $newIds += $k }
  }
  if ($newIds.Count -gt 0) {
    Write-Log ("opencode started: " + ($newIds -join ','))
    Invoke-Scan 'opencode started'
  }
  $seen = $current
  $last = Get-Date
}
