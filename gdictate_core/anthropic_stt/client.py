"""Client facade (client.py)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from . import audio, fingerprint
from .auth import TokenProvider, default_provider
from .exceptions import SttError
from .ws import VoiceStreamSession

# Conservative connection throttle: dictation is an interactive, one-stream-at-
# a-time feature in the official client, so we never open connections back-to-
# back by default. Measured 2026-11-22: 6 sequential connections ~7 s apart hit
# no limit; no burst test was performed (account-ban risk was judged more
# costly than knowing the exact ceiling — see README).
DEFAULT_MIN_CONNECT_INTERVAL_S = 2.0


class AnthropicVoiceClient:
    """Unofficial client for Anthropic's voice-dictation speech-to-text
    stream — the same service Claude Code's `/voice` and Claude Desktop's
    dictation use.

    All parameters of the official wire behavior live in fingerprint.py.
    """

    def __init__(
        self,
        token: str | None = None,
        token_provider: TokenProvider | None = None,
        base_ws_url: str = fingerprint.BASE_WS_URL,
        min_connect_interval_s: float = DEFAULT_MIN_CONNECT_INTERVAL_S,
    ):
        self._provider = token_provider or default_provider(token)
        self._base = base_ws_url
        self._min_interval = min_connect_interval_s
        self._last_connect = 0.0

    # -- session management ---------------------------------------------------

    async def open_stream(
        self, language: str = "en", keyterms: list[str] | None = None
    ) -> VoiceStreamSession:
        """Open a live dictation session. Send audio with session.send_audio(),
        read TranscriptEvents via `async for ev in session.events()`, and call
        session.finalize() when done speaking."""
        await asyncio.sleep(max(0.0, self._min_interval - (time.monotonic() - self._last_connect)))
        session = VoiceStreamSession(
            bearer_token=self._provider.get_token(),
            language=language,
            keyterms=keyterms,
            base_ws_url=self._base,
        )
        await session.connect()
        self._last_connect = time.monotonic()
        return session

    # -- high-level helpers ---------------------------------------------------

    async def transcribe(
        self,
        pcm16_mono_16k: bytes,
        language: str = "en",
        keyterms: list[str] | None = None,
        pace: float = 1.0,
        on_interim: "callable | None" = None,
    ) -> str:
        """Transcribe in-memory PCM16LE mono 16 kHz audio, return final text.

        pace=1.0 streams at true real time — byte-for-byte the behavior of a
        live dictation session in the official client, which is the safest
        profile against anti-bot heuristics. pace>1 speeds the stream up
        (verified to work at 4x, but it is a deviation from the real client's
        cadence — use only if latency matters more than stealth).
        """
        if not pcm16_mono_16k:
            raise SttError("transcribe() got empty audio")
        if pace <= 0:
            raise SttError(f"pace must be > 0, got {pace}")
        session = await self.open_stream(language=language, keyterms=keyterms)
        chunks = audio.chunk_frames(pcm16_mono_16k)
        send_delay = 1.0 / pace
        try:
            for chunk in chunks:
                await session.send_audio(chunk)
                if send_delay > 0.05:
                    await asyncio.sleep(send_delay)
            return await session.finalize(on_interim=on_interim)
        finally:
            await session.close()

    async def transcribe_file(
        self,
        path: str | Path,
        language: str = "en",
        keyterms: list[str] | None = None,
        pace: float = 1.0,
        on_interim: "callable | None" = None,
    ) -> str:
        """Transcribe a WAV file (any sample rate/channels/width — converted
        automatically) or a raw PCM16LE file named *.raw.pcm / *.pcm."""
        p = Path(path)
        if p.suffix in (".pcm",) or p.name.endswith(".raw.pcm"):
            pcm = audio.load_raw_pcm(p, fingerprint.SAMPLE_RATE)
        else:
            pcm = audio.load_pcm16_mono_16k(p)
        return await self.transcribe(
            pcm, language=language, keyterms=keyterms, pace=pace, on_interim=on_interim
        )
