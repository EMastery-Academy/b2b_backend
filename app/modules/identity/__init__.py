"""Admin identity: users, scopes, sessions, service API keys, audit trail.

Other modules import only this package's public surface. Exports resolve lazily because
``app.core.config`` imports ``app.modules.identity.settings`` (package __init__ runs first).
"""

from __future__ import annotations

from typing import Any

_EXPORTS = {
    "AdminUser": "app.modules.identity.domain.models",
    "Principal": "app.modules.identity.domain.models",
    "get_audit_service": "app.modules.identity.presentation.dependencies",
    "get_current_admin": "app.modules.identity.presentation.dependencies",
    "require_api_key": "app.modules.identity.presentation.dependencies",
    "require_permissions": "app.modules.identity.presentation.dependencies",
}
__all__ = list(_EXPORTS)


def __getattr__(name: str) -> Any:
    if name in _EXPORTS:
        import importlib

        return getattr(importlib.import_module(_EXPORTS[name]), name)
    raise AttributeError(name)
