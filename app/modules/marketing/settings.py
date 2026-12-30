"""Marketing (segmentation, ActiveCampaign mirror, marketing automations) settings."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings


class MarketingSettings(BaseSettings):
    # SendPulse email mailing list (address book id) for the long nurture; empty = tag only.
    crm_sendpulse_nurture_book_id: int | None = None
    # JSON object of content links used by the nurture/onboarding emails, e.g.
    # {"articles": "...", "free_product": "...", "case_study": "...", "offer": "...",
    #  "getting_started": "...", "review": "..."}. A missing link drops that button.
    crm_content_links: str = "{}"
    # Third nurture email (webinar / customer story): {"subject", "heading", "lines": [...],
    # "link", "link_label"}; empty = that email is skipped.
    crm_nurture_email3: str = "{}"
    # YouTube videos linked from the journey emails, JSON {slot: url}. Slots: attended,
    # nobooking, noshow, attended_quiet, nurture. A missing slot drops the video block.
    crm_video_links: str = (
        '{"attended": "https://www.youtube.com/watch?v=QxRvjUsovvE&t=460s",'
        ' "nobooking": "https://www.youtube.com/watch?v=o8pMwoIt82A",'
        ' "noshow": "https://www.youtube.com/watch?v=1mBomXwOMOc",'
        ' "attended_quiet": "https://www.youtube.com/watch?v=tpxrEyDofRg"}'
    )
    # Our own request form: the button of marketing emails without a link of their own (the reader
    # never registered, so there is no rep to reply to yet).
    crm_landing_form_url: str = "https://business.sales.emasteryacademy.com/#booking"
    # HMAC secret for the unsubscribe links in marketing emails (>= 32 chars). Empty = marketing
    # emails go out without an unsubscribe link (non-production only; production refuses to send).
    crm_unsubscribe_secret: str | None = Field(default=None, validation_alias="CRM_UNSUBSCRIBE_SECRET")
    # Off = nothing is sent. On: journey leads and form submissions become AC contacts
    # carrying the base tags, src:<source> / form:<key> and every SA-* milestone tag.
    activecampaign_b2b_enabled: bool = False
    # Optional list id every B2B contact is subscribed to; empty = tags only.
    activecampaign_b2b_list_id: str | None = None
    # List for people who finish an assessment ("Sales Team Assessment - B2B"); kept apart from the list
    # above, whose automations are written for people who asked for a consultation. Empty = tags only.
    activecampaign_b2b_assessment_list_id: str | None = "14"
    # Tags every B2B contact gets on intake (comma list).
    activecampaign_b2b_base_tags: str = "B2B,B2B-Sales-Academy"
    # Event Tracking (custom events lead_created, demo_requested, ... deal_lost; see
    # crm/domain/marketing.py): account id (the site-tracking setAccount number) and the event
    # key from Settings -> Tracking -> Event Tracking. Either empty = evt:* tags only.
    activecampaign_b2b_account_id: str | None = None
    activecampaign_b2b_event_key: str | None = Field(default=None, validation_alias="ACTIVECAMPAIGN_B2B_EVENT_KEY")
    # Shared secret ActiveCampaign automations put in the webhook URL
    # (POST /api/v1/crm/webhooks/activecampaign/{signal}?token=...); empty = endpoint off.
    activecampaign_b2b_webhook_token: str | None = Field(
        default=None, validation_alias="ACTIVECAMPAIGN_B2B_WEBHOOK_TOKEN"
    )
    # Who sends B2B marketing emails (nurture series, legacy hesitant/lost re-contact):
    # "journeys" (default), "automations" (the backend marketing automations own them) or
    # "activecampaign" — switch only once the replacement series is live.
    crm_marketing_emails: str = "journeys"
    # Backend marketing automations (crm/domain/marketing_automations.py) replacing the
    # ActiveCampaign automation builder. Off by default; CRM_MARKETING_AUTOMATIONS lists the
    # automations to run ("all" or keys: hot,warm,exploring,dm_invite,dm_booked,committee,
    # pricing_return,onboarding,expansion,known_visitor), so they go live one at a time.
    crm_marketing_automations_enabled: bool = False
    crm_marketing_automations: str = ""
    # Custom flows from the dashboard builder (crm.flow_definitions); needs the automations switch above.
    crm_flows_enabled: bool = True
    # Segmentation (docs/segmntations.md; crm/domain/segmentation.py).
    # Off = intake sends only the base tags (no time:/plan:/role:/src: ... tags or segment fields),
    # first-contact deadlines stay at 2 business hours and hot leads are not escalated after 4.
    crm_segmentation_enabled: bool = True
    # Optional custom lead fields for the segment, JSON {"heat": "UF_CRM_…", "plan": …, "sector": …,
    # "role": …, "timeline": …, "decision_partner": …, "pain": …, "challenge": …, "channel": …,
    # "segment": …, "invite_email": …}. Without it the segment goes to COMMENTS + a timeline comment.
    crm_lead_segment_fields: str = ""
