"""Provider ports. Business modules depend on these; adapters in ``infrastructure/<vendor>``
implement them, selected by settings through ``infrastructure/registry.py``.

A new vendor is done when it passes the shared contract suite in ``tests/contract``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from app.modules.integrations.domain.models import (
    BusyTime,
    CalendarAccount,
    CalendarEvent,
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
    MeetingDraft,
    Pipeline,
    RecordChange,
    RecordChanges,
    Stage,
    StageGroup,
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


# Neutral field names for ``CrmAdmin.update_fields`` / ``create_*`` (adapters map them to their own
# codes). Custom fields use their ``CustomField`` value; a provider may also accept its raw codes
# (Bitrix ``UF_CRM_*``) when its field schema says they are writable.
RECORD_FIELDS: dict[str, frozenset[str]] = {
    "lead": frozenset({"title", "first_name", "last_name", "company", "position", "comments", "emails", "phones",
                       "website", "assignee_id", "source_id", "source_description", "amount", "currency",
                       "country_code"}),
    "deal": frozenset({"title", "comments", "assignee_id", "amount", "currency", "source_id",
                       "source_description", "contact_id"}),
    "contact": frozenset({"first_name", "last_name", "position", "comments", "emails", "phones", "assignee_id"}),
}


@runtime_checkable
class CrmAdmin(Protocol):
    """Optional CRM configuration and full record edits (Bitrix today). Callers check
    ``isinstance(provider, CrmAdmin)`` and degrade with ``CrmCapabilityUnavailable`` otherwise."""

    async def field_schema(self, kind: EntityKind) -> list[dict[str, Any]]: ...
    async def update_fields(self, ref: EntityRef, fields: Mapping[str, Any]) -> list[str]: ...
    async def create_contact(self, fields: Mapping[str, Any]) -> str: ...
    async def create_deal(self, fields: Mapping[str, Any]) -> str: ...
    async def move_deal_pipeline(self, deal_id: str, pipeline: str, stage_id: str) -> None: ...
    async def create_stage(
        self, kind: EntityKind, *, name: str, pipeline: str | None = None, sort: int | None = None,
        color: str | None = None, group: StageGroup = StageGroup.OPEN,
    ) -> Stage: ...
    async def update_stage(
        self, kind: EntityKind, stage_id: str, *, pipeline: str | None = None, name: str | None = None,
        sort: int | None = None, color: str | None = None,
    ) -> Stage: ...
    async def delete_stage(self, kind: EntityKind, stage_id: str, *, pipeline: str | None = None) -> None: ...
    async def stage_has_records(self, kind: EntityKind, stage_id: str, *, pipeline: str | None = None) -> bool: ...
    async def create_pipeline(self, name: str, *, sort: int | None = None) -> Pipeline: ...
    async def rename_pipeline(self, pipeline_id: str, name: str) -> Pipeline: ...
    # Per endpoint: the scopes it holds, or the error code it answered. None: the provider cannot tell.
    async def granted_scopes(self) -> dict[str, list[str] | str] | None: ...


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


@runtime_checkable
class MeetingCalendar(Protocol):
    """Calendar + video-call provider for staff-scheduled meetings (Google Calendar / Meet today).

    Hosts connect their own account once (OAuth); every call acts as that host. Raises
    ``CalendarAccessRevoked`` when the host must connect again and ``CalendarError`` otherwise."""

    name: str

    def authorize_url(self, *, state: str, code_challenge: str, login_hint: str | None = None) -> str: ...
    async def exchange_code(self, code: str, *, code_verifier: str) -> CalendarAccount: ...
    async def revoke(self, account: CalendarAccount) -> None: ...
    async def busy(self, account: CalendarAccount, start: datetime, end: datetime) -> list[BusyTime]: ...
    async def create(self, account: CalendarAccount, draft: MeetingDraft) -> CalendarEvent: ...
    async def update(self, account: CalendarAccount, draft: MeetingDraft) -> CalendarEvent: ...
    async def cancel(self, account: CalendarAccount, event_id: str) -> None: ...
    async def get(self, account: CalendarAccount, event_id: str) -> CalendarEvent | None: ...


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
