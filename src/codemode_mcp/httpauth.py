"""Access control for the HTTP proxy and dashboard: a shared token, required off localhost."""

from __future__ import annotations

import base64
import binascii
import hmac
import os
from typing import Any

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
TOKEN_ENV = "CODEMODE_TOKEN"
MIN_TOKEN_CHARS = 16


class HttpAuthError(RuntimeError):
    pass


def resolve_token(host: str, env_name: str = TOKEN_ENV) -> str | None:
    """Read the access token from the environment and refuse unsafe combinations.

    Listening on anything but localhost without a token would hand every tool of every
    configured server to whoever can reach the port, so that is an error, not a warning.
    """
    token = (os.environ.get(env_name) or "").strip() or None
    if token is not None and len(token) < MIN_TOKEN_CHARS:
        raise HttpAuthError(f"${env_name} is too short: use at least {MIN_TOKEN_CHARS} characters.")
    if token is None and host not in LOOPBACK_HOSTS:
        raise HttpAuthError(
            f"Refusing to listen on {host} without an access token: anyone who can reach this port could "
            f"call your tools. Set ${env_name} to a long random value "
            '(for example: python -c "import secrets; print(secrets.token_urlsafe(32))") '
            "and send it from the client as the header 'Authorization: Bearer <token>'. "
            "To use it from this machine only, keep the default --host 127.0.0.1."
        )
    return token


def _presented_token(headers: dict[bytes, bytes]) -> str | None:
    scheme, _, value = headers.get(b"authorization", b"").decode("latin-1").partition(" ")
    if scheme.lower() == "bearer":
        return value.strip()
    if scheme.lower() == "basic":  # what a browser sends for the dashboard: any user name, token as password
        try:
            return base64.b64decode(value.strip(), validate=True).decode("utf-8").partition(":")[2]
        except (binascii.Error, UnicodeDecodeError):
            return None
    return None


class TokenGate:
    """ASGI wrapper: every request must carry the token, as a Bearer header or a Basic password."""

    def __init__(self, app: Any, token: str, browser_prefixes: tuple[str, ...] = ()):
        self.app = app
        self.token = token.encode()
        self.browser_prefixes = browser_prefixes

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        given = _presented_token(dict(scope.get("headers") or []))
        if given is not None and hmac.compare_digest(given.encode(), self.token):
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        path = scope.get("path", "")
        browser = any(path == p or path.startswith(p.rstrip("/") + "/") for p in self.browser_prefixes)
        challenge = b'Basic realm="codemode-mcp"' if browser else b"Bearer"
        body = b"Unauthorized: send the access token as 'Authorization: Bearer <token>'.\n"
        await send(
            {
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode()),
                    (b"www-authenticate", challenge),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
