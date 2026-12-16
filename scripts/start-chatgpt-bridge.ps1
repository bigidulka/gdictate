param(
  [switch]$Pair,
  [switch]$Foreground
)

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = & (Join-Path $PSScriptRoot "resolve-python.ps1")

$stateDir = Join-Path $env:LOCALAPPDATA "gdictate"
$logDir = Join-Path $stateDir "logs"
$pidFile = Join-Path $stateDir "chatgpt-bridge.pid"
New-Item -ItemType Directory -Force -Path $stateDir, $logDir | Out-Null

if (Test-Path -LiteralPath $pidFile) {
  $existingPid = [int](Get-Content -LiteralPath $pidFile -Raw)
  $existing = Get-CimInstance Win32_Process -Filter "ProcessId=$existingPid" -ErrorAction SilentlyContinue
  if ($existing -and $existing.CommandLine -match '(?:^|\s)-m\s+gdictate_core\.chatgpt_bridge(?:\s|$)') {
    throw "ChatGPT bridge is already running (PID $existingPid). Use scripts\\stop-chatgpt-bridge.ps1 first."
  }
  Remove-Item -LiteralPath $pidFile -Force
}

# Keep one-time pairing codes out of persistent logs.
if ($Foreground -or $Pair) {
  $arguments = @("-m", "gdictate_core.chatgpt_bridge", "--pid-file", $pidFile)
  if ($Pair) { $arguments += "--pair" }
  Push-Location $projectRoot
  try { & $python @arguments; exit $LASTEXITCODE } finally { Pop-Location }
}

# Start-Process joins arguments with spaces. Preserve quoted user paths.
$arguments = '-m gdictate_core.chatgpt_bridge --pid-file "' + $pidFile + '"'
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$outLog = Join-Path $logDir "chatgpt-bridge-$stamp.out.log"
$errLog = Join-Path $logDir "chatgpt-bridge-$stamp.err.log"
$process = Start-Process -FilePath $python -ArgumentList $arguments -WorkingDirectory $projectRoot -RedirectStandardOutput $outLog -RedirectStandardError $errLog -WindowStyle Hidden -PassThru
for ($i = 0; $i -lt 50; $i++) {
  if ($process.HasExited) { throw "Bridge exited during startup. See $errLog" }
  if (Test-Path -LiteralPath $pidFile) {
    try {
      $status = Invoke-RestMethod -Uri "http://127.0.0.1:37182/v1/status" -TimeoutSec 1
      if ($status.loopback -and -not $process.HasExited) {
        Write-Host "ChatGPT bridge started on http://127.0.0.1:37182 (PID $($process.Id))"
        return
      }
    } catch { }
  }
  Start-Sleep -Milliseconds 100
}
throw "Bridge did not become ready. See $errLog"
