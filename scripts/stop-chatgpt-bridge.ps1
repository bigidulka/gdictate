$ErrorActionPreference = "Stop"
$pidFile = Join-Path $env:LOCALAPPDATA "gdictate\chatgpt-bridge.pid"
if (-not (Test-Path -LiteralPath $pidFile)) { Write-Host "ChatGPT bridge is not running."; exit 0 }

$targetPid = [int](Get-Content -LiteralPath $pidFile -Raw)
$process = Get-CimInstance Win32_Process -Filter "ProcessId=$targetPid" -ErrorAction SilentlyContinue
if ($process -and $process.CommandLine -match '(?:^|\s)-m\s+gdictate_core\.chatgpt_bridge(?:\s|$)') {
  Stop-Process -Id $targetPid
  Write-Host "ChatGPT bridge stopped (PID $targetPid)."
} elseif ($process) {
  throw "PID file does not identify a gdictate bridge; refusing to stop PID $targetPid."
}
Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
