import hashlib
import ipaddress
import re
import uuid
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass

from fastapi import Request


FINGERPRINT_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


@dataclass(frozen=True)
class ClientContext:
    request_id: str
    fingerprint_hash: str
    fingerprint_source: str
    ip_hash: str
    user_agent_hash: str
    client_ip: str
    user_agent: str
    customer_id: str | None = None


@dataclass(frozen=True)
class RequestTrace:
    """Request-scoped context attached to audit rows written during the request."""

    request_id: str
    ip_hash: str
    fingerprint_hash: str
    user_agent_hash: str
    method: str
    path: str


# Set by `RequestContextMiddleware`; read by audit writers (including the admin
# trace middleware and manual `AdminAuditService.record` calls).
request_trace: ContextVar[RequestTrace | None] = ContextVar("request_trace", default=None)


def new_request_id() -> str:
    return str(uuid.uuid4())


def valid_or_new_request_id(value: str | None) -> str:
    if not value:
        return new_request_id()
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return new_request_id()


def stable_hash(value: str, *, secret: str) -> str:
    return hashlib.sha256(f"{secret}:{value}".encode("utf-8")).hexdigest()


def is_valid_fingerprint(value: str | None) -> bool:
    if not value:
        return False
    return bool(FINGERPRINT_PATTERN.fullmatch(value))


def client_ip_from_request(request: Request, *, trusted_proxies: Sequence[str] = ("*",)) -> str:
    """The address the request really came from.

    X-Forwarded-For is only believed when the connecting peer is a trusted proxy. The header is
    then read from the right: each proxy appends the address it saw, so the first entry that is
    not itself a trusted proxy is the client. Anything further left was supplied by that client.
    """
    peer = request.client.host if request.client else None
    forwarded = [
        part.strip()
        for part in (request.headers.get("x-forwarded-for") or "").split(",")
        if part.strip()
    ]
    if "*" in trusted_proxies:
        return forwarded[0] if forwarded else (peer or "unknown")
    if peer is None:
        return "unknown"
    if not forwarded or not _is_trusted_proxy(peer, trusted_proxies):
        return peer
    for address in reversed(forwarded):
        if not _is_trusted_proxy(address, trusted_proxies):
            return address
    return forwarded[0]


def _is_trusted_proxy(address: str, trusted_proxies: Sequence[str]) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    for entry in trusted_proxies:
        try:
            if ip in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def build_client_context(
    request: Request,
    *,
    request_id: str,
    fingerprint_header: str,
    hash_secret: str,
    trusted_proxies: Sequence[str] = ("*",),
) -> ClientContext:
    client_ip = client_ip_from_request(request, trusted_proxies=trusted_proxies)
    user_agent = request.headers.get("user-agent", "")
    supplied_fingerprint = request.headers.get(fingerprint_header)
    if is_valid_fingerprint(supplied_fingerprint):
        fingerprint_source = "header"
        fingerprint_material = supplied_fingerprint or ""
    else:
        fingerprint_source = "fallback"
        fingerprint_material = f"{client_ip}|{user_agent}|{request.headers.get('accept-language', '')}"

    return ClientContext(
        request_id=request_id,
        fingerprint_hash=stable_hash(fingerprint_material, secret=hash_secret),
        fingerprint_source=fingerprint_source,
        ip_hash=stable_hash(client_ip, secret=hash_secret),
        user_agent_hash=stable_hash(user_agent, secret=hash_secret),
        client_ip=client_ip,
        user_agent=user_agent,
        customer_id=None,
    )
