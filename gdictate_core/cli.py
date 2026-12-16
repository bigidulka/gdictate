from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from .constants import VERSION
from .settings import AppSettings, default_settings, load_settings, reset_settings, save_settings, settings_schema, settings_snapshot


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Google Speech Dictation")
    parser.add_argument("--version", action="version", version=f"gdictate {VERSION}")
    parser.add_argument("--lang", default=None)
    parser.add_argument("--engine", default=None, choices=["chrome", "claude", "chatgpt", "openai"])
    parser.add_argument("--key", default=None)
    parser.add_argument("--bind-mode", default=None, choices=["dual-hold", "toggle", "enter"])
    parser.add_argument("--mic-hold", default=None, help="Hold hotkey for microphone channel, e.g. F8")
    parser.add_argument("--speakers-hold", default=None, help="Hold hotkey for speaker channel, e.g. F9")
    parser.add_argument("--paste", default=None, choices=["auto", "ydotool", "wtype", "type", "copy", "none"])
    parser.add_argument("--live-paste", default=None, action=argparse.BooleanOptionalAction, help="Paste final chunks while dictating")
    parser.add_argument("--linux-paste-key", default=None, choices=["shift-insert", "ctrl-v", "ctrl-shift-v"], help="Linux paste shortcut sent by ydotool/wtype")
    parser.add_argument("--no-paste", action="store_const", const="none", dest="paste")
    parser.add_argument("--source", default=None, choices=["mic", "speakers", "both"])
    parser.add_argument("--linux-router", default=None, choices=["pipewire-pulse", "pulse", "manual"])
    parser.add_argument("--windows-speaker-input", default=None, choices=["auto", "stereo-mix", "vb-cable", "manual"])
    parser.add_argument("--chrome-channel", default=None, choices=["auto", "stable", "beta", "dev", "chromium", "edge"])
    parser.add_argument("--chrome-profile-dir", default=None)
    parser.add_argument("--chrome-hidden", default=None, action=argparse.BooleanOptionalAction)
    parser.add_argument("--chrome-setup-required", default=None, action=argparse.BooleanOptionalAction)
    parser.add_argument("--transcriber-endpoint", default=None, help="OpenAI-compatible /v1/audio/transcriptions endpoint")
    parser.add_argument("--transcriber-model", default=None, help="Model field sent to OpenAI-compatible transcriber")
    parser.add_argument("--transcriber-timeout", type=int, default=None, help="Transcriber request timeout in seconds")
    parser.add_argument("--transcriber-api-key-env", default=None, help="Environment variable carrying optional transcriber API key")
    parser.add_argument("--setup", action="store_true", help="Force browser setup")
    parser.add_argument("--test", action="store_true", help="5s test recording")
    parser.add_argument("--debug", action="store_true", help="Show all WS messages")
    parser.add_argument("--no-ui", action="store_true", help="Disable overlay/tray")
    parser.add_argument("--capabilities", action="store_true", help="Print OS capability report")
    parser.add_argument("--diagnostics", action="store_true", help="Print OS/audio/paste diagnostics")
    parser.add_argument("--preflight", action="store_true", help="Print aggregated readiness report")
    parser.add_argument("--live-report", action="store_true", help="Print live popup/output backend report")
    parser.add_argument("--apply-system-action", help="Apply a safe OS diagnostic action by id")
    parser.add_argument("--user-install-plan", action="store_true", help="Print user-level service/autostart install plan")
    parser.add_argument("--install-user-assets", action="store_true", help="Write user-level service/autostart files")
    parser.add_argument("--print-settings", action="store_true", help="Print effective settings JSON")
    parser.add_argument("--save-settings", action="store_true", help="Write effective settings JSON")
    parser.add_argument("--default-settings", action="store_true", help="Print default settings JSON")
    parser.add_argument("--settings-schema", action="store_true", help="Print settings schema JSON")
    parser.add_argument("--settings-snapshot", action="store_true", help="Print settings path/current/defaults/schema JSON")
    parser.add_argument("--reset-settings", action="store_true", help="Reset settings file to defaults")
    parser.add_argument("--shortcut-report", action="store_true", help="Print desktop shortcut command report")
    parser.add_argument("--file-report", nargs="?", const="", help="Print file transcription/diarization pipeline report")
    parser.add_argument("--transcribe-file", help="Transcribe an audio/video file with local faster-whisper")
    parser.add_argument("--file-start", help="Start daemon file transcription job")
    parser.add_argument("--file-jobs", action="store_true", help="List daemon file transcription jobs")
    parser.add_argument("--file-job", help="Get daemon file transcription job status")
    parser.add_argument("--file-cancel", help="Cancel daemon file transcription job")
    parser.add_argument("--output-dir", help="Output directory for file transcription exports")
    parser.add_argument("--model-size", default="small", help="faster-whisper model size for --transcribe-file")
    parser.add_argument("--device", default="auto", help="faster-whisper device: auto/cpu/cuda")
    parser.add_argument("--compute-type", default="default", help="faster-whisper compute type")
    parser.add_argument("--diarize", action="store_true", help="Request speaker diarization for file transcription")
    parser.add_argument(
        "--diarization-backend",
        default="auto",
        choices=["auto", "whisperx", "pyannote", "off"],
        help="Speaker diarization backend for file transcription",
    )
    parser.add_argument(
        "--export-format",
        action="append",
        choices=["all", "json", "txt", "srt", "vtt"],
        help="Export format for --transcribe-file; repeatable",
    )
    parser.add_argument("--daemon", action="store_true", help="Run headless IPC daemon")
    parser.add_argument("--daemon-hotkeys", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--parent-pid", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--status", action="store_true", help="Print IPC daemon status")
    parser.add_argument("--start", choices=["mic", "speakers", "both"], help="Start daemon recording channel")
    parser.add_argument("--stop", action="store_true", help="Stop daemon recording")
    parser.add_argument("--toggle", choices=["mic", "speakers", "both"], nargs="?", const="mic", help="Toggle daemon recording")
    parser.add_argument("--shutdown", action="store_true", help="Shutdown IPC daemon")
    parser.add_argument(
        "--meeting",
        choices=["start", "stop", "pause", "resume", "toggle", "request", "copy", "status"],
        help="Meeting recorder: two-channel recording with live and full transcript",
    )
    parser.add_argument("--meeting-reprocess", metavar="FOLDER", help="Rebuild transcript.md for a recorded meeting folder")
    parser.add_argument("--print-control-token", action="store_true", help=argparse.SUPPRESS)
    return parser


