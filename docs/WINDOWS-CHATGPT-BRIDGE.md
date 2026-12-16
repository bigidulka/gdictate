# Windows ChatGPT transcription bridge

The optional bridge connects gdictate to the **ChatGPT Transcribe Connector**
Chrome extension. It listens on `127.0.0.1:37182` and accepts audio at
`POST /v1/audio/transcriptions`. The bridge forwards audio to ChatGPT for
transcription. Use it only on a trusted computer and with audio you have
permission to share.

## First-time setup

Run these commands in PowerShell from the repository root. Install Python
3.12 and the desktop build tools first. The scripts look for a project
`.venv`, a per-user Python 3.12 installation, then `python.exe` or `py.exe`
on PATH.

```powershell
.\scripts\bootstrap-windows.ps1
.\scripts\chatgpt-transcribe-connect.ps1 pair
```

Pairing restarts the bridge in the foreground. Enter the one-time code
from the terminal in the Connector popup. When the popup shows **Daemon
online · ChatGPT connected**, press Ctrl+C in PowerShell to stop the
foreground bridge. Pair again if your ChatGPT session expires.

The extension passes the authorized session to the local bridge. Keep
`%APPDATA%\gdictate\chatgpt-transcribe-bridge.json` private. Never share
the pairing code or the session file.

## Start the desktop app

```powershell
.\scripts\start-gdictate-windows.ps1
```

This saves the `chatgpt` engine selection, starts the background bridge
if needed, and launches the Tauri development app. Closing the app leaves
the bridge running. Use the commands below to manage it independently.

```powershell
.\scripts\chatgpt-transcribe-connect.ps1 status
.\scripts\chatgpt-transcribe-connect.ps1 stop
.\scripts\chatgpt-transcribe-connect.ps1 start
```

Background logs live in `%LOCALAPPDATA%\gdictate\logs`. For foreground
diagnostics, stop the background bridge and run
`.\scripts\start-chatgpt-bridge.ps1 -Foreground`. To remove the local
pairing, stop the bridge and delete its session file.

## Test dictation

With the bridge running, test the default recording endpoint.

```powershell
$python = .\scripts\resolve-python.ps1
& $python gdictate.py --engine chatgpt --test --no-ui
```

Speaker capture requires an existing loopback recording input such as Stereo
Mix, VB-CABLE or Voicemeeter. The launcher leaves audio drivers and the
default input device unchanged.
