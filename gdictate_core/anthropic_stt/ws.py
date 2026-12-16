"""WebSocket transport for the voice-dictation stream (ws.py).

Behavior parity with the official Claude Code client's voice_stream connector,
verified against the installed Bun-compiled binary:

  * Transport: prefers Bun's native ``ws`` module (via ``bun_ws_bridge.mjs``)
    so TLS ClientHello (BoringSSL, cipher/extension order, ALPN ``http/1.1``)
    and HTTP/1.1 Upgrade header order/casing are byte-identical to Claude Code.
    Falls back to Python ``websockets`` when ``bun`` is unavailable (or when
    ``GDICTATE_CLAUDE_TRANSPORT=python`` is set, e.g. in unit tests).
  * On open: send ``{"type":"KeepAlive"}`` immediately, then every 8 s.
  * Audio: raw binary frames, PCM16LE 16 kHz mono, coalesced to ≤32 000 bytes.
  * Finish: send ``{"type":"CloseStream"}``; the last interim is promoted to
    final if the stream closes or times out without ``TranscriptEndpoint``
    (exact ``safety=5s`` and ``noData=1.5s`` timers).
  * Server frames (JSON text):
      ``{"type":"TranscriptInterim"|"TranscriptText", "data": str}`` -> interim
      ``{"type":"TranscriptEndpoint"}``                              -> final
      ``{"type":"TranscriptError", "description"?, "error_code"?}``
      ``{"type":"error", "message"?}``
  * Upgrade rejected 4xx -> no retry (``AuthRejectedError`` / ``ChallengeError``);
    anything else -> one retry with backoff (``ConnectionFailedError`` after).
  * Close codes 1000/1005 are normal; other codes surface as errors.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import websockets

from . import fingerprint
from .exceptions import (
    AuthRejectedError,
    ChallengeError,
    ConnectionFailedError,
    SttError,
    StreamClosedError,
    TranscriptionError,
)

log = logging.getLogger(__name__)

_BUN_BRIDGE_SCRIPT = Path(__file__).resolve().parent / "bun_ws_bridge.mjs"


def find_bun_binary() -> str | None:
    """Locate the ``bun`` executable (checked in PATH and ``~/.bun/bin/bun``)."""
    mode = os.environ.get("GDICTATE_CLAUDE_TRANSPORT", "auto").strip().lower()
    if mode in ("python", "websockets"):
        return None
    env_bin = os.environ.get("GDICTATE_BUN_BIN", "").strip()
    if env_bin and os.access(env_bin, os.X_OK):
        return env_bin
    found = shutil.which("bun")
    if found:
        return found
    home_bun = Path.home() / ".bun" / "bin" / "bun"
    if home_bun.is_file() and os.access(home_bun, os.X_OK):
        return str(home_bun)
    return None


@dataclass
class TranscriptEvent:
    text: str
    is_final: bool


class VoiceStreamSession:
    """One dictation stream: connect, stream audio, finalize, read events."""

    def __init__(
        self,
        bearer_token: str,
        language: str = "en",
        keyterms: list[str] | None = None,
        base_ws_url: str = fingerprint.BASE_WS_URL,
        connect_timeout_s: float = 20.0,
        transport: str = "auto",
    ):
        self._token = bearer_token
        self._language = language
        self._keyterms = keyterms
        self._base = base_ws_url
        self._connect_timeout = connect_timeout_s
        self._transport_pref = transport
        self._ws: Any = None  # websockets.ClientConnection or _BunWsHandle
        self._bun_proc: asyncio.subprocess.Process | None = None
        self._receiver_task: asyncio.Task | None = None
        self._keepalive_task: asyncio.Task | None = None
        self._closed_after_finalize = False
        self._events: asyncio.Queue[TranscriptEvent | SttError] = asyncio.Queue()
        self._last_interim = ""
        self._got_endpoint = False
        self._ws_connected = False
        self.handshake_headers: dict[str, str] = {}
        self.transport_name: str = "unconnected"

    # -- lifecycle ----------------------------------------------------------

    def _select_bun(self) -> str | None:
        if self._transport_pref in ("python", "websockets"):
            return None
        if not _BUN_BRIDGE_SCRIPT.is_file():
            return None
        return find_bun_binary()

    async def connect(self) -> "VoiceStreamSession":
        url = fingerprint.build_stream_url(language=self._language).replace(
            fingerprint.BASE_WS_URL, self._base, 1
        )
        headers = fingerprint.handshake_headers(self._token, self._keyterms)
        log.debug(
            "connecting %s (headers: %s)",
            url,
            {k: (v if k != "Authorization" else "<redacted>") for k, v in headers.items()},
        )
        bun_bin = self._select_bun()
        if bun_bin:
            await self._connect_bun(bun_bin, url, headers)
            return self
        await self._connect_python(url, headers)
        return self

    async def _connect_bun(self, bun_bin: str, url: str, headers: dict[str, str]) -> None:
        last_exc: Exception | None = None
        for attempt in (1, 2):  # official client retries once on non-4xx
            try:
                await self._connect_bun_once(bun_bin, url, headers)
                self.transport_name = "bun-ws"
                return
            except (AuthRejectedError, ChallengeError):
                raise
            except Exception as exc:
                last_exc = exc
                await self._terminate_bun()
            if attempt == 1:
                log.warning("bun ws connect failed (%s); retrying once with backoff", last_exc)
                await asyncio.sleep(1.0)
        raise ConnectionFailedError(
            f"could not establish the voice stream after retry: {last_exc}. "
            "Check network/DNS/proxy and try again."
        ) from last_exc

    async def _connect_bun_once(self, bun_bin: str, url: str, headers: dict[str, str]) -> None:
        proc = await asyncio.create_subprocess_exec(
            bun_bin,
            str(_BUN_BRIDGE_SCRIPT),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._bun_proc = proc
        assert proc.stdin is not None and proc.stdout is not None
        cmd = {
            "op": "open",
            "url": url,
            "headers": headers,
            "timeoutMs": int(self._connect_timeout * 1000),
        }
        proc.stdin.write((json.dumps(cmd) + "\n").encode("utf-8"))
        await proc.stdin.drain()

        deadline = asyncio.get_running_loop().time() + self._connect_timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError("WebSocket handshake timed out")
            raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
            if not raw_line:
                raise ConnectionFailedError("bun ws bridge exited before handshake completed")
            try:
                msg = json.loads(raw_line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            ev = msg.get("ev")
            if ev == "upgrade_headers":
                hdrs = msg.get("headers") or {}
                if isinstance(hdrs, dict):
                    self.handshake_headers = {str(k): str(v) for k, v in hdrs.items()}
            elif ev == "open":
                hdrs = msg.get("headers") or {}
                if isinstance(hdrs, dict) and hdrs and not self.handshake_headers:
                    self.handshake_headers = {str(k): str(v) for k, v in hdrs.items()}
                self._ws = _BunWsHandle(proc)
                self._ws_connected = True
                self._receiver_task = asyncio.create_task(
                    self._run_bun_receiver(proc), name="stt-bun-receiver"
                )
                return
            elif ev == "upgrade_rejected":
                status = int(msg.get("status") or 0)
                hdrs = {str(k).lower(): str(v) for k, v in (msg.get("headers") or {}).items()}
                await self._terminate_bun()
                if 400 <= status < 500:
                    if "cf-mitigated" in hdrs:
                        raise ChallengeError(
                            f"WebSocket upgrade rejected with HTTP {status} "
                            "(Cloudflare challenge, cf-mitigated present). Change egress IP or "
                            "solve the challenge in a browser; do not hammer this."
                        )
                    raise AuthRejectedError(
                        f"WebSocket upgrade rejected with HTTP {status}. "
                        "401 = token is not a valid claude.ai OAuth token (API keys are "
                        "rejected by this endpoint). Run `claude` to refresh your sign-in."
                    )
                raise ConnectionFailedError(f"WebSocket upgrade rejected with HTTP {status}")
            elif ev == "error":
                raise ConnectionFailedError(str(msg.get("message") or "WebSocket error"))
            elif ev == "close":
                code = msg.get("code", 1005)
                reason = msg.get("reason", "")
                raise ConnectionFailedError(
                    f"connection closed before open: code {code}"
                    + (f" — {reason}" if reason else "")
                )

    async def _connect_python(self, url: str, headers: dict[str, str]) -> None:
        last_exc: Exception | None = None
        for attempt in (1, 2):  # official client retries once on non-4xx
            try:
                self._ws = await websockets.connect(
                    url,
                    additional_headers=headers,
                    open_timeout=self._connect_timeout,
                    max_size=None,
                    ping_interval=None,  # keepalive is app-level here
                )
                break
            except websockets.InvalidStatus as e:
                status = e.response.status_code
                hdrs = {k.lower(): v for k, v in e.response.headers.items()}
                if 400 <= status < 500:
                    if "cf-mitigated" in hdrs:
                        raise ChallengeError(
                            f"WebSocket upgrade rejected with HTTP {status} "
                            "(Cloudflare challenge, cf-mitigated present). Change egress IP or "
                            "solve the challenge in a browser; do not hammer this."
                        ) from e
                    raise AuthRejectedError(
                        f"WebSocket upgrade rejected with HTTP {status}. "
                        "401 = token is not a valid claude.ai OAuth token (API keys are "
                        "rejected by this endpoint). Run `claude` to refresh your sign-in."
                    ) from e
                last_exc = e
            except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as e:
                last_exc = e
            if attempt == 1:
                log.warning("connect failed (%s); retrying once with backoff", last_exc)
                await asyncio.sleep(1.0)
        else:
            raise ConnectionFailedError(
                f"could not establish the voice stream after retry: {last_exc}. "
                "Check network/DNS/proxy and try again."
            ) from last_exc

        assert self._ws is not None
        self._ws_connected = True
        self.transport_name = "python-websockets"
        self.handshake_headers = dict(self._ws.response.headers)
        await self._ws.send(fingerprint.KEEPALIVE_FRAME)  # parity: initial KeepAlive
        self._receiver_task = asyncio.create_task(self._run_receiver(), name="stt-receiver")
        self._keepalive_task = asyncio.create_task(self._keepalive_loop(), name="stt-keepalive")

    async def _keepalive_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(fingerprint.KEEPALIVE_INTERVAL_S)
                if self._ws is not None and not isinstance(self._ws, _BunWsHandle):
                    if self._ws.state is not websockets.protocol.State.CLOSED:
                        with contextlib.suppress(websockets.WebSocketException):
                            await self._ws.send(fingerprint.KEEPALIVE_FRAME)
        except asyncio.CancelledError:
            pass

    # -- sending ------------------------------------------------------------

    async def send_audio(self, pcm: bytes) -> None:
        """Send one audio frame. PCM16LE mono 16 kHz; caller chunks to
        ≤ MAX_AUDIO_FRAME_BYTES (the client facade does this for you)."""
        if self._ws is None:
            raise ConnectionFailedError("stream is not open — call connect() first")
        if self._closed_after_finalize:
            raise StreamClosedError(
                "audio dropped: CloseStream was already sent (finalize() was called)"
            )
        if isinstance(self._ws, _BunWsHandle):
            if not self._ws.is_open:
                raise ConnectionFailedError("stream is not open — call connect() first")
            await self._ws.send_audio(pcm)
            return
        if self._ws.state is not websockets.protocol.State.OPEN:
            raise ConnectionFailedError("stream is not open — call connect() first")
        await self._ws.send(pcm)

    async def request_close(self) -> None:
        """Send CloseStream WITHOUT consuming the event queue — for callers
        that run their own events() consumer and want to decide how the final
        transcript is dispatched (e.g. gdictate's engine relay). Safe to call
        twice; audio sends after this raise StreamClosedError (client parity).
        """
        if self._closed_after_finalize:
            return
        self._closed_after_finalize = True
        if self._ws is None:
            return
        if isinstance(self._ws, _BunWsHandle):
            if self._ws.is_open:
                await self._ws.send_close_stream()
            return
        if self._ws.state is websockets.protocol.State.OPEN:
            await self._ws.send(fingerprint.CLOSE_FRAME)

    async def finalize(self, on_interim=None) -> str:
        """Send CloseStream and wait for the final transcript.

        Replicates the official client's dual timer (``safety=5.0s``,
        ``noData=1.5s`` cancelled upon any interim/text received after
        ``CloseStream``); promotes the last interim to final if the stream
        closes or times out without ``TranscriptEndpoint``.

        NOTE: finalize() consumes the event queue itself. Use EITHER
        finalize() (simple transcription) OR the events() iterator (live
        streaming) on a given session — never both.
        """
        if self._closed_after_finalize:
            return self._last_interim
        await self.request_close()
        text = ""
        loop = asyncio.get_running_loop()
        now = loop.time()
        safety_deadline = now + fingerprint.FINALIZE_SAFETY_TIMEOUT_S
        no_data_deadline: float | None = now + fingerprint.FINALIZE_NO_DATA_TIMEOUT_S
        try:
            while True:
                now = loop.time()
                next_deadline = (
                    min(safety_deadline, no_data_deadline)
                    if no_data_deadline is not None
                    else safety_deadline
                )
                remaining = next_deadline - now
                if remaining <= 0:
                    return text or self._last_interim
                try:
                    item = await asyncio.wait_for(self._events.get(), timeout=remaining)
                except asyncio.TimeoutError:
                    return text or self._last_interim
                if isinstance(item, SttError):
                    if isinstance(item, TranscriptionError) and (text or self._last_interim):
                        # salvage partial transcript, client parity
                        return text or self._last_interim
                    raise item
                if item is _STREAM_ENDED:
                    return text or self._last_interim
                if item.is_final:
                    return item.text or text
                # Parity: any interim/text after CloseStream cancels noData timer.
                no_data_deadline = None
                if item.text:
                    if on_interim:
                        on_interim(item.text)
                    text = item.text
        finally:
            await self.close()

    async def _terminate_bun(self) -> None:
        proc, self._bun_proc = self._bun_proc, None
        if proc is None:
            return
        if proc.stdin and not proc.stdin.is_closing():
            with contextlib.suppress(OSError):
                proc.stdin.write(b'{"op":"close"}\n')
                await proc.stdin.drain()
                proc.stdin.close()
        if proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=0.5)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()

    async def close(self) -> None:
        for task in (self._keepalive_task, self._receiver_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._keepalive_task = None
        self._receiver_task = None
        if isinstance(self._ws, _BunWsHandle):
            self._ws = None
            await self._terminate_bun()
            return
        if self._ws is not None:
            with contextlib.suppress(websockets.WebSocketException):
                await self._ws.close()
            self._ws = None
        await self._terminate_bun()

    # -- receiving ----------------------------------------------------------

    async def events(self):
        """Yield TranscriptEvent objects as they arrive, until the stream
        closes. Interim events carry the current cumulative hypothesis.

        The receiver task is started by connect() and shared with finalize();
        use EITHER events() or finalize() as the consumer, not both.
        """
        if self._ws is None:
            raise ConnectionFailedError("stream is not open — call connect() first")
        while True:
            item = await self._events.get()
            if isinstance(item, SttError):
                raise item
            if item is _STREAM_ENDED:
                break
            yield item

    def _dispatch_text_frame(self, raw: str) -> None:
        try:
            frame = json.loads(raw)
        except json.JSONDecodeError:
            log.warning("unparseable frame: %.120s", raw)
            return
        ftype = frame.get("type")
        if ftype in ("TranscriptInterim", "TranscriptText"):
            data = frame.get("data") or ""
            if data:
                self._last_interim = data
                self._events.put_nowait(TranscriptEvent(data, is_final=False))
        elif ftype == "TranscriptEndpoint":
            self._got_endpoint = True
            final = self._last_interim
            self._last_interim = ""
            self._events.put_nowait(TranscriptEvent(final, is_final=True))
        elif ftype == "TranscriptError":
            if self._last_interim and not self._got_endpoint:
                self._events.put_nowait(TranscriptEvent(self._last_interim, is_final=True))
                self._last_interim = ""
            self._events.put_nowait(
                TranscriptionError(
                    frame.get("description") or frame.get("error_code") or "unknown transcription error",
                    error_code=frame.get("error_code"),
                    description=frame.get("description"),
                )
            )
        elif ftype == "error":
            if self._last_interim and not self._got_endpoint:
                self._events.put_nowait(TranscriptEvent(self._last_interim, is_final=True))
                self._last_interim = ""
            self._events.put_nowait(
                TranscriptionError(
                    frame.get("message")
                    or f"unstructured error frame (keys: {','.join(frame.keys())})"
                )
            )
        else:
            log.debug("ignoring frame type %r", ftype)

    async def _run_bun_receiver(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                try:
                    msg = json.loads(raw_line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                ev = msg.get("ev")
                if ev == "message":
                    self._dispatch_text_frame(str(msg.get("text") or ""))
                elif ev == "error":
                    if self._last_interim and not self._got_endpoint:
                        self._events.put_nowait(TranscriptEvent(self._last_interim, is_final=True))
                        self._last_interim = ""
                    self._events.put_nowait(
                        ConnectionFailedError(str(msg.get("message") or "WebSocket error"))
                    )
                elif ev == "close":
                    code = int(msg.get("code") or 1005)
                    reason = str(msg.get("reason") or "")
                    if code not in (1000, 1005) and not self._closed_after_finalize:
                        self._events.put_nowait(
                            ConnectionFailedError(
                                f"connection closed: code {code}"
                                + (f" — {reason}" if reason else "")
                            )
                        )
                    if self._last_interim and not self._got_endpoint:
                        self._events.put_nowait(TranscriptEvent(self._last_interim, is_final=True))
                        self._last_interim = ""
                    break
        except asyncio.CancelledError:
            raise
        finally:
            if self._last_interim and not self._got_endpoint:
                self._events.put_nowait(TranscriptEvent(self._last_interim, is_final=True))
                self._last_interim = ""
            self._events.put_nowait(_STREAM_ENDED)

    async def _run_receiver(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                if isinstance(raw, bytes):
                    log.debug("unexpected binary frame (%d bytes)", len(raw))
                    continue
                self._dispatch_text_frame(raw)
        except websockets.ConnectionClosed as e:
            if e.code not in (1000, 1005) and not self._closed_after_finalize:
                self._events.put_nowait(
                    ConnectionFailedError(
                        f"connection closed: code {e.code}"
                        + (f" — {e.reason}" if e.reason else "")
                    )
                )
            # Parity: promote unreported interim to final on close.
            if self._last_interim and not self._got_endpoint:
                self._events.put_nowait(TranscriptEvent(self._last_interim, is_final=True))
                self._last_interim = ""
        finally:
            self._events.put_nowait(_STREAM_ENDED)


class _BunWsHandle:
    """Thin async handle wrapping the bun_ws_bridge.mjs stdin pipe."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self._proc = proc

    @property
    def is_open(self) -> bool:
        return (
            self._proc.returncode is None
            and self._proc.stdin is not None
            and not self._proc.stdin.is_closing()
        )

    async def send_audio(self, pcm: bytes) -> None:
        assert self._proc.stdin is not None
        payload = json.dumps({"op": "audio", "b64": base64.b64encode(pcm).decode("ascii")}) + "\n"
        self._proc.stdin.write(payload.encode("ascii"))
        await self._proc.stdin.drain()

    async def send_close_stream(self) -> None:
        assert self._proc.stdin is not None
        self._proc.stdin.write(b'{"op":"close_stream"}\n')
        await self._proc.stdin.drain()


class _StreamEnded:
    def __repr__(self):
        return "<stream-ended>"


_STREAM_ENDED = _StreamEnded()
