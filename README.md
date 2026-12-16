# gdictate

Dictate into the active window on Linux and Windows. On Linux, record both sides of a call, follow live captions and save a timestamped conversation as Markdown and JSON.

[Meeting recorder](#meeting-recorder) · [Run from source](#quick-start-from-source) · [Download packages](https://github.com/bigidulka/gdictate/releases/latest) · [Project page](https://bigidulka.github.io/gdictate/)

| Task | How to start | Result |
|---|---|---|
| Dictate a message | Hold <kbd>F8</kbd> on Linux | Text appears in the focused app |
| Transcribe playback | Hold <kbd>F9</kbd> on Linux | Captions from the selected audio output |
| Record a call | Press <kbd>F8</kbd> + <kbd>F9</kbd> together on Linux | Two audio tracks and a searchable transcript |
| Transcribe a file | Open Files or use `--transcribe-file` | Local transcription with optional speaker diarization and subtitle export |

**Meeting mode is in the Linux source build.** The latest tagged packages may predate it. Windows supports dictation and capture from a configured loopback input.

## Meeting Recorder

gdictate records the microphone and the system output separately. You can use it with Teams, Meet, Zoom or any other app that plays audio through the selected output. The remote participants share one channel. The recorder identifies the two audio sources, so it cannot tell individual remote speakers apart.

**Example output** from a fictional conversation, using the current Russian channel labels:

> **[00:00:02] Я:** Can we move the delivery to Friday?
>
> **[00:00:06] Собеседник:** Friday works. I'll update the order.
>
> **[00:00:10] Я:** Thanks. Please send me the new time slot.

### Record a meeting

1. Follow the [Linux source setup](#quick-start-from-source). Use headphones and check that PipeWire, `pw-record`, `pactl` and FFmpeg are available. Install PyQt6 in the daemon's Python environment for the floating controls.
2. Get everyone’s permission to record. Review **Meeting** and **Transcriber** in Settings. System output includes other apps and notification sounds.
3. Press both hotkeys together. With the default bubble and confirmation enabled, confirm by pressing the chord again or clicking **Начать**. The two meters show microphone and playback activity.
4. Expand the bubble to see captions, copy the dialogue, pause or stop. Once processing finishes, open the timestamped folder under your system’s Documents directory in `gdictate-meetings/`.

### What happens to the audio

- **During the call** PipeWire writes two mono 16 kHz WAV tracks. Optional live captions use Chrome Web Speech, which may send audio to a remote service.
- **After the call** an energy-based voice activity detector splits each channel into turns. When full transcription is enabled, the configured OpenAI-compatible endpoint receives audio for those turns. The default loopback URL requires a running bridge. The ChatGPT bridge forwards audio to a remote service.
- **Output** gdictate filters microphone echo, merges turns by timestamp and writes `transcript.md` and `transcript.json`. If a request fails, available live captions fill the gap. Markdown flags these passages with *лайв*. Without a successful response or live text, a turn can be missing.
- **Retention** FFmpeg compresses the tracks to `me.opus` and `them.opus`. Enable `meeting.keep_wav` to keep the originals. The folder also contains metadata and, when available, `live.jsonl`. Change the location with `meeting.output_dir`. Keep the whole folder private.

For local capture only, disable both live captions and post-call transcription before recording. For local speech recognition, keep live captions off and use an endpoint you control that processes audio locally.

### Meeting commands

With the daemon running, use these commands from a second terminal. `request` uses the bubble when available. With `--no-ui` or the bubble disabled it can start recording immediately.

```bash
.venv/bin/python gdictate.py --meeting request
.venv/bin/python gdictate.py --meeting status
.venv/bin/python gdictate.py --meeting pause
.venv/bin/python gdictate.py --meeting resume
.venv/bin/python gdictate.py --meeting copy
.venv/bin/python gdictate.py --meeting stop
```

To rebuild a saved transcript, pass a meeting folder to `--meeting-reprocess`. This uses the current transcriber endpoint and overwrites the transcript files. Copy the folder first if you need to keep the earlier version.

## Dictation and file transcription

Hold a key to dictate, watch the live popup, then release to finish. Choose sequential paste, clipboard-only output or direct typing in Settings. The desktop app, tray and CLI share one Python daemon.

| Engine | Input and processing |
|---|---|
| Chrome Web Speech | Browser recognition with interim results. No paid API key required for the default setup. |
| OpenAI-compatible | Send captured audio to a configured transcription endpoint. |
| ChatGPT bridge | Use a paired local bridge for remote transcription. See [Windows setup](docs/WINDOWS-CHATGPT-BRIDGE.md). |
| Claude | Optional unofficial streaming integration. Requires an existing Claude sign-in. |
| Local file processing | Install the batch dependencies to transcribe files with faster-whisper and optionally run diarization. |

The ChatGPT and Claude integrations use unofficial endpoints. They can change without notice and their use may be restricted by provider terms. Keep the bridge on loopback and never publish credentials.

## Download

Use the [latest GitHub Release](https://github.com/bigidulka/gdictate/releases/latest).

| Platform | Asset to pick |
|---|---|
| Linux portable | AppImage |
| Debian / Ubuntu | deb package |
| Fedora / RPM distros | rpm package |
| Arch / CachyOS / pacman distros | pacman package |
| Windows | setup exe or MSI |

For Arch-style packages:

```bash
sudo pacman -U ./gdictate-*-x86_64.pkg.tar.zst
```

After install, run `gdictate-app` from the app launcher or terminal.

## Supported Systems

| System | Status |
|---|---|
| Linux + Wayland + GNOME/KDE | Primary target: GUI popup, tray, PipeWire/Pulse routing, clipboard paste, evdev hold hotkeys. |
| Arch / CachyOS | Main package path through the pacman release asset. |
| Debian / Ubuntu | deb package plus source bootstrap path. |
| Fedora / RPM distros | rpm package plus source bootstrap path. |
| Windows | Desktop package, microphone dictation, paste backend, and loopback-based speaker capture. |
| macOS | Not targeted yet. |

Linux notes:

- Hold hotkeys on Wayland need access to input devices. Defaults are dedicated `F8`/`F9`; do not use modifier-only chords such as `Alt+Left`, which desktop navigation and key-repeat can interfere with.
- Add your user to the `input` group, log out, then log back in.
- Paste uses clipboard plus a key-injection backend such as `ydotool` or `wtype`.
- Speaker mode follows the current default PipeWire/Pulse speaker monitor.

Windows notes:

- Microphone dictation works through the default recording input.
- Speaker transcription needs a loopback input such as Stereo Mix, VB-CABLE, Virtual Audio Cable, or Voicemeeter.
- gdictate reports missing Windows audio setup instead of installing drivers.

## Quick Start From Source

Linux (Python 3.12, Node.js 22 for the frontend, Rust for Tauri):

```bash
git clone https://github.com/bigidulka/gdictate.git
cd gdictate
./install.sh
.venv/bin/python -m pip install PyQt6  # floating meeting controls
.venv/bin/python gdictate.py --daemon
```

To run the desktop app instead, start Tauri from the same directory:

```bash
npm run tauri:dev
```

Windows:

```powershell
.\scripts\bootstrap-windows.ps1
npm run tauri:dev
```

Optional system dependencies:

```bash
./install.sh --install-system
```

Optional local file transcription dependencies:

```bash
./install.sh --with-batch
```

## Daily Use

Default controls:

| Action | Default |
|---|---|
| Hold microphone channel | `F8` |
| Hold speaker channel | `F9` |
| Finish dictation | Release the held key |
| Request meeting recording (Linux) | `F8` + `F9` |
| Open app settings | tray menu or main window |
| Disable popup | Settings -> Live -> Live popup |

Useful daemon commands:

```bash
.venv/bin/python gdictate.py --status
.venv/bin/python gdictate.py --start mic
.venv/bin/python gdictate.py --start speakers
.venv/bin/python gdictate.py --stop
.venv/bin/python gdictate.py --shutdown
```

Diagnostics:

```bash
.venv/bin/python gdictate.py --capabilities
.venv/bin/python gdictate.py --diagnostics
.venv/bin/python gdictate.py --preflight
.venv/bin/python gdictate.py --live-report
.venv/bin/python gdictate.py --shortcut-report
.venv/bin/python gdictate.py --settings-snapshot
```

## Settings

The app stores settings in the user config directory:

| OS | Settings path |
|---|---|
| Linux | `~/.config/gdictate/settings.json` |
| Windows | `%APPDATA%\gdictate\settings.json` |

Main settings groups:

- **General:** language, engine, default channel.
- **Chrome:** browser channel, hidden window mode, profile path, setup flow.
- **Transcriber:** ChatGPT bridge or generic OpenAI-compatible endpoint, model, timeout, optional API-key environment variable.
- **Audio:** microphone source, speaker source, Linux routing, Windows loopback input.
- **Binds:** hold or toggle mode, mic bind, speakers bind, Linux hotkey backend.
- **Paste:** paste backend, terminal paste combo, live paste, clipboard-only mode.
- **Live:** popup enabled, click-through, interim text, position.
- **Meeting:** confirmation, live captions, final transcription, recording folder and WAV retention.
- **Files:** local transcription model, output formats, diarization options.

Live popup settings apply immediately. Daemon-bound settings are saved and applied through daemon restart when the runtime is idle.

## CLI Reference

```bash
.venv/bin/python gdictate.py --lang en-US
.venv/bin/python gdictate.py --source mic
.venv/bin/python gdictate.py --source speakers
.venv/bin/python gdictate.py --source both
.venv/bin/python gdictate.py --bind-mode dual-hold
.venv/bin/python gdictate.py --bind-mode toggle --key CTRL+ALT
.venv/bin/python gdictate.py --live-paste
.venv/bin/python gdictate.py --no-live-paste
.venv/bin/python gdictate.py --paste auto
.venv/bin/python gdictate.py --paste type --save-settings
.venv/bin/python gdictate.py --paste copy --save-settings
.venv/bin/python gdictate.py --linux-paste-key shift-insert
.venv/bin/python gdictate.py --chrome-channel chromium
.venv/bin/python gdictate.py --chrome-profile-dir ./tmp/chrome-profile
.venv/bin/python gdictate.py --no-chrome-hidden
.venv/bin/python gdictate.py --setup
# ChatGPT bridge default: http://127.0.0.1:37182/v1/audio/transcriptions
.venv/bin/python gdictate.py --engine chatgpt --test --no-ui
# Any compatible endpoint; optional bearer token is read from named environment variable.
GDICTATE_TRANSCRIBER_API_KEY=... .venv/bin/python gdictate.py --engine openai --transcriber-endpoint http://127.0.0.1:9000/v1/audio/transcriptions --test --no-ui
# Claude dictation engine: needs a one-time claude.ai sign-in via the Claude Code CLI (`claude`), then:
.venv/bin/python gdictate.py --engine claude --lang ru-RU --test --no-ui
.venv/bin/python gdictate.py --save-settings
.venv/bin/python gdictate.py --reset-settings
```

Daemon IPC (the daemon includes the Linux evdev hold listener):

```bash
.venv/bin/python gdictate.py --daemon --no-ui
.venv/bin/python gdictate.py --toggle mic
.venv/bin/python gdictate.py --toggle speakers
```

File transcription:

```bash
.venv/bin/python gdictate.py --file-report ./call.mp4
.venv/bin/python gdictate.py --transcribe-file ./call.mp4 --model-size small --export-format all
.venv/bin/python gdictate.py --transcribe-file ./call.mp4 --diarize --diarization-backend auto
.venv/bin/python gdictate.py --file-start ./call.mp4
.venv/bin/python gdictate.py --file-jobs
.venv/bin/python gdictate.py --file-job <job-id>
.venv/bin/python gdictate.py --file-cancel <job-id>
```

## Architecture

| Path | Role |
|---|---|
| `gdictate.py` | Compatibility entrypoint. |
| `gdictate_core/app.py` | Dictation state machine and transcript routing. |
| `gdictate_core/chrome.py` | Browser Web Speech bridge, local HTTPS server, WebSocket messages. |
| `gdictate_core/openai_compatible.py` | Capture-to-OpenAI-compatible STT engine; ChatGPT loopback bridge specialization. |
| `gdictate_core/anthropic_engine.py` | Live interim dictation engine on Anthropic's voice_stream endpoint (claude.ai sign-in). |
| `gdictate_core/anthropic_stt/` | Optional speech streaming client and transport adapters. |
| `gdictate_core/audio.py` | Linux PipeWire/Pulse routing and Windows speaker-input guidance. |
| `gdictate_core/paste.py` | Clipboard, direct typing, live paste, and platform paste backends. |
| `gdictate_core/hotkeys.py` | Linux evdev hold/toggle listeners. |
| `gdictate_core/ipc.py` | Local daemon HTTP/WebSocket control server. |
| `gdictate_core/settings.py` | Shared dataclass settings and schema. |
| `gdictate_core/platforms.py` | Capability reports, diagnostics, safe system actions. |
| `gdictate_core/file_jobs.py` | Batch ASR/diarization jobs and exports. |
| `gdictate_core/meeting.py` | Meeting recorder: two-channel capture, live captions, turn-based final transcript. |
| `gdictate_core/bubble.py` | Floating always-on-top meeting bubble (PyQt6 child process). |
| `src/` | React UI. |
| `src-tauri/` | Desktop shell, tray, native windows, popup window, daemon supervisor. |
| `speech-proxy.html` | Browser Web Speech page. |

## IPC API

The daemon listens on `127.0.0.1:9877`. Every HTTP and WebSocket request requires the per-user bearer token at `~/.config/gdictate/control-token` (mode `0600`). The bundled CLI and Tauri UI attach it automatically; do not expose it in logs or command history. Privacy-safe IPC schema is version `2` (`ipc_version: 2`): live text is delivered through `transcript.*` and `meeting.live` events. Status and event history omit transcript bodies. Meeting files remain on disk.

| Endpoint | Role |
|---|---|
| `GET /status` | Current daemon state and active channel. |
| `POST /start` | Start `mic`, `speakers`, or `both`. |
| `POST /stop` | Stop recording and finalize text. |
| `POST /toggle` | Toggle recording. |
| `GET /meeting` | Meeting recorder state. |
| `POST /meeting/{start,stop,pause,resume,toggle,request,copy}` | Control the meeting recorder (`request` asks for confirmation in the bubble). |
| `GET /events` | WebSocket stream of engine, recording, transcript, audio level, and file-job events. |
| `GET /file-jobs` | List file transcription jobs. |
| `POST /file-jobs` | Start a file transcription job. |
| `GET /file-jobs/{id}` | Read job state/result. |
| `POST /file-jobs/{id}/cancel` | Cancel queued/running job. |
| `POST /shutdown` | Stop daemon. |

## Build And Test

```bash
# Run from the repository root with the Python environment activated.
python -m pip install pytest
python -m pytest -q tests -k "not test_engine_live_end_to_end"
npm ci
npm run build
cargo check --locked --manifest-path src-tauri/Cargo.toml
```

Linux packages:

```bash
npm run tauri:build:linux
```

Windows packages:

```powershell
npm run tauri:build:windows
```

## Release

The [workflow](.github/workflows/release.yml) tests and builds Linux and Windows packages on pushes to `main` and pull requests. Only `v*` tags publish downloads to GitHub Releases.

Release checklist:

```bash
# Update package manifests first.
git commit -m "Release <tag>"
git tag <tag>
git push origin main <tag>
```

Built assets:

- Linux AppImage
- Linux deb
- Linux rpm
- Arch pacman package
- Windows setup exe
- Windows MSI

## License

MIT
