"""Audio loading/conversion to the wire contract: PCM16LE, 16 kHz, mono."""

from __future__ import annotations

import struct
import wave
from pathlib import Path

from . import fingerprint
from .exceptions import SttError


class AudioFormatError(SttError):
    pass


def load_pcm16_mono_16k(source: str | Path) -> bytes:
    """Read a WAV file and convert it to the exact wire format the dictation
    endpoint expects: signed 16-bit little-endian, 16 000 Hz, mono.

    Handles: sample-width conversion (8/24/32-bit -> 16-bit), channel mixdown
    (average), and resampling (linear interpolation). No third-party deps.
    """
    path = Path(source)
    try:
        with wave.open(str(path), "rb") as w:
            n_channels, sampwidth, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
            n_frames = w.getnframes()
            raw = w.readframes(n_frames)
    except wave.Error as e:
        raise AudioFormatError(
            f"{path} is not a readable WAV file ({e}). Convert your input first, e.g. "
            "`ffmpeg -i input -ar 16000 -ac 1 -f wav out.wav`."
        ) from e

    samples = _to_int_samples(raw, sampwidth)
    if n_channels > 1:
        samples = _mixdown(samples, n_channels)
    if rate != fingerprint.SAMPLE_RATE:
        samples = _resample(samples, rate, fingerprint.SAMPLE_RATE)
    return struct.pack(f"<{len(samples)}h", *samples)


def load_raw_pcm(source: str | Path, sample_rate: int, channels: int = 1) -> bytes:
    """Load raw PCM16LE data; resample/mixdown if it isn't 16 kHz mono."""
    data = Path(source).read_bytes()
    if not data or len(data) % 2:
        raise AudioFormatError(f"{source}: raw PCM must be non-empty, even-length 16-bit LE")
    samples = list(struct.unpack(f"<{len(data)//2}h", data))
    if channels > 1:
        samples = _mixdown(samples, channels)
    if sample_rate != fingerprint.SAMPLE_RATE:
        samples = _resample(samples, sample_rate, fingerprint.SAMPLE_RATE)
    return struct.pack(f"<{len(samples)}h", *samples)


def chunk_frames(pcm: bytes, max_bytes: int = fingerprint.MAX_AUDIO_FRAME_BYTES) -> list[bytes]:
    """Split PCM into ≤32 000-byte frames — the coalescing the official client
    performs before sending ("let g=32000 … coalesced frame(s)")."""
    return [pcm[i : i + max_bytes] for i in range(0, len(pcm), max_bytes)] or [b""]


def _to_int_samples(raw: bytes, sampwidth: int) -> list[int]:
    if sampwidth == 2:
        return list(struct.unpack(f"<{len(raw)//2}h", raw))
    if sampwidth == 1:  # unsigned 8-bit
        return [(b - 128) * 256 for b in raw]
    if sampwidth == 3:
        out = []
        for i in range(0, len(raw) - 2, 3):
            v = raw[i] | (raw[i+1] << 8) | (raw[i+2] << 16)
            if v & 0x800000:
                v -= 1 << 24
            out.append(v >> 8)
        return out
    if sampwidth == 4:
        return [v >> 16 for v in struct.unpack(f"<{len(raw)//4}i", raw)]
    raise AudioFormatError(f"unsupported WAV sample width: {sampwidth} bytes")


def _mixdown(samples: list[int], channels: int) -> list[int]:
    out = []
    for i in range(0, len(samples) - channels + 1, channels):
        out.append(sum(samples[i : i + channels]) // channels)
    return out


def _resample(samples: list[int], from_rate: int, to_rate: int) -> list[int]:
    if not samples:
        return []
    ratio = to_rate / from_rate
    out_len = int(len(samples) * ratio)
    out = []
    for j in range(out_len):
        pos = j / ratio
        i = int(pos)
        frac = pos - i
        a = samples[i]
        b = samples[min(i + 1, len(samples) - 1)]
        out.append(int(a + (b - a) * frac))
    return out
