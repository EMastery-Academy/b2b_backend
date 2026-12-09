"""Lead segmentation (docs/segmntations.md): channel, pains, segments, tags, Bitrix brief, AC sync."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from tests.unit.marketing import bridge
from tests.unit.sales.crm_fakes import crm_record, lead_fields, user as crm_user
from app.core.config import get_settings
from app.modules.marketing.application.visitors import KnownVisitorService
from app.modules.marketing.domain.events import CONTACT_FIELDS, MarketingEvent
from app.modules.sales.domain.signals import SALES_SIGNALS
from app.modules.sales.domain.models import Attribution, BookingLead
from app.modules.marketing.domain.segmentation import (
    classify_channel,
    classify_pains,
    email_type,
    lead_segment,
    visitor_segment,
    with_utm,
)
from app.modules.marketing.presentation import router as crm_router
from app.modules.sales.presentation.schemas import CrmLeadOut, LeadIntakeIn
from app.modules.sales.workflows import activities

pytestmark = pytest.mark.anyio

# What demo1 sends: option labels, not values.
PAYLOAD = {
    "company": "النخبة",
    "fullName": "سارة المطيري",
    "email": "sara@elite.sa",
    "country": "SA",
    "salesEmployees": 100,
    "sector": "العقار",
    "plan": "باقة ريادة (100 موظف فأكثر)",
    "jobTitle": "مدير عام",
    "challenge": "الفريق يعتمد على الخصم لإغلاق الصفقات، والموظف الجديد يحتاج شهورًا",
    "decisionPartner": "مدير المبيعات",
    "startTimeline": "خلال شهر",
    "inviteEmail": "ceo@elite.sa",
    "behavior": ["pricing_click_lead", "faq_qiwa", "BAD CODE"],
    "attribution": {"utm_source": "facebook", "utm_medium": "paid_social", "utm_campaign": "sa_dec", "fbclid": "x"},
    "lastTouch": {"utm_source": "newsletter", "utm_medium": "email"},
}


def _row(payload=PAYLOAD, **extra):
    return {
        "lead_id": "L1",
        "company": "النخبة",
        "full_name": "سارة المطيري",
        "email": "sara@elite.sa",
        "country_code": "SA",
        "sales_employees": 100,
        "source": "booking_form",
        "payload_json": json.dumps(payload, ensure_ascii=False) if payload is not None else None,
        **extra,
    }


# ------------------------------------------------------------------ dimensions


@pytest.mark.parametrize(
    ("attribution", "channel"),
    [
        ({"fbclid": "abc"}, "meta_ads"),
        ({"utm_source": "instagram", "utm_medium": "cpc"}, "meta_ads"),
        ({"utm_source": "instagram", "utm_medium": "social"}, "social"),
        ({"gclid": "g"}, "google_ads"),
        ({"utm_source": "google", "utm_medium": "cpc"}, "google_ads"),
        ({"utm_source": "google", "utm_medium": "organic"}, "organic"),
        ({"ttclid": "t"}, "tiktok_ads"),
        ({"sccid": "s"}, "snap_ads"),
        ({"li_fat_id": "l"}, "linkedin_ads"),
        ({"utm_source": "linkedin", "utm_medium": "social"}, "social"),
        ({"utm_source": "digital_partner", "utm_medium": "cpc"}, "paid_other"),  # "ig" inside a word
        ({"utm_source": "activecampaign", "utm_medium": "email"}, "email"),
        ({"utm_source": "whatsapp"}, "whatsapp"),
        ({"utm_source": "partner_x"}, "campaign"),
        ({"utm_source": "emasteryacademy", "utm_medium": "website"}, "website"),
        ({"utm_source": "meta", "utm_medium": "paid_social"}, "meta_ads"),
        ({"utm_source": "whatsapp", "utm_medium": "message"}, "whatsapp"),
        ({"referrer": "https://www.google.com/"}, "organic"),
        ({"referrer": "https://l.facebook.com/l.php"}, "social"),
        ({"referrer": "https://www.emasteryacademy.com/b2b"}, "website"),
        ({"referrer": "https://blog.example.org/post"}, "referral"),
        ({}, "direct"),
    ],
)
def test_channel_classification(attribution, channel) -> None:
    assert classify_channel(attribution) == channel


def test_pains_match_normalised_arabic() -> None:
    assert classify_pains("الخُصومات هي أداة الإغلاق، والتأهيل للموظفين الجدد بطيء") == ["price_discount", "onboarding"]
    assert classify_pains("شكاوى العملاء تتكرر") == ["complaints"]
    assert classify_pains("") == []


def test_email_type() -> None:
    assert email_type("a@gmail.com") == "personal"
    assert email_type("a@elite.sa") == "work"
    assert email_type("nope") is None


# ------------------------------------------------------------------ the segment


def test_full_booking_segment() -> None:
    seg = lead_segment(_row())
    assert (seg.heat, seg.plan, seg.role, seg.sector, seg.decision_partner) == (
        "hot", "lead", "general-manager", "real_estate", "sales-manager"
    )
    assert seg.pains == ("price_discount", "onboarding")
    assert seg.channel == "meta_ads" and seg.last_channel == "email"
    assert seg.behavior == ("pricing_click_lead", "faq_qiwa")
    assert seg.segments == ["S01", "S05"]
    assert seg.mql and not seg.committee_missing
    tags = seg.tags()
    for tag in (
        "stage:lead", "stage:mql", "time:month", "plan:lead", "role:gm", "sector:real_estate",
        "pain:price_discount", "pain:onboarding", "src:meta_ads", "geo:sa", "committee:invited_dm",
        "beh:pricing_click_lead", "beh:faq_qiwa",
    ):
        assert tag in tags
    fields = seg.fields()
    assert fields["B2B_HEAT"] == "hot" and fields["B2B_PLAN"] == "lead" and fields["B2B_SECTOR"] == "العقار"
    assert fields["B2B_CHANNEL"] == "meta_ads" and fields["B2B_UTM_CAMPAIGN"] == "sa_dec"
    assert fields["B2B_SEGMENT"] == "S01,S05"
    assert {f.perstag for f in CONTACT_FIELDS} >= set(fields)  # every value has a field to land in
    assert seg.first_contact_hours == 1 and seg.hot_escalation_hours == 4
    assert "S01 · S05" in seg.brief_text()


def test_committee_personal_email_abroad_and_other_sector() -> None:
    payload = {
        **PAYLOAD,
        "jobTitle": "موارد بشرية",
        "decisionPartner": "",
        "inviteEmail": "",
        "startTimeline": "خلال 3 أشهر",
        "plan": "باقة نمو (50 – 99 موظفاً)",
        "sector": "الطيران",
        "attribution": {},
    }
    seg = lead_segment(_row(payload, email="hr@gmail.com", country_code="AE"))
    assert seg.segments == ["S03", "S06", "S11", "S12", "S13"]
    assert seg.sector == "other" and seg.sector_label == "الطيران"
    assert {"committee:missing_dm", "email:personal", "geo:gcc", "sector:other", "src:direct"} <= set(seg.tags())
    assert "stage:mql" not in seg.tags()
    assert seg.first_contact_hours == 16 and seg.hot_escalation_hours is None


def test_lead_born_in_bitrix_has_unknown_channel() -> None:
    seg = lead_segment(_row(None, source="bitrix"))
    assert seg.channel == "unknown" and not any(t.startswith("src:") for t in seg.tags())
    assert "B2B_CHANNEL" not in seg.fields()
    assert seg.first_contact_hours == 2  # no answers: the old SLA


def test_older_payload_infers_plan_from_team_size() -> None:
    seg = lead_segment(_row({"salesEmployees": 60, "email": "a@b.co"}, sales_employees=60))
    assert seg.plan == "growth" and seg.heat is None


def test_with_utm_only_tags_our_links_once() -> None:
    url = with_utm("https://business.sales.emasteryacademy.com/#booking", source="crm_journey", medium="email", campaign="lead_welcome")
    assert url == (
        "https://business.sales.emasteryacademy.com/?utm_source=crm_journey&utm_medium=email"
        "&utm_campaign=lead_welcome#booking"
    )
    assert with_utm(url, source="x", medium="y", campaign=None) == url
    assert with_utm("https://calendly.com/x", source="x", medium="y", campaign=None) == "https://calendly.com/x"


# ------------------------------------------------------------------ intake contract + Bitrix


def test_intake_schema_keeps_answers_in_payload() -> None:
    body = LeadIntakeIn.model_validate(
        {
            "company": "النخبة", "fullName": "سارة المطيري", "phone": "+966551234567", "email": "sara@elite.sa",
            "employees": "101-500", "salesEmployees": 100, "country": "SA", "countryName": "Saudi Arabia",
            **{k: PAYLOAD[k] for k in ("sector", "plan", "jobTitle", "challenge", "startTimeline", "behavior", "lastTouch")},
            "inviteEmail": "not-an-email",
            "attribution": {"utm_source": "tiktok", "ttclid": "T1"},
        }
    )
    dumped = body.model_dump(mode="json", by_alias=True, exclude={"hp"})
    assert dumped["startTimeline"] == "خلال شهر" and dumped["inviteEmail"] is None
    assert dumped["behavior"] == ["pricing_click_lead", "faq_qiwa"]
    assert dumped["attribution"]["ttclid"] == "T1"
    assert lead_segment(_row(dumped)).channel == "tiktok_ads"


def test_bitrix_lead_fields_carry_the_brief() -> None:
    lead = BookingLead(
        company="النخبة", full_name="سارة المطيري", phone="+966551234567", email="sara@elite.sa",
        employees_band="101-500", sales_employees=100, country_code="SA", country_name="Saudi Arabia",
        attribution=Attribution(utm_source="facebook"),
    )
    fields = lead_fields(
        lead, origin_id="L1", assigned_user_id=14, segment=lead_segment(_row()),
        segment_fields={"heat": "UF_CRM_HEAT", "segment": "UF_CRM_SEG"},
    )
    assert fields["POST"] == "مدير عام"
    assert "ملخص التقسيم" in fields["COMMENTS"] and "باقة ريادة" in fields["COMMENTS"]
    assert fields["UF_CRM_HEAT"] == "hot" and fields["UF_CRM_SEG"] == "S01,S05"
    plain = lead_fields(lead, origin_id="L1", assigned_user_id=14)
    assert "POST" not in plain and "ملخص" not in plain["COMMENTS"]


def test_admin_lead_out_shows_segment() -> None:
    from datetime import datetime, timezone
    from uuid import uuid4

    now = datetime.now(timezone.utc)
    row = {
        **_row(), "lead_id": uuid4(), "status": "running", "stage": "new", "phone": None, "employees_band": None,
        "utm_source": None, "utm_medium": None, "utm_campaign": None, "bitrix_lead_id": None,
        "bitrix_deal_id": None, "assigned_user_id": None, "created_at": now, "updated_at": now,
    }
    out = CrmLeadOut(**row)
    assert out.channel == "meta_ads" and out.segments == ["S01", "S05"] and "time:month" in out.segment_tags


def test_pricing_return_signal_exists() -> None:
    assert SALES_SIGNALS["pricing_return"].due_hours == 2


# ------------------------------------------------------------------ ActiveCampaign sync


class _Repo:
    """The sales tag store (activities) and the marketing contact store (visitors)."""

    def __init__(self, session=None, lead=None) -> None:
        self._lead = lead

    async def add_tag(self, **_) -> bool:
        return True

    async def get_marketing_contact(self, key):
        return {"lead_id": self._lead["lead_id"], "tags": []} if self._lead else None


def _settings(**overrides) -> SimpleNamespace:
    values = dict(
        activecampaign_b2b_enabled=True, activecampaign_b2b_url="https://acct.api-us1.com",
        activecampaign_b2b_key="k", activecampaign_b2b_list_id="3",
        activecampaign_b2b_base_tags="B2B,B2B-Sales-Academy", activecampaign_b2b_account_id=None,
        activecampaign_b2b_event_key=None, crm_marketing_emails="journeys", crm_tags_field=None,
        crm_whatsapp_enabled=False, environment="development",
        crm_test_recipients="sara@elite.sa,ceo@elite.sa,v@elite.sa", crm_sendpulse_nurture_book_id=None,
        crm_loss_reason_field=None, crm_users="{}", crm_lead_meeting_field="UF_MEETING",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class _Calls(list):
    """ActiveCampaign calls; ``tag(target, settings, tag)`` runs the tag step + the mirror."""


@pytest.fixture
def calls(monkeypatch, outbox):
    @asynccontextmanager
    async def session():
        yield None

    recorded = _Calls()

    async def fake_sync(settings, **kwargs):
        recorded.append(kwargs)
        return "contact:77"

    async def fake_user(user_id):
        return crm_user("Ebrahim") if user_id else None

    monkeypatch.setattr(activities, "crm_session", session)
    monkeypatch.setattr(activities, "CrmRepository", _Repo)
    monkeypatch.setattr(activities, "_user", fake_user)
    flush = bridge.install(monkeypatch, outbox, fake_sync)

    async def tag(target, settings, tag_name):
        await activities._apply_tag(None, {"lead_id": "L1"}, target, settings, {"tag": tag_name})
        await flush(settings)

    recorded.tag = tag
    return recorded


def _target(record=None) -> activities._Target:
    return activities._Target(
        entity="lead", bitrix_id=3472, record=crm_record("lead", record or {}, _settings()), lead_row=_row(),
        customer_email="sara@elite.sa", customer_phone="0551234567", customer_name="سارة", company="النخبة",
        assigned_user_id=14,
    )


async def test_intake_sends_segment_tags_fields_and_invites_the_decision_maker(calls) -> None:
    await calls.tag(_target(), _settings(), "SA-Registered")
    lead, invitee = calls
    assert lead["tags"][:3] == ["B2B", "B2B-Sales-Academy", "form:booking"]
    assert {"time:month", "plan:lead", "role:gm", "src:meta_ads", "stage:mql", "evt:lead_created"} <= set(lead["tags"])
    assert lead["tags"].count("stage:lead") == 1
    assert lead["fields"]["B2B_HEAT"] == "hot" and lead["fields"]["B2B_STAGE"] == "lead_created"
    assert json.loads(lead["event_data"])["segment"] == "S01,S05"
    assert invitee["email"] == "ceo@elite.sa" and "invite:dm" in invitee["tags"] and "evt:dm_invited" in invitee["tags"]
    assert invitee["fields"]["B2B_INVITED_BY"] == "سارة المطيري" and invitee["subscribe"] is True


async def test_booking_sends_meeting_time_to_lead_and_invitee(calls) -> None:
    target = _target(record={"UF_MEETING": "2026-12-10T10:00:00+03:00"})
    await calls.tag(target, _settings(), "SA-Booked")
    lead, invitee = calls
    assert lead["fields"]["B2B_MEETING_AT"] == invitee["fields"]["B2B_MEETING_AT"]
    assert "2026-12-10" in lead["fields"]["B2B_MEETING_AT"]
    assert "stage:sql" in lead["tags"] and "evt:dm_meeting_booked" in invitee["tags"]


async def test_invitee_outside_test_recipients_is_not_contacted(calls) -> None:
    await calls.tag(_target(), _settings(crm_test_recipients="sara@elite.sa"), "SA-Registered")
    assert [c["email"] for c in calls] == ["sara@elite.sa"]


async def test_segmentation_switch_off_keeps_the_old_intake_tags(calls) -> None:
    await calls.tag(_target(), _settings(crm_segmentation_enabled=False), "SA-Registered")
    assert calls[0]["tags"] == ["B2B", "B2B-Sales-Academy", "form:booking", "SA-Registered", "stage:lead", "evt:lead_created"]


# ------------------------------------------------------------------ known visitors


async def test_new_visitor_becomes_known_contact() -> None:
    recorded = []

    async def sync(settings, **kwargs):
        recorded.append(kwargs)

    payload = {"email": "v@elite.sa", "source": "hero", "attribution": {"gclid": "g"}, "behavior": ["video_watched"]}
    outcome = await KnownVisitorService(_Repo(), _settings(), sync=sync).handle(payload)
    assert outcome == "visitor_synced"
    call = recorded[0]
    assert {"stage:known", "form:hero", "src:google_ads", "beh:video_watched", "evt:visitor_known"} <= set(call["tags"])
    assert call["subscribe"] is True and call["event"] == MarketingEvent.VISITOR_KNOWN.value
    assert call["fields"]["B2B_CHANNEL"] == "google_ads" and "B2B_STAGE" not in call["fields"]


async def test_known_lead_visitor_only_gets_behaviour() -> None:
    recorded = []

    async def sync(settings, **kwargs):
        recorded.append(kwargs)

    service = KnownVisitorService(_Repo(lead={"lead_id": "L1"}), _settings(), sync=sync)
    assert await service.handle({"email": "v@elite.sa", "behavior": ["faq_risk"]}) == "known_lead_behavior"
    assert recorded == [{"email": "v@elite.sa", "tags": ["beh:faq_risk"]}]
    assert await service.handle({"email": "v@elite.sa"}) == "known_lead"
    assert await KnownVisitorService(_Repo(), _settings(), sync=sync).handle({"email": "x@other.sa"}) == "skipped"


def test_visitor_segment() -> None:
    seg = visitor_segment({"email": "a@gmail.com", "attribution": {"utm_source": "google", "utm_medium": "cpc"}})
    assert seg.channel == "google_ads" and seg.email_kind == "personal"


async def test_visitor_endpoint_requires_the_intake_key(monkeypatch) -> None:
    seen = []

    async def fake(payload, settings):
        seen.append(payload["email"])

    monkeypatch.setattr(crm_router, "_handle_visitor", fake)
    settings = SimpleNamespace(crm_intake_key="k" * 32, crm_enabled=True, activecampaign_b2b_enabled=True)
    app = FastAPI()
    app.include_router(crm_router.router)
    app.dependency_overrides[get_settings] = lambda: settings
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        body = {"email": "v@elite.sa", "behavior": ["video_watched"]}
        assert (await http.post("/crm/visitors", json=body)).status_code == 401
        assert (await http.post("/crm/visitors", json={"email": "bad"}, headers={"X-Intake-Key": "k" * 32})).status_code == 422
        ok = await http.post("/crm/visitors", json=body, headers={"X-Intake-Key": "k" * 32})
        assert ok.status_code == 202 and ok.json() == {"status": "accepted"}
    assert seen == ["v@elite.sa"]
