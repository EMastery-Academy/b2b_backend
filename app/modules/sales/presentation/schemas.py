"""HTTP contracts. The intake body is the demo1 booking payload (camelCase) plus attribution."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.modules.sales.domain.models import (
    EMPLOYEE_RANGE_BY_VALUE,
    Attribution,
    BookingLead,
    DealStage,
    LeadStage,
)

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
PHONE_RE = re.compile(r"^\+?\d{8,15}$")
WEBSITE_RE = re.compile(r"^(https?://)?([a-z0-9-]+\.)+[a-z]{2,}(:\d+)?([/?#]\S*)?$", re.IGNORECASE)


def _clean(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    value = " ".join(str(value).split())[:limit]
    return value or None


class AttributionIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    utm_source: str | None = None
    utm_medium: str | None = None
    utm_campaign: str | None = None
    utm_content: str | None = None
    utm_term: str | None = None
    gclid: str | None = None
    fbclid: str | None = None
    referrer: str | None = None
    landing_path: str | None = None
    # Kept in payload_json for channel classification (domain/segmentation.py), not in columns.
    utm_id: str | None = Field(default=None, max_length=200)
    gbraid: str | None = Field(default=None, max_length=300)
    wbraid: str | None = Field(default=None, max_length=300)
    msclkid: str | None = Field(default=None, max_length=300)
    ttclid: str | None = Field(default=None, max_length=300)
    li_fat_id: str | None = Field(default=None, max_length=300)
    sccid: str | None = Field(default=None, max_length=300)
    captured_at: str | None = Field(default=None, max_length=40)

    def to_domain(self) -> Attribution:
        return Attribution(
            utm_source=_clean(self.utm_source, 200),
            utm_medium=_clean(self.utm_medium, 200),
            utm_campaign=_clean(self.utm_campaign, 200),
            utm_content=_clean(self.utm_content, 200),
            utm_term=_clean(self.utm_term, 200),
            gclid=_clean(self.gclid, 300),
            fbclid=_clean(self.fbclid, 300),
            referrer=_clean(self.referrer, 1000),
            landing_path=_clean(self.landing_path, 500),
        )


class LeadIntakeIn(BaseModel):
    """Same rules as ``validateBooking`` in demo1/src/lib/booking.ts."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    company: str = Field(min_length=2, max_length=200)
    full_name: str = Field(alias="fullName", min_length=3, max_length=150)
    phone: str = Field(max_length=32)
    email: str = Field(max_length=254)
    employees: str
    sales_employees: int = Field(alias="salesEmployees", ge=0, le=100000)
    country: str = Field(pattern=r"^[A-Z]{2}$")
    country_name: str = Field(alias="countryName", min_length=2, max_length=120)
    website: str | None = Field(default=None, max_length=300)
    hp: str | None = Field(default=None, max_length=200)
    source: Literal["booking_form", "direct_form"] = "booking_form"
    attribution: AttributionIn | None = None
    # Qualification answers (labels, as demo1 sends them) and landing behaviour. Stored in
    # payload_json and read by domain/segmentation.py; never required (older pages omit them).
    sector: str | None = Field(default=None, max_length=200)
    plan: str | None = Field(default=None, max_length=200)
    job_title: str | None = Field(default=None, alias="jobTitle", max_length=200)
    challenge: str | None = Field(default=None, max_length=2000)
    decision_partner: str | None = Field(default=None, alias="decisionPartner", max_length=200)
    start_timeline: str | None = Field(default=None, alias="startTimeline", max_length=200)
    invite_email: str | None = Field(default=None, alias="inviteEmail", max_length=254)
    behavior: list[str] = Field(default_factory=list, max_length=60)
    last_touch: AttributionIn | None = Field(default=None, alias="lastTouch")

    @field_validator("company", "full_name", "country_name", mode="before")
    @classmethod
    def _squash(cls, value: object) -> object:
        return " ".join(value.split()) if isinstance(value, str) else value

    @field_validator("full_name")
    @classmethod
    def _two_words(cls, value: str) -> str:
        if len(value.split()) < 2:
            raise ValueError("first and last name are required")
        return value

    @field_validator("phone")
    @classmethod
    def _phone(cls, value: str) -> str:
        value = re.sub(r"[\s\-()]", "", value)
        if value.startswith("00"):
            value = "+" + value[2:]
        if not PHONE_RE.match(value) or (not value.startswith("+") and value.startswith("0")):
            raise ValueError("phone must include the country code")
        return value

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        value = value.strip()
        if not EMAIL_RE.match(value):
            raise ValueError("invalid email")
        return value

    @field_validator("invite_email")
    @classmethod
    def _invite(cls, value: str | None) -> str | None:
        value = (value or "").strip()
        return value if value and EMAIL_RE.match(value) else None  # a bad invite never blocks the lead

    @field_validator("behavior", mode="before")
    @classmethod
    def _behavior(cls, value: object) -> object:
        from app.modules.sales.domain.segmentation import clean_behavior

        return clean_behavior(value) if isinstance(value, list) else []

    @field_validator("sector", "plan", "job_title", "challenge", "decision_partner", "start_timeline", mode="before")
    @classmethod
    def _squash_optional(cls, value: object) -> object:
        return " ".join(value.split()) or None if isinstance(value, str) else value

    @field_validator("website")
    @classmethod
    def _website(cls, value: str | None) -> str | None:
        if not value or not value.strip():
            return None
        value = value.strip()
        if not WEBSITE_RE.match(value):
            raise ValueError("invalid website")
        return value if re.match(r"^https?://", value, re.IGNORECASE) else f"https://{value}"

    @model_validator(mode="after")
    def _band(self) -> "LeadIntakeIn":
        band = EMPLOYEE_RANGE_BY_VALUE.get(self.employees)
        if band is None:
            raise ValueError("employees must be one of the listed ranges")
        if band.maximum is not None and self.sales_employees > band.maximum:
            raise ValueError("salesEmployees cannot exceed the company size")
        return self

    def to_domain(self) -> BookingLead:
        return BookingLead(
            company=self.company,
            full_name=self.full_name,
            phone=self.phone,
            email=self.email,
            employees_band=self.employees,
            sales_employees=self.sales_employees,
            country_code=self.country,
            country_name=self.country_name,
            website=self.website,
            source=self.source,
            attribution=(self.attribution or AttributionIn()).to_domain(),
        )


