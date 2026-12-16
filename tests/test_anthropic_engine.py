"""Tests for the Anthropic (claude.ai) dictation engine.

Offline tests cover language mapping and engine construction. The live
end-to-end test drives the full engine path — fake progressive capture file,
WS session, interim relay, finalize — against the real endpoint, and is
skipped unless STT_TEST_WAV points to a 16 kHz mono PCM16 clip and the
user is signed in to claude.ai. Only use audio approved for upload.

Run:  python -m pytest tests/test_anthropic_engine.py -v
"""

from __future__ import annotations

import asyncio
import os
import sys
import wave
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from gdictate_core import anthropic_engine as ae
from gdictate_core.anthropic_engine import AnthropicDictationEngine, normalize_language
from gdictate_core.anthropic_stt import fingerprint, ws as stt_ws
from gdictate_core.engines import create_engine
from gdictate_core.models import TranscriptResult

CREDS = Path(os.environ.get("CLAUDE_CREDENTIALS_FILE", Path.home() / ".claude" / ".credentials.json"))
TEST_WAV = Path(os.environ.get("STT_TEST_WAV", "")).expanduser()


# -- offline ----------------------------------------------------------------

def test_normalize_language():
    assert normalize_language("ru-RU") == "ru"
    assert normalize_language("en_US") == "en"
    assert normalize_language("ja") == "ja"
    assert normalize_language("") == "en"
    assert normalize_language("xx-XX") == "en"  # unsupported -> en, client parity


def test_create_engine_claude():
    engine = create_engine("claude", "ru-RU", debug=True)
    assert engine.name == "claude"
    assert engine.language == "ru"
    assert isinstance(engine, AnthropicDictationEngine)


def test_engine_requires_signin():
    async def run():
        engine = AnthropicDictationEngine("ru-RU", credentials_file="/nonexistent/creds.json")
        with pytest.raises(RuntimeError) as e:
            await engine.start()
        assert "claude.ai sign-in" in str(e.value)
    asyncio.run(run())


def test_fingerprint_tracks_installed_claude_version():
    ver = fingerprint.detect_client_version()
    assert ver and ver[0].isdigit()
    hdrs = fingerprint.handshake_headers("tok", ["MCP", "TypeScript"])
    assert hdrs["Authorization"] == "Bearer tok"
    assert hdrs["User-Agent"] == f"claude-cli/{ver} (external, cli)"
    assert hdrs["x-app"] == "cli"
    assert hdrs["anthropic-client-platform"] == "claude_code_cli"
    assert hdrs["x-config-keyterms"] == "MCP,TypeScript"


def test_bun_ws_handshake_matches_claude_code_wire_fingerprint():
    """Verify our bun_ws_bridge sends the exact HTTP/1.1 Upgrade header set
    and order that Claude Code's Bun `ws` client sends."""
    if not stt_ws.find_bun_binary():
        pytest.skip("bun not installed")

    async def run() -> str:
        captured: list[bytes] = []

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            data = await reader.read(4096)
            captured.append(data)
            writer.write(b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
            writer.close()

        srv = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        session = stt_ws.VoiceStreamSession(
            bearer_token="DUMMY_TOKEN",
            language="ru",
            keyterms=["MCP", "symlink"],
            base_ws_url=f"ws://127.0.0.1:{port}",
        )
        try:
            with pytest.raises(stt_ws.AuthRejectedError):
                await session.connect()
        finally:
            await session.close()
            srv.close()
            await srv.wait_closed()
        return captured[0].decode("utf-8", errors="replace") if captured else ""

    raw = asyncio.run(run())
    lines = [line for line in raw.split("\r\n") if line]
    assert lines[0].startswith(
        "GET /api/ws/speech_to_text/voice_stream?"
        "encoding=linear16&sample_rate=16000&channels=1&"
        "endpointing_ms=300&utterance_end_ms=1000&language=ru&use_conversation_engine=true HTTP/1.1"
    )
    header_names = [line.split(":", 1)[0] for line in lines[1:]]
    assert header_names == [
        "Host",
        "Connection",
        "Upgrade",
        "Sec-WebSocket-Version",
        "Sec-WebSocket-Extensions",
        "Sec-WebSocket-Key",
        "Authorization",
        "User-Agent",
        "anthropic-client-platform",
        "x-app",
        "x-config-keyterms",
    ]
    assert any(line == f"User-Agent: claude-cli/{fingerprint.detect_client_version()} (external, cli)" for line in lines)
    assert any(line == "Sec-WebSocket-Extensions: permessage-deflate; client_max_window_bits" for line in lines)


# -- live end-to-end -----------------------------------------------------------

class FakeCapture:
    """Writes a real 16 kHz mono WAV progressively, like pw-record does, at
    ~5x real time — exercises the engine's tail-and-stream path with no mic."""

    def __init__(self, output_path, source_name, *, rate, channels, debug=False):
        self.output_path = Path(output_path)
        self.done = asyncio.Event()
        self._task = None

    @staticmethod
    def available() -> bool:
        return True

    async def start(self):
        self._task = asyncio.create_task(self._write())

    async def _write(self):
        pcm = TEST_WAV.read_bytes()
        header, data = pcm[:44], pcm[44:]
        with open(self.output_path, "wb") as fh:
            fh.write(header)
            fh.flush()
            for i in range(0, len(data), 16000):  # 0.5 s of audio per write
                fh.write(data[i : i + 16000])
                fh.flush()
                await asyncio.sleep(0.1)  # 5x realtime
        self.done.set()

    async def stop(self):
        if self._task:
            await self._task

    async def close(self):
        await self.stop()


@pytest.mark.skipif(not TEST_WAV.is_file(), reason="set STT_TEST_WAV to an approved test clip")
def test_engine_live_end_to_end():
    if not CREDS.is_file():
        pytest.skip("claude.ai sign-in required")
    with wave.open(str(TEST_WAV), "rb") as clip:
        assert (clip.getnchannels(), clip.getsampwidth(), clip.getframerate()) == (1, 2, 16000)
        assert clip.getnframes() > 0

    async def run():
        engine = AnthropicDictationEngine("ru-RU", debug=True)
        interims: list[str] = []
        finals: list[str] = []

        def on_transcript(result: TranscriptResult) -> None:
            (finals if result.is_final else interims).append(result.text)

        await engine.start(on_transcript=on_transcript)
        await engine.wait_ready()

        original = ae._capture_class
        ae._capture_class = lambda: FakeCapture
        try:
            await engine.start_recognition()
            await engine.wait_started()
            capture = engine._capture
            await capture.done.wait()  # let the whole clip land in the file
            await engine.stop_recognition()
        finally:
            ae._capture_class = original
            await engine.close()

        assert finals, f"no final transcript (interims={len(interims)})"
        assert len(finals[0].strip()) >= 10, f"unusable transcript: {finals[0]!r}"
        return len(interims)

    interim_count = asyncio.run(run())
    print(f"live: {interim_count} interim events, final transcript delivered")
