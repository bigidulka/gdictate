param(
  [switch]$InstallSystem,
  [switch]$NoGui,
  [switch]$WithBatch
)

$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

function Write-Step($Text) {
  Write-Host "==> $Text"
}

if ($InstallSystem) {
  if (Get-Command winget -ErrorAction SilentlyContinue) {
    Write-Step "Installing system packages with winget"
    winget install --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
    winget install --id Google.Chrome --accept-source-agreements --accept-package-agreements
    if (-not $NoGui) {
      winget install --id OpenJS.NodeJS.LTS --accept-source-agreements --accept-package-agreements
      winget install --id Rustlang.Rustup --accept-source-agreements --accept-package-agreements
      winget install --id Microsoft.VisualStudio.2022.BuildTools --accept-source-agreements --accept-package-agreements
    }
  } else {
    Write-Warning "winget not found. Install Python 3, Chrome/Edge, Node.js, Rust, and Visual Studio Build Tools manually."
  }
} else {
  Write-Host "system packages not changed"
  Write-Host "to install OS deps:"
  Write-Host "  .\\scripts\\bootstrap-windows.ps1 -InstallSystem"
}

$python = & (Join-Path $PSScriptRoot "resolve-python.ps1")
Write-Step "Installing project dependencies into $python"
& $python -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "Python dependency installation failed" }
if ($WithBatch) {
  & $python -m pip install -r requirements-batch.txt
  if ($LASTEXITCODE -ne 0) { throw "Batch dependency installation failed" }
}

if (-not $NoGui) {
  if (Get-Command npm -ErrorAction SilentlyContinue) {
    Write-Step "Installing GUI deps"
    npm install
  } else {
    Write-Warning "npm not found; GUI deps skipped"
  }
}

& $python gdictate.py --capabilities

Write-Host ""
Write-Host "Speaker capture on Windows requires a recording endpoint: Stereo Mix, VB-CABLE, Virtual Audio Cable, or Voicemeeter."
