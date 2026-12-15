"""Client ID Metadata Documents (MCP 2025-11-25 authorization): `client_id` is an https URL whose
JSON document describes the client, instead of dynamic registration.

Only documents on a host in `LABS_MCP_OAUTH_REDIRECT_HOSTS` are fetched (so the API never makes
requests to arbitrary hosts), without following redirects, with a 5 s timeout and a 64 KB cap. The
document must name itself as `client_id`, be usable as a public client (`token_endpoint_auth_method: none`,
or `none` in `token_endpoint_auth_methods_supported`)
and only use allowed redirect URIs. Fetched documents are cached in `iam.oauth_clients` for 24 h.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.core.mcp.oauth.policy import OAuthPolicy

MAX_BYTES = 64 * 1024
TIMEOUT_SECONDS = 5.0
CACHE_HOURS = 24


class ClientMetadataError(Exception):
    pass


def is_metadata_url(client_id: str) -> bool:
    parts = urlsplit(client_id)
    return parts.scheme == "https" and bool(parts.hostname) and parts.path not in ("", "/")


def check_document(policy: OAuthPolicy, url: str, document: Any) -> dict[str, Any]:
    """Validate a fetched document; returns the client metadata to store (public client)."""
    if not isinstance(document, dict):
        raise ClientMetadataError("Client metadata document is not a JSON object")
    if document.get("client_id") != url:
        raise ClientMetadataError("Client metadata document must name its own URL as client_id")
    # We serve public clients only (PKCE, no client authentication at /token). A client whose preferred
    # method is another one may still be used as public when it lists "none" as supported (ChatGPT's
    # document prefers private_key_jwt and supports none).
    method = document.get("token_endpoint_auth_method") or "none"
    supported = document.get("token_endpoint_auth_methods_supported") or []
    if method != "none" and not (isinstance(supported, list) and "none" in supported):
        raise ClientMetadataError("Only public clients (token_endpoint_auth_method: none) are supported")
    uris = document.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(isinstance(uri, str) for uri in uris):
        raise ClientMetadataError("Client metadata document needs redirect_uris")
    refused = [uri for uri in uris if policy.redirect_kind(uri) is None]
    if refused:
        raise ClientMetadataError(f"Redirect URI not allowed: {refused[0]}")
    grant_types = document.get("grant_types") or ["authorization_code", "refresh_token"]
    return {
        "client_id": url,
        "client_name": str(document.get("client_name") or urlsplit(url).hostname)[:200],
        "client_uri": document.get("client_uri"),
        "logo_uri": document.get("logo_uri"),
        "redirect_uris": uris,
        "grant_types": [g for g in grant_types if g in ("authorization_code", "refresh_token")],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


async def fetch_document(policy: OAuthPolicy, url: str, *, transport: httpx.AsyncBaseTransport | None = None,
                         ) -> dict[str, Any]:
    host = (urlsplit(url).hostname or "").lower()
    if not is_metadata_url(url) or not policy._host_listed(host):
        raise ClientMetadataError(f"Client metadata host not allowed: {host or url}")
    async with httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False, transport=transport) as client:
        async with client.stream("GET", url, headers={"Accept": "application/json"}) as response:
            if response.status_code != 200:
                raise ClientMetadataError(f"Client metadata document returned HTTP {response.status_code}")
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ClientMetadataError("Client metadata document is too large")
    try:
        document = json.loads(body)
    except ValueError as exc:
        raise ClientMetadataError("Client metadata document is not JSON") from exc
    return check_document(policy, url, document)
