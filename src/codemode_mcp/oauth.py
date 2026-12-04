"""OAuth 2.1 (authorization code + PKCE) for remote MCP servers.

Uses the MCP SDK's ``OAuthClientProvider`` with:

* a file-backed token store under ``~/.codemode-mcp/oauth/<server>.json`` (refresh tokens
  are reused, so the browser only opens on first login or after revocation);
* a one-shot localhost callback server to receive the authorization code;
* dynamic client registration by default, or a pre-registered ``client_id``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sys
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken

from .config import ServerConfig
from .usage import codemode_home

log = logging.getLogger("codemode_mcp")

DEFAULT_REDIRECT_PORT = 33418
_SUCCESS_PAGE = (
    b"<!doctype html><title>codemode-mcp</title><body style='font-family:sans-serif;padding:3em'>"
    b"<h2>Signed in &#10003;</h2><p>You can close this window and return to your app.</p></body>"
)


def token_path(cfg: ServerConfig) -> Path:
    digest = hashlib.sha256((cfg.url or "").encode()).hexdigest()[:10]
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in cfg.name)
    return codemode_home() / "oauth" / f"{safe}-{digest}.json"


class FileTokenStorage:
    """``TokenStorage`` implementation persisting tokens and client registration as JSON."""

    def __init__(self, path: Path):
        self.path = path

    def _load(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    async def get_tokens(self) -> OAuthToken | None:
        raw = self._load().get("tokens")
        return OAuthToken.model_validate(raw) if raw else None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        data = self._load()
        data["tokens"] = tokens.model_dump(mode="json", exclude_none=True)
        self._save(data)

    async def get_client_info(self) -> OAuthClientInformationFull | None:
        raw = self._load().get("client_info")
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        data = self._load()
        data["client_info"] = client_info.model_dump(mode="json", exclude_none=True)
        self._save(data)

    def clear(self) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()


class CallbackServer:
    """Minimal one-shot HTTP server on localhost that captures ``?code=...&state=...``."""

    def __init__(self, port: int):
        self.port = port
        self._server: asyncio.base_events.Server | None = None
        self._result: asyncio.Future[AuthorizationCodeResult] | None = None

    async def start(self) -> None:
        if self._server is not None:
            return
        self._result = asyncio.get_running_loop().create_future()
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = (await reader.readline()).decode(errors="replace")
            while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                pass
            parts = request_line.split(" ")
            query = parse_qs(urlparse(parts[1]).query) if len(parts) > 1 else {}
            if "code" in query or "error" in query:
                status, body = (
                    (b"200 OK", _SUCCESS_PAGE)
                    if "code" in query
                    else (b"400 Bad Request", b"Authorization failed: " + query.get("error", ["unknown"])[0].encode())
                )
                if self._result and not self._result.done():
                    if "code" in query:
                        self._result.set_result(
                            AuthorizationCodeResult(
                                code=query["code"][0],
                                state=(query.get("state") or [None])[0],
                                iss=(query.get("iss") or [None])[0],
                            )
                        )
                    else:
                        self._result.set_exception(
                            RuntimeError(
                                f"OAuth authorization failed: {query.get('error_description', query['error'])[0]}"
                            )
                        )
            else:
                status, body = b"404 Not Found", b"Not found"
            writer.write(
                b"HTTP/1.1 "
                + status
                + b"\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
            await writer.drain()
        finally:
            writer.close()

    async def wait(self, timeout: float) -> AuthorizationCodeResult:
        assert self._result is not None
        try:
            return await asyncio.wait_for(self._result, timeout)
        finally:
            await self.stop()

    async def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
            with contextlib.suppress(Exception):
                await server.wait_closed()


def build_oauth_provider(
    cfg: ServerConfig, *, open_browser: bool = True, timeout: float = 300.0
) -> OAuthClientProvider:
    opts = dict(cfg.oauth or {})
    port = int(opts.get("redirect_port") or DEFAULT_REDIRECT_PORT)
    redirect_uri = f"http://localhost:{port}/callback"
    scopes = opts.get("scopes")
    scope = " ".join(scopes) if isinstance(scopes, list) else scopes
    storage = FileTokenStorage(token_path(cfg))
    if opts.get("client_id"):
        # Pre-registered client: seed the store so dynamic registration is skipped.
        info = {
            "client_id": opts["client_id"],
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        }
        if opts.get("client_secret"):
            info["client_secret"] = opts["client_secret"]
            info["token_endpoint_auth_method"] = opts.get("token_endpoint_auth_method", "client_secret_post")
        else:
            info["token_endpoint_auth_method"] = "none"
        if scope:
            info["scope"] = scope
        data = storage._load()
        if data.get("client_info", {}).get("client_id") != opts["client_id"]:
            data["client_info"] = info
            storage._save(data)

    callback = CallbackServer(port)

    async def redirect_handler(url: str) -> None:
        await callback.start()
        print(f"\n[codemode-mcp] Sign in to MCP server {cfg.name!r}:\n  {url}\n", file=sys.stderr, flush=True)
        if open_browser:
            with contextlib.suppress(Exception):
                webbrowser.open(url)

    async def callback_handler() -> AuthorizationCodeResult:
        await callback.start()
        return await callback.wait(timeout)

    metadata = OAuthClientMetadata(
        client_name=opts.get("client_name") or "codemode-mcp",
        redirect_uris=[redirect_uri],  # type: ignore[list-item]
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="client_secret_post" if opts.get("client_secret") else "none",
        scope=scope,
    )
    return OAuthClientProvider(
        server_url=cfg.url or "",
        client_metadata=metadata,
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )
