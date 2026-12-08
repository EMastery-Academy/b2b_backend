"""Frappe CRM provider: placeholder until the adapter is built.

Selecting ``CRM_PROVIDER=frappe`` makes every call fail with ``IntegrationUnavailableError``
(HTTP 503 at the edge) instead of silently doing nothing. The adapter is "done" when
``tests/contract/test_crm_provider_contract.py`` passes against it (Lead/Deal doctypes,
``status`` + ``CRM Lead Status.type`` -> StageGroup, frappe REST + webhooks).
"""

from __future__ import annotations

from typing import Any

from app.core.errors import IntegrationUnavailableError
from app.modules.integrations.domain.models import CrmCapabilities, EndpointStatus


class FrappeCrmProvider:
    name = "frappe"
    capabilities = CrmCapabilities(tasks=False)

    def __init__(self, *, url: str | None = None, api_key: str | None = None, api_secret: str | None = None) -> None:
        self._url = url

    def __getattr__(self, item: str) -> Any:
        if item.startswith("_"):
            raise AttributeError(item)

        async def unavailable(*args: Any, **kwargs: Any) -> Any:
            raise IntegrationUnavailableError(f"Frappe CRM provider is not implemented yet ({item})")

        return unavailable

    def verify_webhook(self, payload: Any) -> bool:
        return False

    def parse_webhook(self, payload: Any) -> list[Any]:
        return []

    async def probe(self) -> dict[str, Any]:
        return {"ok": False, "error": "not_implemented"}

    def record_url(self, ref: Any) -> str | None:
        return None

    def health(self) -> list[EndpointStatus]:
        return [EndpointStatus(name="frappe", available=False, detail="adapter not implemented")]
