"""Anthropic (claude.ai) live dictation engine for gdictate.

Wraps the vendored anthropic_stt client — a byte-parity reimplementation of
the speech-to-text WebSocket stream used by Claude Code `/voice` and Claude
Desktop dictation — behind gdictate's SpeechEngine protocol.

Why this engine exists: Chrome Web Speech needs a managed Chrome profile and
the ChatGPT/OpenAI engines only give you a final transcript after release.
This engine streams live interim hypotheses from Anthropic's own dictation
service, tuned for coding vocabulary, authenticated with the claude.ai
account token from `~/.claude/.credentials.json` (created by signing in with
the Claude Code CLI once). No API key, no browser, no local bridge.

Unofficial, reverse-engineered surface: Anthropic could change or gate it at
any time, and using it is on your ToS risk (dictation itself is free and
consumes no Claude messages/tokens).
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from pathlib import Path
from typing import Callable, Optional

from .anthropic_stt import (
    AnthropicVoiceClient,
    NoTokenError,
    SttError,
    VoiceStreamSession,
    fingerprint,
)
from .anthropic_stt.auth import ClaudeCredentialsFileProvider, default_provider
from .audio_capture import PipeWireCapture, WindowsSoundDeviceCapture
from .models import TranscriptResult

# The official client always seeds recognition hints with this vocabulary
# (FUr() in Claude Code 2.1.330) — replicated for wire parity.
DEFAULT_KEYTERMS = [
    "MCP", "symlink", "grep", "regex", "localhost", "codebase", "TypeScript",
    "JSON", "OAuth", "webhook", "gRPC", "dotfiles", "subagent", "worktree",
]

# Dictation languages supported by the endpoint (official docs list).
SUPPORTED_LANGUAGES = {
    "cs", "da", "de", "el", "en", "es", "fr", "hi", "id", "it", "ja", "ko",
    "nl", "no", "pl", "pt", "ru", "sv", "tr", "uk",
}


def normalize_language(language: str) -> str:
    """Map gdictate's BCP-47 (ru-RU) to the endpoint's short codes (ru),
    falling back to en for unsupported languages — exactly what the official
    client does when the configured language isn't in the supported list."""
    code = (language or "en").strip().replace("_", "-").split("-")[0].lower()
    return code if code in SUPPORTED_LANGUAGES else "en"


def _capture_class():
    if os.name == "nt":
        return WindowsSoundDeviceCapture
    return PipeWireCapture


