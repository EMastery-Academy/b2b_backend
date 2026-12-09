"""Provider ports. Business modules depend on these; adapters in ``infrastructure/<vendor>``
implement them, selected by settings through ``infrastructure/registry.py``.

A new vendor is done when it passes the shared contract suite in ``tests/contract``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from app.modules.integrations.domain.models import (
    CrmCapabilities,
    CrmEvent,
    CrmRecord,
    CrmUser,
    DeliveryReceipt,
    EmailActivity,
    EndpointStatus,
    EntityKind,
    EntityRef,
    FieldSpec,
    LeadDraft,
    MarketingContact,
    MarketingSyncResult,
    Pipeline,
    RecordChange,
    RecordChanges,
    Stage,
    StageSpec,
    TaskDraft,
    WhatsAppTemplateMessage,
)


@runtime_checkable
class CrmProvider(Protocol):
    """The sales CRM where reps work (Bitrix24 today; Frappe CRM, HubSpot… tomorrow)."""

    name: str
    capabilities: CrmCapabilities

    # records
    async def find_by_origin(self, kind: EntityKind, origin_id: str, *, originator: str) -> str | None: ...
    async def create_lead(self, draft: LeadDraft) -> str: ...
    async def get(self, ref: EntityRef) -> CrmRecord | None: ...
    async def update(self, ref: EntityRef, changes: RecordChanges) -> None: ...
    async def deals_for_lead(self, lead_id: str) -> list[CrmRecord]: ...
    async def list_deals(self, *, pipeline: str | None, statuses: Sequence[str], limit: int = 50) -> list[CrmRecord]: ...
    async def find_duplicates(self, *, emails: Sequence[str], phones: Sequence[str]) -> dict[EntityKind, list[str]]: ...
    async def changed_since(self, kind: EntityKind, since: datetime | None) -> list[RecordChange]: ...

    # people and activity
    async def get_user(self, user_id: str) -> CrmUser | None: ...
    async def add_task(self, task: TaskDraft) -> str: ...
    async def add_note(self, ref: EntityRef, text: str) -> str: ...
    async def find_email_by_origin(self, origin_id: str) -> str | None: ...
    async def send_email(self, email: EmailActivity) -> str: ...

    # configuration
    async def list_pipelines(self) -> list[Pipeline]: ...
    async def list_stages(self, kind: EntityKind, pipeline: str | None = None) -> list[Stage]: ...
    async def ensure_stage(self, kind: EntityKind, spec: StageSpec) -> bool: ...
    async def custom_field_exists(self, kind: EntityKind, key: str) -> bool: ...
    async def ensure_custom_field(self, kind: EntityKind, spec: FieldSpec) -> bool: ...

    # inbound
    def verify_webhook(self, payload: Mapping[str, Any]) -> bool: ...
    def parse_webhook(self, payload: Mapping[str, Any]) -> list[CrmEvent]: ...

    def record_url(self, ref: EntityRef) -> str | None: ...  # link for the rep, None if unknown
    def health(self) -> list[EndpointStatus]: ...
    async def probe(self) -> Mapping[str, Any]: ...  # live check: {"ok", "user_id"?, "admin"?, "error"?}


@runtime_checkable
class MarketingPlatform(Protocol):
    """Marketing automation / ESP mirror (ActiveCampaign today)."""

    name: str

    async def sync_contact(
        self,
        contact: MarketingContact,
        *,
        tags: Sequence[str] = (),
        subscribe: bool = False,
        event: str | None = None,
        event_data: str = "",
    ) -> MarketingSyncResult: ...

    async def add_tags(self, email: str, tags: Sequence[str]) -> int: ...
    async def track_event(self, email: str, event: str, data: str = "") -> bool: ...
    def verify_webhook(self, token: str | None) -> bool: ...


class EmailSender(Protocol):
    """One outbound email channel (SendPulse SMTP, Resend…)."""

    name: str

    async def send(self, email: Any) -> DeliveryReceipt: ...  # messaging.domain.models.OutboundEmail


class WhatsAppSender(Protocol):
    name: str

    async def send_template(self, message: WhatsAppTemplateMessage) -> DeliveryReceipt: ...
    async def contact_by_phone(self, phone: str) -> Mapping[str, Any] | None: ...
    async def messages(self, contact_id: str, *, size: int = 20) -> list[Mapping[str, Any]]: ...
    async def list_templates(self) -> list[Mapping[str, Any]]: ...
