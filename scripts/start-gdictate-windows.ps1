param()

$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$python = & (Join-Path $PSScriptRoot "resolve-python.ps1")
$bridge = Join-Path $PSScriptRoot "chatgpt-transcribe-connect.ps1"
$npm = (Get-Command npm.cmd -CommandType Application -ErrorAction Stop).Source
$cargoBin = Join-Path $env:USERPROFILE ".cargo\bin"

Push-Location $projectRoot
try {
  & $python gdictate.py --engine chatgpt --save-settings
  if ($LASTEXITCODE -ne 0) { throw "Could not select the ChatGPT engine" }
  try {
    Invoke-RestMethod -Uri "http://127.0.0.1:37182/v1/status" -TimeoutSec 2 | Out-Null
  } catch {
    & $bridge start
  }

  if (Test-Path -LiteralPath $cargoBin) { $env:PATH = "$cargoBin;$env:PATH" }
  & $npm run tauri:dev
  exit $LASTEXITCODE
} finally {
  Pop-Location
}
