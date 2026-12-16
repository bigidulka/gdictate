from __future__ import annotations

import asyncio
import json
import os
import secrets
from collections import deque
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from .constants import CONTROL_PORT, VERSION
from .models import AppEvent

if TYPE_CHECKING:
    from aiohttp import web
    from .app import Dictation


CONTROL_TOKEN_ENV = "GDICTATE_CONTROL_TOKEN"
IPC_VERSION = 2


def _control_token_file() -> Path:
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))).expanduser()
    return config_home / "gdictate" / "control-token"


def control_token() -> str:
    """Load/create per-user IPC bearer token without exposing it in settings."""
    value = os.environ.get(CONTROL_TOKEN_ENV, "").strip()
    if value:
        return value
    token_file = _control_token_file()
    try:
        value = token_file.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        token_file.parent.mkdir(parents=True, exist_ok=True)
        value = secrets.token_urlsafe(32)
        try:
            fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            value = token_file.read_text(encoding="utf-8").strip()
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(value)
                handle.flush()
                os.fsync(handle.fileno())
    if not value:
        raise RuntimeError(f"empty gdictate control token: {token_file}")
    if len(value) < 32 or any(char.isspace() for char in value):
        raise RuntimeError(f"invalid gdictate control token: {token_file}")
    return value


def _authorization_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {control_token()}"}


def _build_control_app(server: "ControlServer"):
    from aiohttp import web

    token_key = web.AppKey("control_token", str)

    @web.middleware
    async def authorize_control(request: web.Request, handler):
        candidate = request.headers.get("Authorization", "")
        token = candidate[7:] if candidate.startswith("Bearer ") else ""
        if request.path == "/events" and not token:
            protocols = [part.strip() for part in request.headers.get("Sec-WebSocket-Protocol", "").split(",")]
            if len(protocols) == 2 and protocols[0] == "gdictate":
                token = protocols[1]
        if not token or not secrets.compare_digest(token, request.app[token_key]):
            return web.json_response({"ok": False, "error": "unauthorized"}, status=401)
        return await handler(request)

    app = web.Application(middlewares=[authorize_control])
    app[token_key] = control_token()
    app.router.add_get("/status", server._status)
    app.router.add_post("/start", server._start)
    app.router.add_post("/stop", server._stop)
    app.router.add_post("/toggle", server._toggle)
    app.router.add_get("/file-jobs", server._file_jobs)
    app.router.add_post("/file-jobs", server._file_job_start)
    app.router.add_get(r"/file-jobs/{job_id}", server._file_job_status)
    app.router.add_post(r"/file-jobs/{job_id}/cancel", server._file_job_cancel)
    app.router.add_get("/meeting", server._meeting_status)
    app.router.add_post(r"/meeting/{action}", server._meeting_action)
    app.router.add_post("/shutdown", server._shutdown_handler)
    app.router.add_get("/events", server._events_handler)
    return app