def effective_settings(args: argparse.Namespace) -> AppSettings:
    settings = load_settings()
    if args.lang:
        settings.language = args.lang
    if args.engine:
        settings.engine.name = args.engine
    if args.key:
        settings.bind.toggle = args.key
    if args.bind_mode:
        settings.bind.mode = args.bind_mode
    if args.mic_hold:
        settings.bind.mic_hold = args.mic_hold
    if args.speakers_hold:
        settings.bind.speakers_hold = args.speakers_hold
    if args.paste:
        settings.paste.mode = args.paste
    if args.live_paste is not None:
        settings.paste.live = args.live_paste
    if args.linux_paste_key:
        settings.paste.linux_terminal_combo = args.linux_paste_key
    if args.source:
        settings.audio.source = args.source
    if args.linux_router:
        settings.audio.linux_router = args.linux_router
    if args.windows_speaker_input:
        settings.audio.windows_speaker_input = args.windows_speaker_input
    if args.chrome_channel:
        settings.chrome.channel = args.chrome_channel
    if args.chrome_profile_dir is not None:
        settings.chrome.profile_dir = args.chrome_profile_dir
    if args.chrome_hidden is not None:
        settings.chrome.hidden = args.chrome_hidden
    if args.chrome_setup_required is not None:
        settings.chrome.setup_required = args.chrome_setup_required
    if args.transcriber_endpoint is not None:
        settings.transcriber.endpoint = args.transcriber_endpoint
    if args.transcriber_model is not None:
        settings.transcriber.model = args.transcriber_model
    if args.transcriber_timeout is not None:
        settings.transcriber.timeout_seconds = args.transcriber_timeout
    if args.transcriber_api_key_env is not None:
        settings.transcriber.api_key_env = args.transcriber_api_key_env
    return settings


