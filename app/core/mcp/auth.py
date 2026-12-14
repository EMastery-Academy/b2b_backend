"""Bearer-token ASGI wrapper shared by the MCP endpoints.

The server supplies a verifier `(token, headers) -> principal`; it raises `AuthFailure` (401), and
`AuthFailure(forbidden=True)` (403) when the principal is known but no longer allowed. The wrapper
runs before the MCP transport, so the SDK never sees an unauthenticated request.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

Verifier = Callable[[str | None, Mapping[str, str]], Awaitable[Any]]


class AuthFailure(Exception):
    def __init__(self, message: str, *, forbidden: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.forbidden = forbidden


class BearerAuth:
    def __init__(
        self,
        inner: ASGIApp,
        *,
        verify: Verifier,
        principal_key: str,
        server_name: str,
        resource_metadata: str | None = None,
        api_key_headers: Sequence[str] = (),
    ) -> None:
        self.inner = inner
        self.verify = verify
        self.principal_key = principal_key
        self.server_name = server_name
        self.resource_metadata = resource_metadata
        # Connector UIs (Claude) can send fixed credentials as x-api-key instead of an OAuth token.
        self.api_key_headers = tuple(header.lower() for header in api_key_headers)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        headers = {key.decode("latin-1").lower(): value.decode("latin-1") for key, value in scope.get("headers", [])}
        authorization = headers.get("authorization", "")
        token = authorization[7:].strip() if authorization.lower().startswith("bearer ") else None
        if not token:
            for header in self.api_key_headers:
                raw = (headers.get(header) or "").strip()
                if raw:
                    token = raw[7:].strip() if raw.lower().startswith("bearer ") else raw
                    break
        try:
            principal = await self.verify(token, headers)
        except AuthFailure as exc:
            await deny(send, 403 if exc.forbidden else 401, exc.message, self.server_name, self.resource_metadata)
            return
        scope.setdefault("state", {})[self.principal_key] = principal
        await self.inner(scope, receive, send)


async def deny(send: Send, status: int, message: str, server_name: str,
               resource_metadata: str | None = None) -> None:
    error = "invalid_token" if status == 401 else "insufficient_scope"
    body = json.dumps({"error": error, "error_description": message}).encode()
    challenge = f'Bearer realm="{server_name}", error="{error}"'
    if resource_metadata:
        challenge += f', resource_metadata="{resource_metadata}"'
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
        (b"www-authenticate", challenge.encode())]})
    await send({"type": "http.response.body", "body": body})
