"""Live microphone capture (mic.py).

The official client uses a bundled native module, falling back on Linux to
`arecord` (ALSA) and then `rec` (SoX) — exactly the fallback chain documented
in the official docs. We use the same external tools so the machine's audio
stack behaves identically for our client and theirs.
"""

from __future__ import annotations

import asyncio
import shutil

from . import fingerprint
from .exceptions import MicUnavailableError

CHUNK_SECONDS = 0.5  # 16 000 bytes per read — well under the 32 000-byte cap


def _pick_recorder() -> list[str]:
    for cmd in (
        ["arecord", "-q", "-f", "S16_LE", "-r", str(fingerprint.SAMPLE_RATE), "-c", "1", "-t", "raw"],
        ["rec", "-q", "-r", str(fingerprint.SAMPLE_RATE), "-c", "1", "-e", "signed-integer", "-b", "16", "-t", "raw", "-"],
    ):
        if shutil.which(cmd[0]):
            return cmd
    raise MicUnavailableError(
        "no microphone recorder found. Install ALSA utils (`sudo apt install alsa-utils` for "
        "arecord) or SoX (`sudo apt install sox`), then retry."
    )


async def mic_chunks(chunk_seconds: float = CHUNK_SECONDS):
    """Async generator of raw PCM16LE mono 16 kHz chunks from the default
    capture device. Yields until the generator is closed (or the tool exits)."""
    cmd = _pick_recorder()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    assert proc.stdout is not None
    bytes_per_chunk = int(fingerprint.BYTES_PER_SECOND * chunk_seconds)
    try:
        while True:
            chunk = await proc.stdout.read(bytes_per_chunk)
            if not chunk:
                break
            yield chunk
    finally:
        proc.kill()
        await proc.wait()