class AnthropicDictationEngine:
    """Live interim + final dictation via Anthropic's voice_stream endpoint.

    Capture reuses gdictate's native recorders at 16 kHz mono s16, so the
    growing WAV can be tailed and streamed frame-by-frame — the same
    "buffer while connecting, then coalesce to 32 000-byte frames" shape the
    official client uses.
    """

    name = "claude"

    def __init__(
        self,
        language: str = "ru-RU",
        *,
        debug: bool = False,
        token: str = "",
        credentials_file: str = "",
        keyterms: str = "",
    ) -> None:
        self.language = normalize_language(language)
        self.debug = debug
        self._token = token.strip()
        self._credentials_file = credentials_file.strip() or os.environ.get(
            "GDICTATE_CLAUDE_CREDENTIALS_FILE", ""
        )
        self._extra_keyterms = [t.strip() for t in keyterms.split(",") if t.strip()] or [
            t.strip() for t in os.environ.get("GDICTATE_CLAUDE_KEYTERMS", "").split(",") if t.strip()
        ]
        self._on_transcript: Optional[Callable[[TranscriptResult], None]] = None
        self._client: Optional[AnthropicVoiceClient] = None
        self._session: Optional[VoiceStreamSession] = None
        self._capture = None
        self._audio_path: Optional[Path] = None
        self._started = asyncio.Event()
        self._stream_task: Optional[asyncio.Task] = None
        self._session_task: Optional[asyncio.Task] = None
        self.capture_source: Optional[str] = None
        # Track final segments accumulated across multiple TranscriptEndpoints
        # within a single recording session (official Claude Code parity:
        # `if (this.#o) this.#o += " "; this.#o += s.trim()`).
        self._final_segments: list[str] = []
        self._last_interim = ""
        self._final_event = asyncio.Event()
        self.on_audio_path: Optional[Callable[[Optional[Path]], None]] = None

    # -- SpeechEngine protocol ----------------------------------------------

    async def start(self, on_transcript=None) -> None:
        self._on_transcript = on_transcript
        provider = (
            default_provider(self._token)
            if not self._credentials_file
            else ClaudeCredentialsFileProvider(self._credentials_file)
        )
        try:
            # Fail fast with an actionable message if there is no sign-in.
            provider.get_token()
        except NoTokenError as exc:
            raise RuntimeError(
                f"claude engine needs a claude.ai sign-in: {exc} "
                "(install Claude Code, run `claude`, sign in once; after that "
                "~/.claude/.credentials.json exists and this engine reads it)"
            ) from exc
        self._client = AnthropicVoiceClient(token_provider=provider)

    async def wait_ready(self, timeout: float = 15.0) -> None:
        if self._client is None:
            raise RuntimeError("claude engine not started")

    async def wait_started(self, timeout: float = 1.0) -> None:
        await asyncio.wait_for(self._started.wait(), timeout=timeout)

    async def start_recognition(self) -> None:
        if self._client is None:
            raise RuntimeError("claude engine not started")
        if self._session is not None:
            raise RuntimeError("recognition already in progress")
        keyterms = DEFAULT_KEYTERMS + self._extra_keyterms
        source = self.capture_source or ""
        capture_cls = _capture_class()
        if not capture_cls.available():
            raise RuntimeError(
                "no native capture backend for the claude engine "
                "(pw-record on Linux / sounddevice on Windows)"
            )
        tmp = tempfile.mkdtemp(prefix="gdictate-claude-")
        self._audio_path = Path(tmp) / "dictation.wav"
        self._capture = capture_cls(
            self._audio_path,
            source if source else None,
            rate=fingerprint.SAMPLE_RATE,
            channels=fingerprint.CHANNELS,
            debug=self.debug,
        )
        await self._capture.start()
        if self.on_audio_path:
            try:
                self.on_audio_path(self._audio_path)
            except Exception:
                pass
        self._started.set()
        self._session_task = asyncio.create_task(self._connect_and_stream(keyterms))

    async def stop_recognition(self) -> None:
        capture = self._capture
        if capture:
            await capture.stop()  # finalize the file first, then let the tailer flush
        self._capture = None
        # Let the tailer flush everything it has captured (it ends once
        # _capture is None and the buffer is empty).
        if self._session_task:
            await asyncio.gather(self._session_task, return_exceptions=True)
            self._session_task = None
        session, self._session = self._session, None
        if session is not None:
            self._final_event.clear()
            try:
                await session.request_close()
                # Wait for post-CloseStream TranscriptEndpoint or stream close
                # (official client uses safety=5s / noData=1.5s).
                await asyncio.wait_for(
                    self._final_event.wait(),
                    timeout=fingerprint.FINALIZE_SAFETY_TIMEOUT_S + 0.5,
                )
            except (SttError, asyncio.TimeoutError) as exc:
                if self.debug:
                    print(f"[CLAUDE] finalize failed: {exc}", flush=True)
            await session.close()
        if self._stream_task:
            await asyncio.gather(self._stream_task, return_exceptions=True)
            self._stream_task = None
        text = self._assembled_text()
        if text and self._on_transcript:
            self._on_transcript(TranscriptResult(text=text, is_final=True, confidence=1.0))
        self._final_segments.clear()
        self._last_interim = ""
        self._final_event.clear()
        self._started.clear()
        self._cleanup_audio()

    async def cancel_recognition(self) -> None:
        capture = self._capture
        if capture:
            await capture.stop()
        self._capture = None
        session, self._session = self._session, None
        if session is not None:
            await session.close()
        for task in (self._session_task, self._stream_task):
            if task:
                await asyncio.gather(task, return_exceptions=True)
        self._session_task = None
        self._stream_task = None
        self._final_segments.clear()
        self._last_interim = ""
        self._final_event.clear()
        self._started.clear()
        self._cleanup_audio()

    async def close(self) -> None:
        if self._capture or self._session:
            await self.cancel_recognition()
        self._client = None

    # -- internals -----------------------------------------------------------

    async def _connect_and_stream(self, keyterms: list[str]) -> None:
        """Open the WS session, then tail the growing WAV into it. Chunks that
        arrive before the handshake completes are buffered and flushed coalesced
        — the official client's connect-while-recording shape."""
        try:
            session = await self._client.open_stream(
                language=self.language, keyterms=keyterms
            )
        except SttError as exc:
            self._emit_error(f"claude dictation unavailable: {exc}")
            return
        self._session = session
        self._stream_task = asyncio.create_task(self._relay_events(session))
        try:
            await self._tail_and_stream(session)
        except Exception as exc:  # noqa: BLE001
            self._emit_error(f"claude stream error: {exc}")

    async def _tail_and_stream(self, session: VoiceStreamSession) -> None:
        """Read new bytes from the capture WAV (past the 44-byte header) and
        stream PCM frames in real-time cadence (~100 ms / ~3 200 B frames while
        streaming, coalesced up to 32 000 B for pre-connect backlog — exact
        parity with Claude Code's `onReady` flush + live `send` cadence)."""
        assert self._audio_path is not None
        header_size = 44
        offset = header_size
        buffer = b""
        flushed_backlog = False
        fh = None
        try:
            while self._capture is not None:
                if fh is None:
                    try:
                        fh = open(self._audio_path, "rb")
                        fh.seek(offset)
                    except FileNotFoundError:
                        await asyncio.sleep(0.08)
                        continue
                chunk = fh.read()
                if chunk:
                    buffer += chunk
                    offset += len(chunk)
                if buffer and session._ws is not None:
                    if not flushed_backlog:
                        # Coalesce pre-connect backlog into ≤32 000-byte frames
                        # (matches `[voice] onReady: flushing … as coalesced frame(s)`).
                        flushed_backlog = True
                        while buffer:
                            frame, buffer = (
                                buffer[: fingerprint.MAX_AUDIO_FRAME_BYTES],
                                buffer[fingerprint.MAX_AUDIO_FRAME_BYTES :],
                            )
                            await session.send_audio(frame)
                    else:
                        # Live streaming: send each ~100ms chunk immediately
                        # (≤32 000 bytes, matching Claude Code's direct
                        # `recorder.onData -> ws.send(chunk)`).
                        while buffer:
                            frame, buffer = (
                                buffer[: fingerprint.MAX_AUDIO_FRAME_BYTES],
                                buffer[fingerprint.MAX_AUDIO_FRAME_BYTES :],
                            )
                            await session.send_audio(frame)
                await asyncio.sleep(0.1)
            # capture stopped — drain any final bytes written before close, then
            # flush whatever is left, waiting briefly for a pending handshake.
            if fh is not None:
                tail = fh.read()
                if tail:
                    buffer += tail
            for _ in range(30):
                if session._ws is not None:
                    break
                await asyncio.sleep(0.1)
            while buffer and session._ws is not None:
                frame, buffer = (
                    buffer[: fingerprint.MAX_AUDIO_FRAME_BYTES],
                    buffer[fingerprint.MAX_AUDIO_FRAME_BYTES :],
                )
                await session.send_audio(frame)
        except asyncio.CancelledError:
            raise
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass

    def _assembled_text(self) -> str:
        parts = list(self._final_segments)
        if self._last_interim:
            parts.append(self._last_interim)
        return " ".join(p for p in parts if p).strip()

    async def _relay_events(self, session: VoiceStreamSession) -> None:
        """Single consumer of the session's event queue.

        Accumulates multiple TranscriptEndpoints into a single utterance
        (exact parity with Claude Code's `this.#o`), emitting combined interim
        previews during recording and signaling `_final_event` when the stream
        finishes after CloseStream.
        """
        try:
            async for event in session.events():
                if event.is_final:
                    piece = (event.text or "").strip()
                    if piece:
                        self._final_segments.append(piece)
                    self._last_interim = ""
                    combined = self._assembled_text()
                    if combined and self._on_transcript and not session._closed_after_finalize:
                        self._on_transcript(
                            TranscriptResult(text=combined, is_final=False)
                        )
                    if session._closed_after_finalize:
                        self._final_event.set()
                elif event.text:
                    self._last_interim = event.text.strip()
                    combined = self._assembled_text()
                    if combined and self._on_transcript:
                        self._on_transcript(
                            TranscriptResult(text=combined, is_final=False)
                        )
        except asyncio.CancelledError:
            pass
        except SttError as exc:
            self._emit_error(f"claude stream error: {exc}")
        finally:
            self._final_event.set()

    def _emit_error(self, message: str) -> None:
        if self.debug:
            print(f"[CLAUDE] {message}", flush=True)
        # Surface as a failed final: gdictate's app layer shows engine errors
        # via engine.error; engines raise from wait_started instead. Keep the
        # recording alive and let stop_recognition deliver what it can.

    def _cleanup_audio(self) -> None:
        if self.on_audio_path:
            try:
                self.on_audio_path(None)
            except Exception:
                pass
        if self._audio_path and self._audio_path.exists():
            try:
                self._audio_path.unlink()
            except OSError:
                pass
        if self._audio_path and self._audio_path.parent.exists():
            try:
                self._audio_path.parent.rmdir()
            except OSError:
                pass
        self._audio_path = None
