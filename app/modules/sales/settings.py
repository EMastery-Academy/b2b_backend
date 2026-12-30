"""Sales (lead/deal journeys) settings. Names keep the CRM_* env keys of the B2C backend so the
cutover is a copy of the same environment values."""

from __future__ import annotations

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class SalesSettings(BaseSettings):
    # Off until Bitrix is configured: intake still stores leads, workflows don't start.
    crm_enabled: bool = False
    # Until the cutover (CRM_ENABLED off): the worker mirrors B2C's Sales Academy rows so the ops
    # dashboard shows live leads. CRM_B2C_MIRROR_URL = B2C's database on another server (read-only
    # login, mssql+aioodbc://…); it wins over CRM_B2C_MIRROR_DATABASE = a database on this server.
    # Both empty = no mirror.
    crm_b2c_mirror_url: str = ""
    crm_b2c_mirror_database: str = "mastery_b2c"
    crm_b2c_mirror_interval_seconds: int = 120
    # Shared secret the landing-page Pages Function sends as X-Intake-Key.
    crm_intake_key: str | None = Field(default=None, validation_alias="CRM_INTAKE_KEY")
    # Empty = the main database. Set it to move the `crm` schema to its own database.
    crm_database_url: str | None = None
    # Bitrix user ids that receive new leads, rotated (comma list). 14 = sales lead.
    crm_assignee_user_ids: str = "16"
    # Adopt Sales Academy leads born in Bitrix (form fallback). Off = only leads the backend created.
    crm_adopt_bitrix_leads: bool = True
    crm_manager_user_id: int | None = None
    # Which Bitrix deals get a journey. The CRM is shared with other campaigns, so by default only
    # deals converted from Sales Academy leads (None). A number follows that whole pipeline
    # (0 = Closing), whoever created the deal. Env: CRM_DEAL_CATEGORY_ID=none | <id>.
    crm_deal_category_id: int | None = None
    # Lead statuses that mean "meeting missed" (the rest of meeting_reschedule = postponed).
    crm_lead_missed_status_ids: str = "UC_JJYS0W"
    # "No answer" ladder (domain/no_answer.py). The rep moves an unanswered lead to No Answer 1;
    # the journey sends the «حاولنا نتواصل معك» WhatsApp on every No Answer status, moves No Answer 1
    # to No Answer 2 after CRM_NO_ANSWER_ADVANCE_HOURS and No Answer 2/3 to the nurture status
    # («متردد / Nurturing») after CRM_NO_ANSWER_NURTURE_DAYS. Ordered status ids, comma list.
    # On by default; set CRM_NO_ANSWER_ENABLED=false as a kill switch.
    crm_no_answer_enabled: bool = True
    # Comma = rung (No Answer 1, 2, 3); "|" = other statuses that start the same rung
    # (e.g. "UC_G24FQL|UC_NOANS1,UC_NOANS2,UC_NOANS3"). The first id is where the backend moves leads.
    crm_lead_no_answer_status_ids: str = "UC_NOANS1,UC_NOANS2,UC_NOANS3"
    crm_lead_nurture_status_id: str = "UC_NURTURE"
    crm_no_answer_advance_hours: float = Field(default=24.0, gt=0)
    crm_no_answer_nurture_days: float = Field(default=7.0, gt=0)
    # Lead/deal custom field with the online-meeting link (Zoom/Meet); empty = generic text.
    crm_meeting_link_field: str | None = None
    # The same link on deals, where the portal has a field of its own. Empty = crm_meeting_link_field.
    crm_deal_meeting_link_field: str | None = "UF_CRM_69DD1D3469819"
    # When that field is empty: the rep's own meeting room, then one team room. JSON
    # {"<CRM user id>": "https://meet.google.com/..."}; https links only.
    crm_rep_meeting_links: str = ""
    crm_default_meeting_link: str | None = None
    # Deal custom fields (UF_CRM_*): meeting date-time, proposal link, loss reason.
    crm_meeting_field: str | None = None
    # Lead custom field holding the booked discovery meeting (UF_CRM_*, datetime).
    crm_lead_meeting_field: str | None = None
    # Booking-form extras on the lead (portal list/text fields): employees band label, the band's
    # list value and the country's list value (enum ids in domain/models.py). Empty = not sent.
    crm_lead_band_field: str | None = "UF_CRM_1763654826992"
    crm_lead_band_enum_field: str | None = "UF_CRM_1762884821"
    crm_lead_country_enum_field: str | None = "UF_CRM_1762887230142"
    crm_proposal_url_field: str | None = None
    crm_loss_reason_field: str | None = None
    crm_reconcile_interval_seconds: int = Field(default=300, ge=30)
    # Re-read every open lead from Bitrix this often (catches deletes/edits whose webhook was lost). 0 = off.
    crm_lead_sweep_minutes: int = Field(default=60, ge=0)
    crm_webhook_max_payload_bytes: int = Field(default=65536, gt=0)
    # "live" = Bitrix REST; "simulate" = the in-DB Bitrix simulator (crm.sim_records), used
    # while the portal's REST is unavailable. Refused in production.
    crm_bitrix_mode: str = "live"
    # Customer messages exactly per the Sales Academy automation matrix (automations.txt);
    # false = also the older extras (follow-ups, warm-up, hesitant funnel, review request…).
    crm_matrix_only: bool = True
    # The journeys staff edit in the visual builder (domain/journey_flows.py). Kill switch: false = the
    # fixed sequences, for customers who start after the change.
    crm_journey_flows_enabled: bool = True
    crm_meeting_duration_minutes: int = Field(default=30, ge=5)
    # CRM user who hosts a meeting when the lead's rep has no connected Google account (16 = Hossam Anwar).
    crm_meeting_fallback_host_id: int | None = 16
    # Non-production only: divide every journey delay by this (60 => 1 hour becomes 1 minute).
    crm_time_scale: float = Field(default=1.0, ge=1.0)
    # Bitrix field (lead and deal, string/multiple) that receives the SA-* tags; empty = skip.
    crm_tags_field: str | None = "UF_CRM_SA_TAGS"
    # Landing-page forms posting to POST /api/v1/crm/forms/{form_key} (Framer webhooks).
    # JSON overrides/additions to domain/forms.py DEFAULT_FORMS: {"key": {"title", "notify": [...],
    # "fallback": [...], "forward_url"}}. Secrets (Framer webhook secret, >= 32 chars) separately.
    crm_forms: str = "{}"
    crm_form_secrets: str = Field(default="{}", validation_alias="CRM_FORM_SECRETS")
    crm_form_max_payload_bytes: int = Field(default=32768, gt=0)
    # Deal field (URL) with the customer's logo, shown next to ours in the "welcome partner" email.
    crm_partner_logo_field: str | None = None
    # Lead + deal checkbox the rep ticks when the customer answered by email or phone: every
    # hesitant-customer sequence stops (created by POST /admin/crm/setup/ensure). Empty = off.
    crm_replied_field: str | None = "UF_CRM_SA_REPLIED"
    # Bitrix user ids that take «ريادة» (100+) leads (S05), rotated; empty = the normal rotation.
    crm_senior_user_ids: str = ""
    # Personalized company pages on the B2B landing (sales/application/company_pages.py): the price
    # offer /{slug}/{hash} when a deal enters CRM_OFFER_PAGE_STAGES and the onboarding page
    # /{slug}/{hash}/onboarding on CRM_ONBOARDING_PAGE_STAGES (raw CRM stage ids, comma list).
    # On by default (needs CRM_ENABLED too); set false as a kill switch.
    crm_company_pages_enabled: bool = True
    crm_company_pages_base_url: str = "https://business.sales.emasteryacademy.com"
    crm_offer_page_stages: str = "PREPAYMENT_INVOICE,UC_1S3V5Q"
    crm_onboarding_page_stages: str = "WON"
    # Offer pricing JSON (domain/offer_pricing.DEFAULT_RULES): unit_price, vat_pct, tiers, years ...
    crm_offer_rules: str = ""
    crm_offer_valid_business_days: int = Field(default=5, ge=1)
    # Deal fields the rep fills (created by POST /admin/crm/setup/ensure) and the link fields we write.
    crm_offer_users_field: str | None = "UF_CRM_SA_OFFER_USERS"
    crm_offer_years_field: str | None = "UF_CRM_SA_OFFER_YEARS"
    crm_offer_discount_field: str | None = "UF_CRM_SA_OFFER_DISCOUNT"
    crm_offer_url_field: str | None = "UF_CRM_SA_OFFER_URL"
    crm_onboarding_url_field: str | None = "UF_CRM_SA_ONBOARDING_URL"
    # Company needs-analysis pages /{slug}/{hash}/needs («نموذج تحليل الاحتياج», made from the
    # dashboard; sales/application/needs_pages.py). On by default (needs the company pages on
    # too); set false as a kill switch. The link goes into this deal field; submitted answers are
    # emailed to the rep, to CRM_NEEDS_NOTIFY_EMAIL (empty = CRM_EMAIL_CONTACT) and always to the
    # manager, CRM_NEEDS_MANAGER_EMAIL (several: comma-separated; empty = no manager copy). The
    # team's email opens the page's analytics in the dashboard (CRM_DASHBOARD_BASE_URL).
    crm_needs_pages_enabled: bool = True
    crm_needs_pages_base_url: str = "https://business.emasteryacademy.com"  # b2b_sites/business
    crm_needs_url_field: str | None = "UF_CRM_SA_NEEDS_URL"
    crm_needs_notify_email: str | None = None
    crm_needs_manager_email: str | None = "hossam.anwar@emasteryacademy.com"
    # Assessments (public quizzes on the Sales Academy site, sales/application/assessments.py). On by
    # default; set false as a kill switch. The result link in emails is {base}/assessments/{slug}/r/{token}.
    crm_assessments_enabled: bool = True
    crm_assessments_base_url: str = "https://business.sales.emasteryacademy.com"
    crm_dashboard_base_url: str = "https://mastery-b2b-admin.pages.dev"
    # Public base URL of this API (signed click redirects /crm/r, unsubscribe links).
    api_public_base_url: str = "http://localhost:8000"
    # One-off email campaigns to a lead segment (POST /admin/crm/campaigns/email, AI emails.send_to_segment).
    # On by default; set false as a kill switch. A campaign sends at most CRM_CAMPAIGN_DAILY_CAP emails per
    # KSA day (the rest waits for the next day), CRM_CAMPAIGN_BATCH_SIZE at a time with a pause between batches.
    crm_email_campaigns_enabled: bool = True
    crm_campaign_daily_cap: int = Field(default=500, ge=1, le=50000)
    crm_campaign_batch_size: int = Field(default=10, ge=1, le=100)
    crm_campaign_batch_pause_seconds: float = Field(default=20.0, ge=0)

    @field_validator("crm_deal_category_id", mode="before")
    @classmethod
    def _none_words(cls, value):
        if isinstance(value, str) and value.strip().lower() in {"", "none", "null"}:
            return None
        return value
