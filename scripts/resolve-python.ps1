# Match the Tauri launcher first. Resolve py.exe to the real interpreter
# so the background bridge PID belongs to Python, not the launcher.
$ErrorActionPreference = "Stop"
foreach ($path in @(
  (Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"),
  (Join-Path $env:LOCALAPPDATA "Programs\Python\Python312\python.exe")
)) {
  if (Test-Path -LiteralPath $path -PathType Leaf) { return (Resolve-Path -LiteralPath $path).Path }
}
foreach ($name in "python.exe", "py.exe") {
  $command = Get-Command $name -CommandType Application -ErrorAction SilentlyContinue
  if ($command) {
    $path = & $command.Source -c "import sys; print(sys.executable)"
    if ($LASTEXITCODE -eq 0 -and $path) { return $path }
  }
}
throw "Install Python 3.12 and restart PowerShell."
