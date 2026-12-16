"""Wire fingerprint of the official Claude Code client's voice-dictation stream.

Every constant here was extracted verbatim from the installed Claude Code native
binary (Bun-compiled ELF, JS bundle embedded) and cross-checked against a live
capture. ``detect_client_version()`` reads the installed ``@anthropic-ai/claude-code``
``package.json`` so ``User-Agent`` automatically tracks Claude Code updates.

Extraction provenance:
  - WS path + frames + timers:
    ("var x='{\"type\":\"KeepAlive\"}',L='{\"type\":\"CloseStream\"}',
      U=\"/api/ws/speech_to_text/voice_stream\",F=8000,R={safety:5000,noData:1500}")
  - Handshake headers: `I={Authorization:Bearer …,"User-Agent":u4(),
    "x-app":"cli","anthropic-client-platform":hy()}`
  - User-Agent template: `claude-cli/${VERSION} (external, ${entrypoint})`
  - Platform map: entrypoint "cli" -> "claude_code_cli"
  - Query params: URLSearchParams({encoding:"linear16", sample_rate:"16000",
    channels:"1", endpointing_ms:"300", utterance_end_ms:"1000",
    language:…, use_conversation_engine:"true"})
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

# Client identity ------------------------------------------------------------
_FALLBACK_CLIENT_VERSION = "2.1.331"
X_APP = "cli"
CLIENT_PLATFORM = "claude_code_cli"  # hy() for CLAUDE_CODE_ENTRYPOINT="cli"


def _candidate_claude_package_jsons() -> list[Path]:
    paths: list[Path] = []
    env_pkg = os.environ.get("GDICTATE_CLAUDE_PACKAGE_JSON", "").strip()
    if env_pkg:
        paths.append(Path(env_pkg).expanduser())
    claude_bin = shutil.which("claude")
    if claude_bin:
        try:
            resolved = Path(claude_bin).resolve()
            # e.g. .../@anthropic-ai/claude-code/bin/claude.exe -> ../package.json
            paths.append(resolved.parent.parent / "package.json")
            paths.append(resolved.parent / "package.json")
        except OSError:
            pass
    home = Path.home()
    paths.extend([
        home / ".local" / "lib" / "node_modules" / "@anthropic-ai" / "claude-code" / "package.json",
        Path("/usr/local/lib/node_modules/@anthropic-ai/claude-code/package.json"),
        Path("/usr/lib/node_modules/@anthropic-ai/claude-code/package.json"),
    ])
    return paths


def detect_client_version() -> str:
    """Return the locally installed Claude Code version, or the verified fallback."""
    override = os.environ.get("GDICTATE_CLAUDE_VERSION", "").strip()
    if override:
        return override
    for pkg in _candidate_claude_package_jsons():
        try:
            if not pkg.is_file():
                continue
            data = json.loads(pkg.read_text(encoding="utf-8"))
            ver = str(data.get("version") or "").strip()
            if ver and data.get("name") == "@anthropic-ai/claude-code":
                return ver
        except (OSError, ValueError):
            continue
    return _FALLBACK_CLIENT_VERSION


def user_agent(version: str | None = None) -> str:
    ver = version or detect_client_version()
    return f"claude-cli/{ver} (external, cli)"


CLIENT_VERSION = detect_client_version()
USER_AGENT = user_agent(CLIENT_VERSION)

# Endpoint -------------------------------------------------------------------
BASE_WS_URL = "wss://api.anthropic.com"
WS_PATH = "/api/ws/speech_to_text/voice_stream"

# Audio contract -------------------------------------------------------------
AUDIO_ENCODING = "linear16"  # raw signed 16-bit little-endian PCM frames
SAMPLE_RATE = 16000
CHANNELS = 1
BYTES_PER_SECOND = SAMPLE_RATE * CHANNELS * 2  # 32000
# The official client coalesces captured chunks into frames of at most 32 000
# bytes (1 second) before sending: "let g=32000 … coalesced frame(s)".
MAX_AUDIO_FRAME_BYTES = 32000

# Protocol frames ------------------------------------------------------------
KEEPALIVE_FRAME = '{"type":"KeepAlive"}'
CLOSE_FRAME = '{"type":"CloseStream"}'
KEEPALIVE_INTERVAL_S = 8.0  # F=8000 ms in the official client
# Finalization timeouts, client-side (R={safety:5000,noData:1500}).
FINALIZE_SAFETY_TIMEOUT_S = 5.0
FINALIZE_NO_DATA_TIMEOUT_S = 1.5
# Server-side endpointing from the handshake query:
ENDPOINTING_MS = 300
UTTERANCE_END_MS = 1000

# Keyterms header ------------------------------------------------------------
# Parity with H() in the official client: printable ASCII only, commas inside a
# term become spaces, terms joined with ",", total budget 1024 chars.
KEYTERMS_MAX_CHARS = 1024


def build_stream_url(
    language: str = "en",
    use_conversation_engine: bool = True,
    forward_interims: str | None = None,
    endpointing_ms: int = ENDPOINTING_MS,
    utterance_end_ms: int = UTTERANCE_END_MS,
) -> str:
    """Build the stream URL with query params in the official client's order.

    The official build only adds `forward_interims` behind a remote-config
    gate (B()); 2.1.330 does not send it by default, so we default to None.
    """
    from urllib.parse import urlencode

    params: list[tuple[str, str]] = [
        ("encoding", AUDIO_ENCODING),
        ("sample_rate", str(SAMPLE_RATE)),
        ("channels", str(CHANNELS)),
        ("endpointing_ms", str(endpointing_ms)),
        ("utterance_end_ms", str(utterance_end_ms)),
        ("language", language or "en"),
    ]
    if use_conversation_engine:
        params.append(("use_conversation_engine", "true"))
    if forward_interims is not None:
        params.append(("forward_interims", forward_interims))
    return f"{BASE_WS_URL}{WS_PATH}?{urlencode(params)}"


def handshake_headers(bearer_token: str, keyterms: list[str] | None = None) -> dict[str, str]:
    """Exact handshake header set of the official client (plus optional
    x-config-keyterms, which the client sends when recognition hints exist).

    Refreshes User-Agent from the locally installed Claude Code version on each
    session so upgrades to `claude` are tracked without restarting the daemon.
    """
    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "User-Agent": user_agent(),
        "x-app": X_APP,
        "anthropic-client-platform": CLIENT_PLATFORM,
    }
    formatted = format_keyterms(keyterms or [])
    if formatted:
        headers["x-config-keyterms"] = formatted
    return headers


def format_keyterms(keyterms: list[str]) -> str:
    """Replicates H(): ASCII-clean, dedupe, comma-joined, 1024-char budget."""
    seen: set[str] = set()
    out: list[str] = []
    used = 0
    for term in keyterms:
        cleaned = "".join(c for c in term.replace(",", " ") if " " <= c <= "~")
        cleaned = " ".join(cleaned.split()).strip()
        if not cleaned or cleaned in seen:
            continue
        cost = len(cleaned) + (1 if out else 0)
        if used + cost > KEYTERMS_MAX_CHARS:
            break
        seen.add(cleaned)
        out.append(cleaned)
        used += cost
    return ",".join(out)
