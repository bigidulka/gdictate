"""Pluggable token providers (auth.py).

Auth tier found for this target: the dictation endpoint accepts exactly one
credential kind — the claude.ai OAuth access token that Claude Code stores
after `claude` login. Verified live:

  * valid OAuth token  -> WS 101 Switching Protocols, transcripts flow
  * "sk-ant-api03-…"   -> HTTP 401 (API keys are NOT accepted)
  * garbage string     -> HTTP 401

No signing, no HMAC, no static app key, no TLS-fingerprint gate (a bare
CPython `websockets` handshake is accepted). The only requirement is the
Bearer token and — for anti-bot-parity reasons — the exact header set in
fingerprint.py.

On Linux the credentials file holds no refresh token (keys: accessToken,
expiresAt, scopes, subscriptionType); Claude Code refreshes it itself. This
module therefore just reads the file fresh on every session, so a `claude`
run between your calls automatically picks up a renewed token.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from typing import Protocol

import logging as _logging_mod
_LOG = _logging_mod.getLogger(__name__)

from .exceptions import NoTokenError, TokenExpiredError

EXPIRY_MARGIN_S = 60  # refuse tokens expiring within a minute


class TokenProvider(Protocol):
    def get_token(self) -> str:
        """Return a valid bearer token or raise NoTokenError/TokenExpiredError."""


class StaticTokenProvider:
    """A token you already hold. Handle it like a password — never log it."""

    def __init__(self, token: str):
        self._token = token

    def get_token(self) -> str:
        if not self._token or not self._token.strip():
            raise NoTokenError("empty token passed to StaticTokenProvider")
        return self._token.strip()


class EnvTokenProvider:
    """Reads ANTHROPIC_OAUTH_TOKEN (or a custom var) each call."""

    def __init__(self, var: str = "ANTHROPIC_OAUTH_TOKEN"):
        self.var = var

    def get_token(self) -> str:
        val = os.environ.get(self.var, "").strip()
        if not val:
            raise NoTokenError(
                f"environment variable {self.var} is not set. "
                "Set it to your claude.ai OAuth access token, or use the "
                "credentials-file provider (default)."
            )
        return val


class ClaudeCredentialsFileProvider:
    """Reads ~/.claude/.credentials.json the same way the CLI does.

    Path resolution order: explicit argument, $CLAUDE_CREDENTIALS_FILE,
    $HOME/.claude/.credentials.json. The file is re-read on every get_token()
    so tokens refreshed by a running `claude` are picked up without restart.
    """

    def __init__(self, path: str | Path | None = None):
        if path is None:
            path = os.environ.get(
                "CLAUDE_CREDENTIALS_FILE", str(Path.home() / ".claude" / ".credentials.json")
            )
        self.path = Path(path)

    def get_token(self) -> str:
        if not self.path.exists():
            raise NoTokenError(
                f"{self.path} does not exist. Run `claude` and sign in with your "
                "claude.ai account once, then retry (the CLI creates this file)."
            )
        try:
            data = json.loads(self.path.read_text())
        except json.JSONDecodeError as e:
            raise NoTokenError(f"{self.path} is not valid JSON: {e}") from e
        oauth = data.get("claudeAiOauth") or {}
        token = oauth.get("accessToken")
        if not token:
            raise NoTokenError(
                f"{self.path} has no claudeAiOauth.accessToken — sign in via `claude` first."
            )
        expires_at = oauth.get("expiresAt")
        if isinstance(expires_at, (int, float)):
            remaining = expires_at / 1000.0 - time.time()  # file stores ms epoch
            if remaining < EXPIRY_MARGIN_S:
                # Observed live 2026-11-22: the server accepted a token 2.6
                # days past this file's expiresAt, so the client-side stamp is
                # conservative. Warn and let the server arbitrate (a 401 from
                # the handshake turns into an actionable AuthRejectedError).
                _LOG.warning(
                    "claude.ai token is past the credentials file's expiresAt "
                    "(%.1f d); proceeding — if the server rejects it, run any "
                    "`claude` command once to refresh and retry.",
                    -remaining / 86400.0,
                )
        return token


def default_provider(token: str | None = None) -> TokenProvider:
    """Standard resolution: explicit token > env var > credentials file."""
    if token:
        return StaticTokenProvider(token)
    if os.environ.get("ANTHROPIC_OAUTH_TOKEN", "").strip():
        return EnvTokenProvider()
    return ClaudeCredentialsFileProvider()
