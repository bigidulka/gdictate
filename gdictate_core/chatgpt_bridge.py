"""Loopback-only ChatGPT Web bridge for the OpenAI transcription contract.

The Chrome extension pairs an already-authorized ChatGPT browser session with
this local process.  Credentials never leave loopback except when used for the
upstream ChatGPT request, and no transcript or credential is logged.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from curl_cffi import CurlMime, requests as curl_requests

from .constants import APP_CONFIG_DIR


HOST = "127.0.0.1"
PORT = 37182
MAX_AUDIO_BYTES = 25 * 1024 * 1024
EXTENSION_ORIGIN = "chrome-extension://idikknfaeiaacemoliikmffldeclcake"
TRANSCRIBE_ENDPOINT = "https://chatgpt.com/backend-api/transcribe"


class CredentialStore:
    """Small local credential store. Callers receive only the connection state."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any] | None:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(value, dict) or not isinstance(value.get("access_token"), str):
            return None
        return value

    def save(self, value: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.path)


def _cors(response: web.StreamResponse, request: web.Request) -> web.StreamResponse:
    if request.headers.get("Origin") == EXTENSION_ORIGIN:
        response.headers["Access-Control-Allow-Origin"] = EXTENSION_ORIGIN
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Content-Type"
    return response


class Bridge:
    def __init__(self, store: CredentialStore, pairing_code: str | None) -> None:
        self.store = store
        self.pairing_code = pairing_code

    def app(self) -> web.Application:
        application = web.Application(client_max_size=MAX_AUDIO_BYTES)
        application.add_routes(
            [
                web.get("/health", self.health),
                web.get("/v1/status", self.status),
                web.post("/internal/pair", self.pair),
                web.post("/v1/audio/transcriptions", self.transcribe),
                web.options("/{path:.*}", self.options),
            ]
        )
        return application

    async def options(self, request: web.Request) -> web.Response:
        return _cors(web.Response(status=204), request)

    async def health(self, request: web.Request) -> web.Response:
        return _cors(web.json_response({"ok": True, "loopback": True}), request)

    async def status(self, request: web.Request) -> web.Response:
        return _cors(web.json_response({"connected": self.store.load() is not None, "loopback": True}), request)

    async def pair(self, request: web.Request) -> web.Response:
        if not self.pairing_code:
            return _cors(web.json_response({"error": {"message": "pairing is not enabled"}}, status=409), request)
        try:
            body = await request.json()
        except (json.JSONDecodeError, web.HTTPException):
            return _cors(web.json_response({"error": {"message": "invalid pairing request"}}, status=400), request)
        code = body.get("pairing_code") if isinstance(body, dict) else None
        token = body.get("access_token") if isinstance(body, dict) else None
        cookies = body.get("cookies") if isinstance(body, dict) else None
        if not isinstance(code, str) or not secrets.compare_digest(code.strip(), self.pairing_code):
            return _cors(web.json_response({"error": {"message": "invalid pairing code"}}, status=401), request)
        if not isinstance(token, str) or not token or not isinstance(cookies, dict):
            return _cors(web.json_response({"error": {"message": "missing ChatGPT session"}}, status=400), request)
        clean_cookies = {str(name): str(value) for name, value in cookies.items() if isinstance(value, str)}
        self.store.save({"access_token": token, "cookies": clean_cookies, "expires_at": body.get("expires_at")})
        self.pairing_code = None
        return _cors(web.json_response({"connected": True}), request)

    async def _upload(self, request: web.Request) -> tuple[Path, str, dict[str, str]]:
        try:
            multipart = await request.multipart()
        except (AssertionError, ValueError) as exc:
            raise web.HTTPBadRequest(text="expected multipart/form-data") from exc
        fields: dict[str, str] = {}
        temporary: Path | None = None
        filename = "speech.wav"
        total = 0
        try:
            while part := await multipart.next():
                if part.name == "file" and part.filename:
                    if temporary is not None:
                        raise web.HTTPBadRequest(text="only one audio file is accepted")
                    filename = Path(part.filename).name or filename
                    handle = tempfile.NamedTemporaryFile(prefix="gdictate-bridge-", suffix=".audio", delete=False)
                    temporary = Path(handle.name)
                    try:
                        while chunk := await part.read_chunk():
                            total += len(chunk)
                            if total > MAX_AUDIO_BYTES:
                                raise web.HTTPRequestEntityTooLarge(max_size=MAX_AUDIO_BYTES, actual_size=total)
                            handle.write(chunk)
                    finally:
                        handle.close()
                elif part.name:
                    fields[part.name] = (await part.text())[:200]
        except Exception:
            if temporary:
                temporary.unlink(missing_ok=True)
            raise
        if temporary is None or total < 44:
            if temporary:
                temporary.unlink(missing_ok=True)
            raise web.HTTPBadRequest(text="audio file is missing or too small")
        return temporary, filename, fields

    async def _upstream_transcribe(self, audio_path: Path, filename: str, fields: dict[str, str]) -> str:
        credentials = self.store.load()
        if not credentials:
            raise web.HTTPUnauthorized(text="ChatGPT is not paired")
        return await asyncio.to_thread(self._transcribe_with_chrome_tls, credentials, audio_path, filename, fields)

    @staticmethod
    def _chatgpt_account_id(access_token: str) -> str:
        try:
            encoded_payload = access_token.split(".")[1]
            encoded_payload += "=" * (-len(encoded_payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(encoded_payload))
            account_id = claims["https://api.openai.com/auth"]["chatgpt_account_id"]
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise web.HTTPUnauthorized(text="ChatGPT account identifier is unavailable; pair again") from exc
        if not isinstance(account_id, str) or not account_id:
            raise web.HTTPUnauthorized(text="ChatGPT account identifier is unavailable; pair again")
        return account_id

    def _transcribe_with_chrome_tls(
        self, credentials: dict[str, Any], audio_path: Path, filename: str, fields: dict[str, str]
    ) -> str:
        cookie_header = "; ".join(f"{name}={value}" for name, value in credentials.get("cookies", {}).items())
        headers = {
            "Authorization": f"Bearer {credentials['access_token']}",
            "ChatGPT-Account-ID": self._chatgpt_account_id(credentials["access_token"]),
            "Cookie": cookie_header,
            "Origin": "https://chatgpt.com",
            "Referer": "https://chatgpt.com/",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36",
        }
        multipart = CurlMime()
        multipart.addpart("file", filename=filename, content_type="audio/wav", local_path=audio_path)
        multipart.addpart("language", data=fields.get("language", ""))
        multipart.addpart("model", data=fields.get("model", "gpt-4o-transcribe"))
        multipart.addpart("response_format", data=fields.get("response_format", "json"))
        try:
            response = curl_requests.post(
                TRANSCRIBE_ENDPOINT,
                headers=headers,
                multipart=multipart,
                impersonate="chrome",
                timeout=120,
            )
        except (OSError, curl_requests.RequestsError) as exc:
            raise web.HTTPBadGateway(text="ChatGPT transcription network request failed") from exc
        finally:
            multipart.close()
        if response.status_code in (401, 403):
            raise web.HTTPUnauthorized(text="ChatGPT authorization rejected; pair again")
        if response.status_code >= 400:
            raise web.HTTPBadGateway(text=f"ChatGPT transcription request failed (HTTP {response.status_code})")
        try:
            result = response.json()
        except ValueError as exc:
            raise web.HTTPBadGateway(text="ChatGPT transcription returned invalid JSON") from exc
        text = result.get("text") if isinstance(result, dict) else None
        if not isinstance(text, str):
            raise web.HTTPBadGateway(text="ChatGPT transcription returned no text")
        return text.strip()

    async def transcribe(self, request: web.Request) -> web.Response:
        audio_path: Path | None = None
        try:
            audio_path, filename, fields = await self._upload(request)
            text = await self._upstream_transcribe(audio_path, filename, fields)
            return _cors(web.json_response({"text": text}), request)
        except web.HTTPException as exc:
            return _cors(web.json_response({"error": {"message": exc.text or exc.reason}} , status=exc.status), request)
        except aiohttp.ClientError:
            return _cors(web.json_response({"error": {"message": "ChatGPT transcription network request failed"}}, status=502), request)
        finally:
            if audio_path:
                audio_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="Loopback ChatGPT transcription bridge")
    parser.add_argument("--pair", action="store_true", help="print a one-time code accepted by the Connector")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--pid-file", type=Path)
    args = parser.parse_args()
    pairing_code = secrets.token_urlsafe(18) if args.pair else None
    if pairing_code:
        print(f"PAIRING CODE: {pairing_code}", flush=True)
        print("Enter it once in the ChatGPT Transcribe Connector popup.", flush=True)
    if args.pid_file:
        args.pid_file.parent.mkdir(parents=True, exist_ok=True)
        args.pid_file.write_text(str(os.getpid()), encoding="ascii")
    store = CredentialStore(APP_CONFIG_DIR / "chatgpt-transcribe-bridge.json")
    try:
        web.run_app(Bridge(store, pairing_code).app(), host=HOST, port=args.port, print=None)
    finally:
        if args.pid_file:
            args.pid_file.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
