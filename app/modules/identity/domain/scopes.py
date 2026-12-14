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
# AI access (MCP at /mcp): use it, mint full-access connections, and connections that never expire.
AI_USE = "ai:use"
AI_FULL_ACCESS = "ai:full_access"
AI_NO_EXPIRY = "ai:no_expiry"
# Bitrix CRM records (leads, deals, contacts) read and write-back (notes, tasks).
CRM_READ = "crm:read"
CRM_WRITE = "crm:write"
# Bulk email to a segment of leads (one-off campaigns).
CAMPAIGNS_SEND = "campaigns:send"
# Publishing marketing flows (automations) so they run on real leads.
FLOWS_PUBLISH = "flows:publish"
# Inbound webhook events (replay, token rotation) and outbound webhook subscriptions.
WEBHOOKS_READ = "webhooks:read"
WEBHOOKS_MANAGE = "webhooks:manage"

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
        AI_USE,
        AI_FULL_ACCESS,
        AI_NO_EXPIRY,
        CRM_READ,
        CRM_WRITE,
        CAMPAIGNS_SEND,
        FLOWS_PUBLISH,
        WEBHOOKS_READ,
        WEBHOOKS_MANAGE,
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
