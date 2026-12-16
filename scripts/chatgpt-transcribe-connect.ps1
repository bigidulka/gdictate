param(
  [Parameter(Position = 0)]
  [ValidateSet("pair", "start", "stop", "status")]
  [string]$Command = "status"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
switch ($Command) {
  "pair" {
    # A new one-time code requires a fresh bridge process.  The stop script
    # verifies the PID belongs to this bridge before terminating anything.
    & (Join-Path $PSScriptRoot "stop-chatgpt-bridge.ps1")
    & (Join-Path $PSScriptRoot "start-chatgpt-bridge.ps1") -Pair
  }
  "start" {
    & (Join-Path $PSScriptRoot "start-chatgpt-bridge.ps1")
  }
  "stop" {
    & (Join-Path $PSScriptRoot "stop-chatgpt-bridge.ps1")
  }
  "status" {
    try {
      $status = Invoke-RestMethod -Uri "http://127.0.0.1:37182/v1/status" -TimeoutSec 2
      $status | ConvertTo-Json -Compress
    } catch {
      Write-Error "ChatGPT bridge is not running on 127.0.0.1:37182"
    }
  }
}
