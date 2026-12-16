"""anthropic_stt — unofficial, reverse-engineered client for the
voice-dictation speech-to-text stream used by Claude Code `/voice` and
Claude Desktop dictation.

Unofficial and not affiliated with Anthropic. ToS risk is yours to own —
see README.md.
"""

from .client import AnthropicVoiceClient
from .exceptions import (
    AuthRejectedError,
    ChallengeError,
    ConnectionFailedError,
    MicUnavailableError,
    NoTokenError,
    SttError,
    StreamClosedError,
    TokenExpiredError,
    TranscriptionError,
)
from .ws import TranscriptEvent, VoiceStreamSession

__version__ = "0.1.0"
__all__ = [
    "AnthropicVoiceClient",
    "VoiceStreamSession",
    "TranscriptEvent",
    "SttError",
    "NoTokenError",
    "TokenExpiredError",
    "AuthRejectedError",
    "ChallengeError",
    "ConnectionFailedError",
    "TranscriptionError",
    "StreamClosedError",
    "MicUnavailableError",
]