class ControlServer:
    def __init__(self, dictation: "Dictation", host: str = "127.0.0.1", port: int = CONTROL_PORT):
        from .file_jobs import FileJobManager

        self.dictation = dictation
        self.host = host
        self.port = port
        self._runner = None
        self._shutdown = asyncio.Event()
        self._events: deque[dict] = deque(maxlen=100)
        self._sockets: set = set()
        self.file_jobs = FileJobManager(self._emit_raw)
        self.meeting = None  # MeetingController, attached by the daemon

    def on_event(self, event: AppEvent) -> None:
        data = {"ipc_version": IPC_VERSION, "type": event.type, **event.payload}
        self._emit_raw(data)

    def _emit_raw(self, data: dict) -> None:
        event_type = data.get("type", "")
        if event_type not in ("transcript.interim", "transcript.final", "meeting.live"):
            self._events.append(_history_safe(data))
        for ws in list(self._sockets):
            if ws.closed:
                self._sockets.discard(ws)
                continue
            asyncio.create_task(ws.send_json(data))

    async def start(self) -> None:
        from aiohttp import web

        app = _build_control_app(self)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.host, self.port)
        await site.start()
        print(f"[IPC] http://{self.host}:{self.port}", flush=True)

    async def wait_closed(self) -> None:
        await self._shutdown.wait()

    def request_shutdown(self) -> None:
        self._shutdown.set()

    async def close(self) -> None:
        for ws in list(self._sockets):
            await ws.close()
        self._sockets.clear()
        if self._runner:
            await self._runner.cleanup()
        await self.file_jobs.close()

    async def _json(self, request: web.Request) -> dict:
        if not request.can_read_body:
            return {}
        try:
            data = await request.json()
        except json.JSONDecodeError:
            return {}
        return data if isinstance(data, dict) else {}

    async def _status(self, _request: web.Request) -> web.Response:
        from aiohttp import web

        return web.json_response(
            {"ok": True, "version": VERSION, "ipc_version": IPC_VERSION, **self.dictation.status()}
        )

    async def _start(self, request: web.Request) -> web.Response:
        from aiohttp import web

        data = await self._json(request)
        source = data.get("source")
        if source not in (None, "mic", "speakers", "both"):
            return web.json_response({"ok": False, "error": "invalid source"}, status=400)
        await self.dictation.start_recording(source)
        return web.json_response({"ok": True, "ipc_version": IPC_VERSION, **self.dictation.status()})

    async def _stop(self, _request: web.Request) -> web.Response:
        from aiohttp import web

        text = await self.dictation.stop_recording()
        return web.json_response(
            {"ok": True, "ipc_version": IPC_VERSION, "text_length": len(text), **self.dictation.status()}
        )

    async def _toggle(self, request: web.Request) -> web.Response:
        from aiohttp import web

        data = await self._json(request)
        source = data.get("source")
        if source not in (None, "mic", "speakers", "both"):
            return web.json_response({"ok": False, "error": "invalid source"}, status=400)
        await self.dictation.toggle(source)
        return web.json_response({"ok": True, "ipc_version": IPC_VERSION, **self.dictation.status()})

    async def _file_jobs(self, _request: web.Request) -> web.Response:
        from aiohttp import web

        return web.json_response({"ok": True, "jobs": [asdict(job) for job in self.file_jobs.list()]})

    async def _file_job_start(self, request: web.Request) -> web.Response:
        from aiohttp import web
        from .file_jobs import FileTranscriptionOptions

        data = await self._json(request)
        path = str(data.get("path") or "").strip()
        if not path:
            return web.json_response({"ok": False, "error": "path required"}, status=400)
        formats = data.get("formats") or ["json", "txt", "srt", "vtt"]
        if not isinstance(formats, list):
            formats = ["json", "txt", "srt", "vtt"]
        job = await self.file_jobs.start(
            FileTranscriptionOptions(
                path=path,
                output_dir=data.get("output_dir") or None,
                language=data.get("language") or self.dictation.language,
                model_size=data.get("model_size") or "small",
                device=data.get("device") or "auto",
                compute_type=data.get("compute_type") or "default",
                diarize=bool(data.get("diarize")),
                diarization_backend=data.get("diarization_backend") or data.get("diarizationBackend") or "auto",
                formats=[str(fmt) for fmt in formats],
            )
        )
        return web.json_response({"ok": True, "job": asdict(job)})

    async def _file_job_status(self, request: web.Request) -> web.Response:
        from aiohttp import web

        job = self.file_jobs.get(request.match_info["job_id"])
        if not job:
            return web.json_response({"ok": False, "error": "job not found"}, status=404)
        return web.json_response({"ok": True, "job": asdict(job)})

    async def _file_job_cancel(self, request: web.Request) -> web.Response:
        from aiohttp import web

        job = self.file_jobs.cancel(request.match_info["job_id"])
        if not job:
            return web.json_response({"ok": False, "error": "job not found"}, status=404)
        return web.json_response({"ok": True, "job": asdict(job)})

    async def _meeting_status(self, _request: web.Request) -> web.Response:
        from aiohttp import web

        if not self.meeting:
            return web.json_response({"ok": False, "error": "meeting recorder disabled"}, status=404)
        return web.json_response({"ok": True, "meeting": self.meeting.snapshot()})

    async def _meeting_action(self, request: web.Request) -> web.Response:
        from aiohttp import web

        if not self.meeting:
            return web.json_response({"ok": False, "error": "meeting recorder disabled"}, status=404)
        action = request.match_info["action"]
        handlers = {
            "start": self.meeting.start,
            "stop": self.meeting.stop,
            "pause": self.meeting.pause,
            "resume": self.meeting.resume,
            "request": self.meeting.request,
            "copy": self.meeting.copy_dialogue,
        }
        if action == "toggle":
            handler = self.meeting.stop if self.meeting.active else self.meeting.start
        else:
            handler = handlers.get(action)
        if not handler:
            return web.json_response({"ok": False, "error": "unknown meeting action"}, status=400)
        try:
            await handler()
        except Exception as exc:
            return web.json_response({"ok": False, "error": str(exc), "meeting": self.meeting.snapshot()}, status=500)
        return web.json_response({"ok": True, "meeting": self.meeting.snapshot()})

    async def _shutdown_handler(self, _request: web.Request) -> web.Response:
        from aiohttp import web

        self._shutdown.set()
        return web.json_response({"ok": True})

    async def _events_handler(self, request: web.Request) -> web.WebSocketResponse:
        import aiohttp
        from aiohttp import web

        ws = web.WebSocketResponse(protocols=("gdictate",))
        await ws.prepare(request)
        self._sockets.add(ws)
        for event in self._events:
            await ws.send_json(event)
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.ERROR:
                    break
        finally:
            self._sockets.discard(ws)
        return ws


def _history_safe(value):
    if isinstance(value, dict):
        return {key: _history_safe(item) for key, item in value.items() if key not in {"text", "segments"}}
    if isinstance(value, list):
        return [_history_safe(item) for item in value]
    return value


def _http_control_request(
    method: str,
    path: str,
    payload: Optional[dict] = None,
    port: int = CONTROL_PORT,
    timeout_seconds: float = 3.0,
) -> dict:
    """Minimal stdlib HTTP client for CLI control commands (avoids aiohttp startup)."""
    import http.client
    import urllib.error

    body_bytes: Optional[bytes] = None
    headers = _authorization_headers()
    if method == "POST":
        body_bytes = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout_seconds)
    try:
        conn.request(method, path, body=body_bytes, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        data = json.loads(raw.decode("utf-8", errors="replace"))
        if resp.status >= 400:
            raise RuntimeError(data.get("error", f"HTTP {resp.status}"))
        return data
    except (OSError, http.client.HTTPException, json.JSONDecodeError, urllib.error.URLError) as exc:
        raise ConnectionError(str(exc)) from exc
    finally:
        conn.close()


async def post_control(
    path: str,
    payload: Optional[dict] = None,
    port: int = CONTROL_PORT,
    timeout_seconds: float = 3.0,
) -> dict:
    return _http_control_request("POST", path, payload=payload, port=port, timeout_seconds=timeout_seconds)


async def get_status(port: int = CONTROL_PORT) -> dict:
    return await get_control("/status", port=port)


async def get_control(path: str, port: int = CONTROL_PORT) -> dict:
    return _http_control_request("GET", path, port=port, timeout_seconds=2.0)
