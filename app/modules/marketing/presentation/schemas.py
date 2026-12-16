"""Marketing request/response models."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.booking_links import BLOCKED_MESSAGE, contains_booking_link
from app.core.email_address import clean_email


class VisitorAttributionIn(BaseModel):
    """First/last touch from the landing page (read by domain/segmentation.py)."""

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
    utm_id: str | None = Field(default=None, max_length=200)
    gbraid: str | None = Field(default=None, max_length=300)
    wbraid: str | None = Field(default=None, max_length=300)
    msclkid: str | None = Field(default=None, max_length=300)
    ttclid: str | None = Field(default=None, max_length=300)
    li_fat_id: str | None = Field(default=None, max_length=300)
    sccid: str | None = Field(default=None, max_length=300)
    captured_at: str | None = Field(default=None, max_length=40)


class VisitorIn(BaseModel):
    """A landing visitor who left an email (hero box) before booking: stage 1 «زائر معروف»."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    email: str = Field(max_length=254)
    source: str = Field(default="hero", pattern=r"^[a-z0-9_-]{2,30}$")
    attribution: VisitorAttributionIn | None = None
    last_touch: VisitorAttributionIn | None = Field(default=None, alias="lastTouch")
    behavior: list[str] = Field(default_factory=list, max_length=60)
    # source="page": a visitor we already know opened a topic page (/pricing, /paths, /how, /ai).
    page: str | None = Field(default=None, pattern=r"^/[a-z0-9/_-]{0,40}$")

    @field_validator("email")
    @classmethod
    def _email(cls, value: str) -> str:
        cleaned = clean_email(value)
        if cleaned is None:
            raise ValueError("invalid email")
        return cleaned

    @field_validator("behavior", mode="before")
    @classmethod
    def _behavior(cls, value: object) -> object:
        from app.modules.marketing.domain.segmentation import clean_behavior

        return clean_behavior(value) if isinstance(value, list) else []


class WebhookAck(BaseModel):
    status: str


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

    @model_validator(mode="after")
    def _no_booking_page(self) -> "MarketingTemplateIn":
        if contains_booking_link([self.subject, self.heading, self.lines, self.button_label, self.button_url]):
            raise ValueError(BLOCKED_MESSAGE)
        return self

    @field_validator("lines")
    @classmethod
    def _lines(cls, value: list[str]) -> list[str]:
        cleaned = [line.strip() for line in value if line and line.strip()]
        if not cleaned or any(len(line) > 1500 for line in cleaned):
            raise ValueError("1-12 non-empty paragraphs of at most 1500 characters")
        return cleaned
