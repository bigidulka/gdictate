"""Typed exceptions. No code path returns None where a caller expects a
result — every failure mode raises something actionable."""


class SttError(Exception):
    """Base class for all client errors."""


class NoTokenError(SttError):
    """No usable claude.ai OAuth token found.

    What to try: sign in with `claude` (the CLI) at least once on this machine,
    or pass a token explicitly via --token / AnthropicVoiceClient(token=…).
    """


class TokenExpiredError(SttError):
    """The claude.ai OAuth access token in ~/.claude/.credentials.json has
    expired.

    What to try: run any `claude` command once (it refreshes and rewrites the
    credentials file), then retry.
    """


class AuthRejectedError(SttError):
    """Server rejected the WebSocket upgrade with an HTTP 4xx.

    401 means the token is not a valid claude.ai OAuth token (API keys are NOT
    accepted by this endpoint — verified live). 4xx responses are not retried,
    matching the official client's behavior.

    What to try: re-run `claude` to refresh your sign-in; if it persists check
    for a VPN/proxy/TLS-inspecting proxy on the path.
    """


class ChallengeError(AuthRejectedError):
    """The rejection carried a cf-mitigated header (Cloudflare bot challenge
    answering in place of the STT service).

    What to try: change network egress (VPN on/off), or solve the challenge in
    a browser on the same IP. Do not keep retrying — repeated challenge hits
    are exactly what anti-bot scoring looks at.
    """


class ConnectionFailedError(SttError):
    """WebSocket could not be established (network/TLS/5xx).

    Non-4xx failures are retried once with backoff (official client parity);
    this is raised after that retry also failed.

    What to try: check network, DNS, proxies; retry after a pause.
    """


class TranscriptionError(SttError):
    """The server reported a TranscriptError / error frame, or the stream
    ended before a final transcript was produced.

    Attributes: error_code (str|None), description (str|None).
    """

    def __init__(self, message: str, error_code: str | None = None, description: str | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.description = description


class StreamClosedError(SttError):
    """send_audio() was called after CloseStream. Mirrors the official client,
    which drops audio chunks after finalize ("Dropping audio chunk after
    CloseStream")."""


class MicUnavailableError(SttError):
    """No audio capture tool available (arecord / SoX both missing)."""