class VisitorIn(BaseModel):
    """A landing visitor who left an email (hero box) before booking: stage 1 «زائر معروف»."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    email: str = Field(max_length=254)
    source: str = Field(default="hero", pattern=r"^[a-z0-9_-]{2,30}$")
    attribution: AttributionIn | None = None
    last_touch: AttributionIn | None = Field(default=None, alias="lastTouch")
    behavior: list[str] = Field(default_factory=list, max_length=60)
    # source="page": a visitor we already know opened a topic page (/pricing, /paths, /how, /ai).
    page: str | None = Field(default=None, pattern=r"^/[a-z0-9/_-]{0,40}$")

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        value = value.strip()
        if not EMAIL_RE.match(value):
            raise ValueError("invalid email")
        return value

    @field_validator("behavior", mode="before")
    @classmethod
    def _behavior(cls, value: object) -> object:
        from app.modules.sales.domain.segmentation import clean_behavior

        return clean_behavior(value) if isinstance(value, list) else []


class LeadIntakeOut(BaseModel):
    lead_id: UUID | None
    status: Literal["accepted", "duplicate", "skipped"]


class WebhookAck(BaseModel):
    status: str


# ------------------------------------------------------------------ admin


class CrmLeadOut(BaseModel):
    lead_id: UUID
    source: str
    status: str
    stage: str | None
    company: str | None
    full_name: str | None
    email: str | None
    phone: str | None
    employees_band: str | None
    sales_employees: int | None
    country_code: str | None
    utm_source: str | None
    utm_medium: str | None
    utm_campaign: str | None
    bitrix_lead_id: int | None
    bitrix_deal_id: int | None
    assigned_user_id: int | None
    created_at: datetime
    updated_at: datetime
    # Derived from the booking answers (domain/segmentation.py).
    channel: str | None = None
    segments: list[str] = Field(default_factory=list)
    segment_tags: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _segment(cls, data: object) -> object:
        if isinstance(data, dict) and "payload_json" in data and "segment_tags" not in data:
            from app.modules.sales.domain.segmentation import lead_segment

            segment = lead_segment(data)
            data = {**data, "channel": segment.channel, "segments": segment.segments, "segment_tags": segment.tags()}
        return data


class CrmLeadPage(BaseModel):
    items: list[CrmLeadOut]
    total: int
    limit: int
    offset: int


class CrmExecutionOut(BaseModel):
    workflow_id: str
    kind: str
    stage: str | None
    bitrix_stage_id: str | None
    current_step: str | None
    status: str
    next_run_at: datetime | None
    started_at: datetime
    updated_at: datetime


class CrmStepOut(BaseModel):
    workflow_id: str
    step_key: str
    action: str
    status: str
    attempts: int
    provider_reference: str | None
    detail: str | None
    error: str | None
    created_at: datetime
    executed_at: datetime | None


class CrmLeadDetail(BaseModel):
    lead: CrmLeadOut
    executions: list[CrmExecutionOut]
    steps: list[CrmStepOut]


class StageMapOut(BaseModel):
    entity_type: str
    bitrix_stage_id: str
    category_id: int
    name: str | None
    semantics: str | None
    semantic_key: str | None
    sort_order: int


class StageKeyIn(BaseModel):
    semantic_key: str | None

    def validate_for(self, entity_type: str) -> str | None:
        if self.semantic_key is None:
            return None
        allowed = {s.value for s in (LeadStage if entity_type == "lead" else DealStage)}
        if self.semantic_key not in allowed:
            raise ValueError(f"semantic_key must be one of {sorted(allowed)}")
        return self.semantic_key


class WhatsAppTestIn(BaseModel):
    """Send one catalog message with sample values to a phone in CRM_TEST_RECIPIENTS."""

    phone: str = Field(min_length=8, max_length=32)
    message: str = Field(default="lead_welcome", max_length=60)
    values: dict[str, str] = Field(default_factory=dict)


class WhatsAppSubmitIn(BaseModel):
    """Submit catalog drafts to SendPulse/Meta. ``messages`` empty = every missing draft."""

    messages: list[str] = Field(default_factory=list)
    dry_run: bool = True


class WebinarCampaignIn(BaseModel):
    """Automation matrix row 20: invite tagged customers to a webinar."""

    campaign_id: str = Field(min_length=3, max_length=60, pattern=r"^[a-z0-9-]+$")
    title: str = Field(min_length=3, max_length=200)
    starts_at: datetime
    link: str = Field(min_length=8, max_length=500, pattern=r"^https://")
    lines: list[str] = Field(default_factory=list, max_length=6)
    link_label: str | None = Field(default=None, max_length=60)
    speaker_name: str | None = Field(default=None, max_length=120)
    speaker_title: str | None = Field(default=None, max_length=160)
    platform: str = Field(default="Zoom", max_length=60)
    audience_tag: str = Field(default="SA-Nurture", max_length=40)
    exclude_tags: list[str] = Field(default_factory=lambda: ["SA-Won"])
    dry_run: bool = True


class MarketingTemplateIn(BaseModel):
    """Copy of one marketing automation email (crm.marketing_templates), written by marketing.

    Placeholders in subject / heading / lines / button label: {name} {company} {invited_by} {meeting_at}."""

    model_config = ConfigDict(extra="forbid")

    subject: str = Field(min_length=2, max_length=200)
    heading: str | None = Field(default=None, max_length=200)
    lines: list[str] = Field(min_length=1, max_length=12)
    button_label: str | None = Field(default=None, max_length=80)
    button_url: str | None = Field(default=None, max_length=500, pattern=r"^https://")
    ready: bool = False

    @field_validator("lines")
    @classmethod
    def _lines(cls, value: list[str]) -> list[str]:
        cleaned = [line.strip() for line in value if line and line.strip()]
        if not cleaned or any(len(line) > 1500 for line in cleaned):
            raise ValueError("1-12 non-empty paragraphs of at most 1500 characters")
        return cleaned