def make_dictation(settings: AppSettings, args: argparse.Namespace):
    from .app import Dictation

    return Dictation(
        language=settings.language,
        engine=settings.engine.name,
        paste_mode=settings.paste.mode,
        paste_live=settings.paste.live,
        paste_live_during_recording=settings.bind.mode != "dual-hold",
        paste_linux_combo=settings.paste.linux_terminal_combo,
        paste_windows_combo=settings.paste.windows_combo,
        audio_source=settings.audio.source,
        debug=args.debug,
        restore_default_after_start=settings.audio.restore_default_after_start,
        audio_linux_router=settings.audio.linux_router,
        audio_windows_speaker_input=settings.audio.windows_speaker_input,
        chrome_channel=settings.chrome.channel,
        chrome_hidden=settings.chrome.hidden,
        chrome_profile_dir=settings.chrome.profile_dir,
        transcriber_endpoint=settings.transcriber.endpoint,
        transcriber_model=settings.transcriber.model,
        transcriber_timeout_seconds=settings.transcriber.timeout_seconds,
        transcriber_api_key_env=settings.transcriber.api_key_env,
    )


def migrate_legacy_hotkey_service(home: Path | None = None) -> None:
    if os.name != "posix" or not shutil.which("systemctl"):
        return
    unit = (home or Path.home()) / ".config" / "systemd" / "user" / "gdictate-hotkeys.service"
    listed = subprocess.run(
        ["systemctl", "--user", "list-unit-files", "gdictate-hotkeys.service"],
        capture_output=True,
        text=True,
    )
    if "gdictate-hotkeys.service" not in listed.stdout and not unit.exists():
        return
    subprocess.run(
        ["systemctl", "--user", "disable", "--now", "gdictate-hotkeys.service"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if unit.exists():
        try:
            unit.unlink()
        except OSError as exc:
            print(
                f"[MIGRATE] legacy gdictate-hotkeys.service disabled; remove unit during install: {exc}",
                file=sys.stderr,
                flush=True,
            )
            return
    subprocess.run(
        ["systemctl", "--user", "daemon-reload"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    print("[MIGRATE] removed legacy gdictate-hotkeys.service", flush=True)


def make_overlay(settings: AppSettings):
    if not settings.overlay.enabled:
        return None
    try:
        from overlay import OverlayPopup
    except Exception as exc:
        print(f"[WARN] live popup unavailable: {exc}", file=sys.stderr, flush=True)
        return None
    return OverlayPopup(
        click_through=settings.overlay.click_through,
        show_interim=settings.overlay.show_interim,
        position=settings.overlay.position,
    )


async def main(args, overlay=None, tray=None) -> None:
    from .chrome import is_browser_configured
    from .desktop import ensure_kwin_rule
    from .hotkeys import run_dual_hold_evdev, run_evdev, run_stdin_toggle

    settings = effective_settings(args)
    ensure_kwin_rule()
    dictation = None

    try:
        dictation = make_dictation(settings, args)
        dictation.overlay = overlay
        dictation.tray = tray

        ui_status = "on" if (overlay or tray) else "off"
        print("╔═══════════════════════════════════════╗", flush=True)
        print("║  Google Speech Streaming Dictation    ║", flush=True)
        print("╠═══════════════════════════════════════╣", flush=True)
        print(f"║  Lang: {settings.language:<30}║", flush=True)
        print(f"║  Engine:{settings.engine.name:<29}║", flush=True)
        print(f"║  Bind: {settings.bind.mode:<30}║", flush=True)
        print(f"║  UI:   {ui_status:<30}║", flush=True)
        print(f"║  Audio:{settings.audio.source:<30}║", flush=True)
        print("╚═══════════════════════════════════════╝", flush=True)

        need_setup = settings.engine.name == "chrome" and (args.setup or settings.chrome.setup_required or not is_browser_configured(settings.chrome.profile_dir))
        if need_setup:
            print("\n[SETUP] First run — opening Chrome to grant microphone permission.", flush=True)
            print("        Click 'Allow' when prompted, then close Chrome.\n", flush=True)
            await dictation.init(setup_mode=True)
            await dictation.start_recording("mic")
            print("[SETUP] Waiting for permission... (Ctrl+C when done)\n", flush=True)
            try:
                while not is_browser_configured(settings.chrome.profile_dir):
                    await asyncio.sleep(1)
            except (KeyboardInterrupt, asyncio.CancelledError):
                pass
            await dictation.close()
            dictation = None
            if not is_browser_configured(settings.chrome.profile_dir):
                print("\n[SETUP] Permission not detected. Run again to retry.", flush=True)
                return
            print("\n[SETUP] Permission granted! Restarting in normal mode...\n", flush=True)
            dictation = make_dictation(settings, args)
            dictation.overlay = overlay
            dictation.tray = tray

        await dictation.init()

        if tray:
            def on_tray_toggle():
                asyncio.ensure_future(dictation.toggle())

            tray.toggle_requested.connect(on_tray_toggle)

        if args.test:
            print("=== TEST: 5s ===", flush=True)
            await dictation.start_recording(settings.audio.source)
            await asyncio.sleep(5)
            await dictation.stop_recording()
            return

        loop = asyncio.get_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, lambda: [task.cancel() for task in asyncio.all_tasks(loop)])
            except NotImplementedError:
                pass

        if settings.bind.mode == "enter":
            await run_stdin_toggle(dictation)
        elif settings.bind.mode == "dual-hold":
            use_evdev = settings.bind.linux_backend in ("de-shortcut+evdev", "evdev")
            if use_evdev and not await run_dual_hold_evdev(dictation, settings.bind.mic_hold, settings.bind.speakers_hold):
                await run_stdin_toggle(dictation)
            elif not use_evdev:
                await run_stdin_toggle(dictation)
        else:
            if not await run_evdev(dictation, settings.bind.toggle):
                await run_stdin_toggle(dictation)
    except asyncio.CancelledError:
        pass
    finally:
        if dictation:
            await dictation.close()


async def daemon_main(args, overlay=None, tray=None) -> None:
    from .chrome import is_browser_configured
    from .desktop import ensure_kwin_rule
    from .hotkeys import run_dual_hold_evdev_actions
    from .ipc import ControlServer

    settings = effective_settings(args)
    ensure_kwin_rule()
    migrate_legacy_hotkey_service()
    server = None
    dictation = None
    hotkeys_task = None

    try:
        need_setup = settings.engine.name == "chrome" and (settings.chrome.setup_required or not is_browser_configured(settings.chrome.profile_dir))
        if need_setup:
            print("[SETUP] Microphone permission missing; opening Chrome setup window.", flush=True)
            print("[SETUP] Click 'Allow' for microphone access. Daemon will continue after permission is saved.", flush=True)
            setup_dictation = make_dictation(settings, args)
            try:
                await setup_dictation.init(setup_mode=True)
                await setup_dictation.start_recording("mic")
                deadline = asyncio.get_running_loop().time() + 180
                while not is_browser_configured(settings.chrome.profile_dir):
                    if asyncio.get_running_loop().time() >= deadline:
                        raise RuntimeError("microphone permission not granted; run gdictate with --setup")
                    await asyncio.sleep(1)
            finally:
                await setup_dictation.close()
            print("[SETUP] Microphone permission granted.", flush=True)

        dictation = make_dictation(settings, args)
        dictation.overlay = overlay
        dictation.tray = tray
        server = ControlServer(dictation)
        dictation.on_event = server.on_event

        print("[DAEMON] starting", flush=True)
        await dictation.init(setup_mode=settings.chrome.setup_required)
        await server.start()
        meeting = make_meeting_controller(settings, dictation, server, args) if os.name == "posix" else None
        server.meeting = meeting

        if os.name == "posix" and settings.bind.mode == "dual-hold" and settings.bind.linux_backend in ("de-shortcut+evdev", "evdev"):
            async def on_hotkey_start(source: str) -> None:
                await dictation.start_recording(source)

            async def on_hotkey_stop() -> None:
                await dictation.stop_recording()

            async def on_hotkey_cancel() -> None:
                await dictation.cancel_recording()

            async def on_hotkey_chord() -> None:
                if meeting:
                    await meeting.request()

            async def hotkeys_loop() -> None:
                while True:
                    try:
                        ok = await run_dual_hold_evdev_actions(
                            on_hotkey_start,
                            on_hotkey_stop,
                            settings.bind.mic_hold,
                            settings.bind.speakers_hold,
                            on_chord=on_hotkey_chord if meeting else None,
                            on_cancel=on_hotkey_cancel,
                        )
                        if not ok:
                            return
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        print(f"[ERR] evdev hotkey listener failed: {exc}", file=sys.stderr, flush=True)
                        await asyncio.sleep(2.0)

            hotkeys_task = asyncio.create_task(hotkeys_loop())

        if tray:
            def on_tray_toggle():
                asyncio.ensure_future(dictation.toggle())

            tray.toggle_requested.connect(on_tray_toggle)

        loop = asyncio.get_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, server.request_shutdown)
            except NotImplementedError:
                pass

        await server.wait_closed()
    except asyncio.CancelledError:
        pass
    finally:
        if hotkeys_task:
            hotkeys_task.cancel()
            await asyncio.gather(hotkeys_task, return_exceptions=True)
        if server and server.meeting:
            await server.meeting.close()
        if server:
            await server.close()
        if dictation:
            await dictation.close()


def make_meeting_controller(settings, dictation, server, args):
    if not settings.meeting.enabled:
        return None
    from .bubble import MeetingBubble
    from .chrome import SpeechProxy
    from .meeting import MeetingController

    async def live_proxy_factory():
        if isinstance(dictation.engine, SpeechProxy):
            return dictation.engine, False
        # Chrome lives only for the duration of the meeting.
        proxy = SpeechProxy(
            settings.language,
            debug=args.debug,
            hidden=settings.chrome.hidden,
            profile_dir=settings.chrome.profile_dir,
            channel=settings.chrome.channel,
        )
        try:
            await proxy.start()
            await proxy.wait_ready(timeout=20.0)
        except BaseException:
            await proxy.close()
            raise
        return proxy, True

    def emit(event_type: str, **payload) -> None:
        server._emit_raw({"ipc_version": 2, "type": event_type, **payload})

    bubble = MeetingBubble() if settings.meeting.bubble and not args.no_ui else None
    return MeetingController(settings, settings.language, emit, live_proxy_factory, bubble)


def control_command(args) -> None:
    from .ipc import _http_control_request

    try:
        if args.status:
            result = _http_control_request("GET", "/status", timeout_seconds=2.0)
        elif args.start:
            result = _http_control_request("POST", "/start", {"source": args.start})
        elif args.stop:
            settings = effective_settings(args)
            result = _http_control_request("POST", "/stop", timeout_seconds=settings.transcriber.timeout_seconds + 15)
        elif args.toggle:
            result = _http_control_request("POST", "/toggle", {"source": args.toggle})
        elif args.shutdown:
            result = _http_control_request("POST", "/shutdown")
        elif args.meeting == "status":
            result = _http_control_request("GET", "/meeting", timeout_seconds=2.0)
        elif args.meeting:
            result = _http_control_request("POST", f"/meeting/{args.meeting}")
        elif args.file_jobs:
            result = _http_control_request("GET", "/file-jobs", timeout_seconds=2.0)
        elif args.file_job:
            result = _http_control_request("GET", f"/file-jobs/{args.file_job}", timeout_seconds=2.0)
        elif args.file_cancel:
            result = _http_control_request("POST", f"/file-jobs/{args.file_cancel}/cancel")
        elif args.file_start:
            result = _http_control_request(
                "POST",
                "/file-jobs",
                {
                    "path": args.file_start,
                    "output_dir": args.output_dir,
                    "language": effective_settings(args).language,
                    "model_size": args.model_size,
                    "device": args.device,
                    "compute_type": args.compute_type,
                    "diarize": args.diarize,
                    "diarization_backend": args.diarization_backend,
                    "formats": args.export_format or ["json", "txt", "srt", "vtt"],
                },
            )
        else:
            return
    except (RuntimeError, TimeoutError, ConnectionError, OSError) as exc:
        print(f"[ERR] daemon unavailable: {exc}", file=sys.stderr, flush=True)
        sys.exit(2)
    print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)


async def daemon_hotkeys_main(_args) -> None:
    print(
        "[MIGRATE] standalone hotkey listener retired; daemon owns evdev hotkeys",
        file=sys.stderr,
        flush=True,
    )


def run() -> None:
    parser = build_parser()
    args = parser.parse_args()

    # Fast-path commands that don't need settings or heavy daemon imports.
    if args.print_control_token:
        from .ipc import control_token

        print(control_token(), end="", flush=True)
        return
    if args.status or args.start or args.toggle or args.shutdown or args.meeting or args.file_jobs or args.file_job or args.file_cancel:
        control_command(args)
        return

    settings = effective_settings(args)

    if args.stop or args.file_start:
        control_command(args)
        return
    if args.capabilities:
        from .platforms import capability_report

        print(json.dumps(asdict(capability_report()), ensure_ascii=False, indent=2))
        return
    if args.diagnostics:
        from .platforms import diagnostics_report

        print(json.dumps(asdict(diagnostics_report()), ensure_ascii=False, indent=2))
        return
    if args.preflight:
        from .preflight import preflight_report

        print(json.dumps(asdict(preflight_report()), ensure_ascii=False, indent=2))
        return
    if args.live_report:
        from .platforms import live_report

        print(json.dumps(asdict(live_report()), ensure_ascii=False, indent=2))
        return
    if args.apply_system_action:
        from .platforms import apply_system_action

        print(json.dumps(asdict(apply_system_action(args.apply_system_action)), ensure_ascii=False, indent=2))
        return
    if args.user_install_plan:
        from .install_assets import user_install_plan

        print(json.dumps(asdict(user_install_plan()), ensure_ascii=False, indent=2))
        return
    if args.install_user_assets:
        from .install_assets import install_user_assets

        result = install_user_assets()
        print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
        sys.exit(0 if result.ok else 2)
    if args.print_settings:
        print(json.dumps(asdict(settings), ensure_ascii=False, indent=2))
        return
    if args.default_settings:
        print(json.dumps(asdict(default_settings()), ensure_ascii=False, indent=2))
        return
    if args.settings_schema:
        print(json.dumps([asdict(group) for group in settings_schema()], ensure_ascii=False, indent=2))
        return
    if args.settings_snapshot:
        print(json.dumps(settings_snapshot(), ensure_ascii=False, indent=2))
        return
    if args.reset_settings:
        print(json.dumps(asdict(reset_settings()), ensure_ascii=False, indent=2))
        return
    if args.save_settings:
        save_settings(settings)
        print("[OK] settings saved")
        return
    if args.shortcut_report:
        from .shortcuts import shortcut_report

        print(json.dumps(asdict(shortcut_report(settings)), ensure_ascii=False, indent=2))
        return
    if args.file_report is not None:
        from .file_jobs import pipeline_report

        print(json.dumps(asdict(pipeline_report(args.file_report or None)), ensure_ascii=False, indent=2))
        return
    if args.transcribe_file:
        from .file_jobs import FileTranscriptionOptions, transcribe_file

        result = transcribe_file(
            FileTranscriptionOptions(
                path=args.transcribe_file,
                output_dir=args.output_dir,
                language=settings.language,
                model_size=args.model_size,
                device=args.device,
                compute_type=args.compute_type,
                diarize=args.diarize,
                diarization_backend=args.diarization_backend,
                formats=args.export_format or ["json", "txt", "srt", "vtt"],
            )
        )
        print(json.dumps(asdict(result), ensure_ascii=False, indent=2))
        sys.exit(0 if result.ok else 2)
    if args.daemon_hotkeys:
        asyncio.run(daemon_hotkeys_main(args))
        return
    if args.meeting_reprocess:
        from .meeting import reprocess

        print(asyncio.run(reprocess(Path(args.meeting_reprocess).expanduser(), settings, settings.language)))
        return

    from .platforms import check_dependencies

    check_dependencies(settings.paste.mode, settings.engine.name)

    # OverlayPopup owns a separate Qt child process, so the daemon need not
    # import the optional tray implementation or run a second Qt event loop.
    # Importing the removed DictationTray used to disable the overlay silently.
    overlay = None if args.no_ui else make_overlay(settings)
    asyncio.run(daemon_main(args, overlay) if args.daemon else main(args, overlay))
