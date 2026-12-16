"""Provider-neutral records exchanged between business modules and provider adapters.

Business modules speak only this vocabulary. Every vendor detail (Bitrix ``STATUS_ID`` /
``UF_CRM_*`` fields, ActiveCampaign perstags, SendPulse bot ids) stays inside an adapter.

Ids are strings: Bitrix uses integers, Frappe CRM uses names such as ``CRM-LEAD-2026-00042``.
Stage/status ids are the provider's own (``UC_MEETDONE``, ``C0:WON``); business code maps them
to meaning through the stage map, never by comparing literals.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any


class EntityKind(StrEnum):
    LEAD = "lead"
    DEAL = "deal"
    CONTACT = "contact"


class StageGroup(StrEnum):
    """Where a status sits in its pipeline (Bitrix semantics P/S/F, Frappe status type)."""

    OPEN = "open"
    WON = "won"
    LOST = "lost"


@dataclass(frozen=True)
class EntityRef:
    kind: EntityKind
    id: str

    def __str__(self) -> str:
        return f"{self.kind.value}:{self.id}"


# Neutral names of the custom fields the sales process reads/writes. Each provider maps them
# to its own field names (Bitrix: UF_CRM_*; configured, not hard-coded in business code).
class CustomField(StrEnum):
    MEETING_AT = "meeting_at"  # lead: booked discovery meeting (datetime)
    DEAL_MEETING_AT = "deal_meeting_at"  # deal: meeting date-time
    MEETING_LINK = "meeting_link"
    TAGS = "tags"  # SA-* milestone tags (multiple)
    REPLIED = "replied"  # rep ticked "customer replied"
    PROPOSAL_URL = "proposal_url"
    LOSS_REASON = "loss_reason"
    PARTNER_LOGO = "partner_logo"
    # Company pages (sales/application/company_pages.py): what the rep fills on the deal, the links we write.
    OFFER_USERS = "offer_users"
    OFFER_YEARS = "offer_years"
    OFFER_DISCOUNT = "offer_discount"
    OFFER_URL = "offer_url"
    ONBOARDING_URL = "onboarding_url"
    NEEDS_URL = "needs_url"


@dataclass(frozen=True)
class CrmRecord:
    """A lead, deal or contact as the business modules see it."""

    ref: EntityRef
    title: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    company: str | None = None
    position: str | None = None
    emails: tuple[str, ...] = ()
    phones: tuple[str, ...] = ()
    website: str | None = None
    country_code: str | None = None
    status: str | None = None  # lead status / deal stage, provider id
    stage_group: StageGroup = StageGroup.OPEN
    pipeline: str | None = None  # deal pipeline/category id
    assignee_id: str | None = None
    contact_id: str | None = None
    lead_id: str | None = None  # for a deal: the lead it was converted from
    origin_id: str | None = None
    originator: str | None = None
    source_description: str | None = None
    utm: Mapping[str, str] = field(default_factory=dict)
    amount: Decimal | None = None
    currency: str | None = None
    comments: str | None = None
    created_at: datetime | None = None
    modified_at: datetime | None = None
    stage_changed_at: datetime | None = None
    custom: Mapping[str, Any] = field(default_factory=dict)  # CustomField value -> value
    raw: Mapping[str, Any] = field(default_factory=dict)  # provider payload; adapters/diagnostics only

    @property
    def full_name(self) -> str:
        return " ".join(part for part in (self.first_name, self.last_name) if part).strip()

    @property
    def email(self) -> str | None:
        return self.emails[0] if self.emails else None

    @property
    def phone(self) -> str | None:
        return self.phones[0] if self.phones else None


@dataclass(frozen=True)
class LeadDraft:
    """A new lead. ``custom`` holds CustomField values. ``extra`` carries provider field codes
    that come from configuration, not code (e.g. CRM_LEAD_SEGMENT_FIELDS: key -> UF code), and is
    passed to the provider as-is."""

    title: str
    first_name: str
    last_name: str = ""
    company: str | None = None
    position: str | None = None
    emails: tuple[str, ...] = ()
    phones: tuple[str, ...] = ()
    website: str | None = None
    country_code: str | None = None  # ISO 3166-1 alpha-2
    country_name: str | None = None
    comments: str | None = None
    assignee_id: str | None = None
    source_description: str | None = None
    origin_id: str | None = None
    originator: str | None = None
    utm: Mapping[str, str] = field(default_factory=dict)
    custom: Mapping[str, Any] = field(default_factory=dict)
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RecordChanges:
    """A partial update. ``None`` = leave unchanged."""

    status: str | None = None
    assignee_id: str | None = None
    comments: str | None = None
    custom: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TaskDraft:
    title: str
    description: str
    assignee_id: str
    deadline: datetime
    links: tuple[EntityRef, ...] = ()


@dataclass(frozen=True)
class CalendarAccount:
    """A connected calendar of one meeting host."""

    email: str
    refresh_token: str = field(repr=False)


@dataclass(frozen=True)
class MeetingDraft:
    """The calendar event to create or replace. ``event_id`` is ours, so a retry never adds a second one."""

    event_id: str
    title: str
    start: datetime
    duration_minutes: int
    description: str = ""
    guests: tuple[str, ...] = ()


@dataclass(frozen=True)
class CalendarEvent:
    id: str
    start: datetime | None
    duration_minutes: int | None = None
    link: str | None = None  # video-call link
    url: str | None = None  # the event in the host's calendar
    cancelled: bool = False


@dataclass(frozen=True)
class BusyTime:
    start: datetime
    end: datetime


@dataclass(frozen=True)
class CrmUser:
    id: str
    name: str
    email: str | None = None
    phone: str | None = None
    active: bool = True


@dataclass(frozen=True)
class Stage:
    id: str
    name: str
    sort: int
    group: StageGroup
    pipeline: str | None = None


@dataclass(frozen=True)
class Pipeline:
    id: str
    name: str


@dataclass(frozen=True)
class StageSpec:
    id: str
    name: str
    sort: int
    group: StageGroup = StageGroup.OPEN
    pipeline: str | None = None
    color: str | None = None  # "#RRGGBB", a UI hint


@dataclass(frozen=True)
class FieldSpec:
    """A custom field the process needs (created by ``ensure_custom_field``)."""

    key: str  # CustomField value
    label: str
    type: str = "string"  # string | boolean | datetime | url | integer | double
    multiple: bool = False
    labels: Mapping[str, str] = field(default_factory=dict)  # language -> label (overrides ``label``)


@dataclass(frozen=True)
class RecordChange:
    """One row of ``changed_since``: enough to decide whether a journey must react."""

    ref: EntityRef
    status: str | None
    modified_at: datetime | None
    pipeline: str | None = None
    lead_id: str | None = None
    originator: str | None = None
    source_description: str | None = None


@dataclass(frozen=True)
class CrmEvent:
    """A provider webhook, normalised. ``action``: created | updated | deleted.

    ``name`` is the vendor's event name (stored for the admin view) and ``key`` a stable
    dedupe key: the same delivery retried by the CRM gets the same key."""

    action: str
    ref: EntityRef
    name: str = ""
    key: str = ""
    source: str = ""  # inbound-event source label stored with the event (Bitrix: "bitrix24")
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class EmailActivity:
    """An email sent from a rep's mailbox connected to the CRM, logged on the record timeline."""

    ref: EntityRef
    to_email: str
    to_name: str | None
    from_user_id: str
    from_address: str  # "Name <rep@company.com>"
    subject: str
    html: str
    origin_id: str  # idempotency key: look it up before sending again
    contact_id: str | None = None  # for a deal: the contact addressed (else the provider looks it up)


@dataclass(frozen=True)
class EndpointStatus:
    name: str
    available: bool
    detail: str | None = None


@dataclass(frozen=True)
class CrmCapabilities:
    """What a provider supports; business code degrades on these, never on vendor names."""

    rep_mailbox_email: bool = False  # EmailActivity
    webhooks: bool = False  # parse_webhook
    duplicate_search: bool = False
    custom_stages: bool = False  # ensure_stage
    custom_fields: bool = False  # ensure_custom_field
    tasks: bool = True


# ----------------------------------------------------------------------------- marketing


@dataclass(frozen=True)
class MarketingContact:
    email: str
    full_name: str | None = None
    phone: str | None = None
    fields: Mapping[str, str] = field(default_factory=dict)  # neutral marketing field key -> value


@dataclass(frozen=True)
class MarketingSyncResult:
    contact_id: str
    tags_applied: int = 0
    event_sent: str | None = None


# ----------------------------------------------------------------------------- messaging


@dataclass(frozen=True)
class WhatsAppTemplateMessage:
    phone: str
    template: str
    language: str = "ar"
    components: tuple[Mapping[str, Any], ...] = ()


@dataclass(frozen=True)
class DeliveryReceipt:
    provider: str
    message_id: str
