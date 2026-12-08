"""The CRM contract against the Bitrix provider over the in-memory Bitrix simulator."""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.integrations.domain.models import CustomField, EntityKind, EntityRef
from app.modules.integrations.infrastructure.bitrix.provider import BitrixCrmProvider
from app.modules.integrations.infrastructure.bitrix.simulator import MemorySimStore, SimulatedBitrixAdapter
from tests.contract.crm.contract import CrmProviderContract

TOKEN = "contract-outbound-token"
DOMAIN = "crm.example.test"
EVENTS = {
    (EntityKind.LEAD, "created"): "ONCRMLEADADD",
    (EntityKind.LEAD, "updated"): "ONCRMLEADUPDATE",
    (EntityKind.LEAD, "deleted"): "ONCRMLEADDELETE",
    (EntityKind.DEAL, "created"): "ONCRMDEALADD",
    (EntityKind.DEAL, "updated"): "ONCRMDEALUPDATE",
    (EntityKind.DEAL, "deleted"): "ONCRMDEALDELETE",
}
FIELD_MAP = {
    CustomField.BOOKING_LINK: "UF_CRM_1775660373352",
    CustomField.TAGS: "UF_CRM_SA_TAGS",
    CustomField.REPLIED: "UF_CRM_SA_REPLIED",
}


class BitrixSimulatorHarness:
    known_user_id = "14"

    def __init__(self) -> None:
        self.dialect = SimulatedBitrixAdapter(MemorySimStore())
        self.provider = BitrixCrmProvider(self.dialect, field_map=FIELD_MAP, outbound_token=TOKEN, domain=DOMAIN)

    async def rep_moves(self, ref: EntityRef, status: str) -> None:
        if ref.kind == EntityKind.LEAD:
            await self.dialect.update_lead(int(ref.id), {"STATUS_ID": status})
        else:
            await self.dialect.update_deal(int(ref.id), {"STAGE_ID": status})

    async def rep_converts(self, lead_id: str) -> str:
        return str(await self.dialect.convert_lead(int(lead_id)))

    def webhook(self, kind: EntityKind, action: str, entity_id: str, *, authentic: bool = True) -> Any:
        # Bitrix posts form-encoded; the router hands the provider the decoded pairs.
        return {
            "event": EVENTS[(kind, action)],
            "data[FIELDS][ID]": entity_id,
            "ts": "1765180800",
            "auth[domain]": DOMAIN,
            "auth[application_token]": TOKEN if authentic else "forged",
        }


class TestBitrixProviderOverSimulator(CrmProviderContract):
    @pytest.fixture
    def harness(self) -> BitrixSimulatorHarness:
        return BitrixSimulatorHarness()
