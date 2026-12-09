"""Admin permission scopes: ``<area>:<action>``.

A grant may be exact (``sales:read``), an area wildcard (``sales:*``) or ``*`` (everything).
Routers ask for one of several scopes (``require_permissions(SALES_READ, SALES_WRITE)``).
"""

from __future__ import annotations

from collections.abc import Iterable

ALL = "*"

SALES_READ = "sales:read"
SALES_WRITE = "sales:write"
MARKETING_READ = "marketing:read"
MARKETING_WRITE = "marketing:write"
MESSAGING_READ = "messaging:read"
MESSAGING_WRITE = "messaging:write"
CATALOG_READ = "catalog:read"
CATALOG_WRITE = "catalog:write"
INTEGRATIONS_READ = "integrations:read"
INTEGRATIONS_ADMIN = "integrations:admin"
IDENTITY_ADMIN = "identity:admin"
AUDIT_READ = "audit:read"
# Content team: email copy and layout only (no automations, no sends to real contacts).
CONTENT_READ = "content:read"
CONTENT_WRITE = "content:write"
CONTENT_PUBLISH = "content:publish"
# Service API keys (machine callers) — never given to people.
SALES_INTAKE = "sales:intake"

KNOWN_SCOPES: frozenset[str] = frozenset(
    {
        SALES_READ,
        SALES_WRITE,
        MARKETING_READ,
        MARKETING_WRITE,
        MESSAGING_READ,
        MESSAGING_WRITE,
        CATALOG_READ,
        CATALOG_WRITE,
        INTEGRATIONS_READ,
        INTEGRATIONS_ADMIN,
        IDENTITY_ADMIN,
        AUDIT_READ,
        CONTENT_READ,
        CONTENT_WRITE,
        CONTENT_PUBLISH,
        SALES_INTAKE,
    }
)


def is_valid_grant(grant: str) -> bool:
    if grant == ALL or grant in KNOWN_SCOPES:
        return True
    area, _, action = grant.partition(":")
    return action == "*" and any(scope.startswith(f"{area}:") for scope in KNOWN_SCOPES)


def scope_grants(grants: Iterable[str], required: str) -> bool:
    """True when any grant covers ``required``."""
    area = required.partition(":")[0]
    for grant in grants:
        if grant == ALL or grant == required or grant == f"{area}:*":
            return True
    return False
