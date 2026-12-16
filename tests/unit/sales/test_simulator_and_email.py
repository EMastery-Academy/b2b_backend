"""Bitrix simulator shapes, SendPulse SMTP email and the SA-* tag action."""

import base64
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from tests.unit.sales.crm_fakes import bitrix, crm_record, lead_fields
from app.modules.sales.domain.models import (
    BookingLead,
    LeadStage,
    first_value,
    resolve_lead_stage,
)
from app.modules.integrations.infrastructure.bitrix.simulator import MemorySimStore, SimulatedBitrixAdapter
from app.modules.integrations.infrastructure.sendpulse.client import (
    SendPulseClient,
    SendPulseEndpointNotAllowed,
    SendPulseError,
)
from app.modules.sales.workflows import activities

pytestmark = pytest.mark.anyio

LEAD = BookingLead(
    company="TEST النخبة", full_name="سارة أحمد", phone="01023154225", email="sara@elite.sa",
    employees_band="11-50", sales_employees=6, country_code="SA", country_name="Saudi Arabia",
)


# ------------------------------------------------------------------ simulator


async def test_simulated_lead_has_the_bitrix_rest_shape() -> None:
    sim = SimulatedBitrixAdapter(MemorySimStore())
    lead_id = await sim.add_lead(lead_fields(LEAD, origin_id="uuid-1", assigned_user_id=14))
    record = await sim.get_lead(lead_id)

    assert lead_id >= 9_000_000 and record["ID"] == str(lead_id)
    assert record["STATUS_ID"] == "NEW" and record["STATUS_SEMANTIC_ID"] == "P"
    assert record["ASSIGNED_BY_ID"] == "14" and record["ORIGINATOR_ID"] == "mastery-backend"
    assert record["EMAIL"][0] == {"ID": "1", "VALUE_TYPE": "WORK", "VALUE": "sara@elite.sa", "TYPE_ID": "EMAIL"}
    assert first_value(record, "PHONE") == "01023154225"
    assert record["DATE_MODIFY"].endswith("+03:00")
    assert await sim.find_lead_by_origin("uuid-1") == lead_id


async def test_status_changes_set_semantics_and_resolve_like_the_portal() -> None:
    sim = SimulatedBitrixAdapter(MemorySimStore())
    lead_id = await sim.add_lead(lead_fields(LEAD, origin_id="uuid-2", assigned_user_id=14))
    await sim.update_lead(lead_id, {"STATUS_ID": "JUNK"})
    record = await sim.get_lead(lead_id)
    assert record["STATUS_SEMANTIC_ID"] == "F"
    mapping = {"UC_MEETDONE": "attended", "UC_JJYS0W": "meeting_reschedule"}
    assert resolve_lead_stage("UC_MEETDONE", mapping) == LeadStage.ATTENDED


async def test_conversion_creates_contact_and_deal_like_the_ui() -> None:
    sim = SimulatedBitrixAdapter(MemorySimStore())
    lead_id = await sim.add_lead(lead_fields(LEAD, origin_id="uuid-3", assigned_user_id=14))
    deal_id = await sim.convert_lead(lead_id)

    deal = await sim.get_deal(deal_id)
    assert deal["LEAD_ID"] == str(lead_id) and deal["CATEGORY_ID"] == "0" and deal["STAGE_ID"] == "NEW"
    contact = await sim.get_contact(int(deal["CONTACT_ID"]))
    assert first_value(contact, "EMAIL") == "sara@elite.sa"
    assert (await sim.get_lead(lead_id))["STATUS_ID"] == "CONVERTED"
    assert [row["ID"] for row in await sim.deals_for_lead(lead_id)] == [str(deal_id)]
    assert await sim.convert_lead(lead_id) == deal_id  # idempotent

    await sim.update_deal(deal_id, {"STAGE_ID": "WON"})
    won = await sim.get_deal(deal_id)
    assert won["STAGE_SEMANTIC_ID"] == "S" and won["CLOSED"] == "Y"


async def test_simulator_logs_calls_and_supports_duplicates_and_polling() -> None:
    store = MemorySimStore()
    sim = SimulatedBitrixAdapter(store)
    first = await sim.add_lead(lead_fields(LEAD, origin_id="a", assigned_user_id=14))
    await sim.add_lead(lead_fields(LEAD, origin_id="b", assigned_user_id=14))
    dupes = await sim.find_duplicates(emails=["SARA@elite.sa"], phones=[])
    assert len(dupes["LEAD"]) == 2
    assert [r["ID"] for r in await sim.modified_since("lead", None)][0] == str(first)
    statuses = {r["STATUS_ID"] for r in await sim.list_statuses("STATUS")}
    assert {"UC_MEETDONE", "UC_JJYS0W", "CONVERTED"} <= statuses
    assert any(call["method"] == "crm.lead.add" for call in store.call_log)


# ------------------------------------------------------------------ SendPulse SMTP


def _client(handler) -> SendPulseClient:
    return SendPulseClient(
        "sp_apikey_test", bot_id="bot1", transport=httpx.MockTransport(handler), requests_per_second=1000
    )


async def test_email_goes_to_smtp_with_base64_html_and_reply_to() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"result": True, "id": "pzkic9"})

    ref = await _client(handler).send_email(
        to_email="sara@elite.sa", to_name="سارة", from_email="sales@emasteryacademy.com", from_name="ماستري",
        subject="وصلنا طلبكم", html="<p>مرحبا</p>", text="مرحبا", reply_to="ebrahim@emasteryacademy.com",
    )
    assert ref == "pzkic9"
    body = json.loads(seen[0].content)["email"]
    assert seen[0].url.path == "/smtp/emails"
    assert base64.b64decode(body["html"]).decode() == "<p>مرحبا</p>"
    assert body["to"] == [{"name": "سارة", "email": "sara@elite.sa"}]
    assert body["reply_to"]["email"] == "ebrahim@emasteryacademy.com"


async def test_email_send_is_never_retried() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(503, json={"message": "busy"})

    with pytest.raises(SendPulseError):
        await _client(handler).send_email(
            to_email="a@b.c", to_name=None, from_email="s@x.y", from_name=None, subject="s", html="h", text="t"
        )
    assert len(calls) == 1


async def test_smtp_allowlist_stays_narrow() -> None:
    client = _client(lambda request: httpx.Response(200, json={}))
    with pytest.raises(SendPulseEndpointNotAllowed):
        await client.request("POST", "/smtp/unsubscribe", json={})


async def test_sendpulse_refusal_falls_back_to_resend(monkeypatch) -> None:
    async def refused(*args, **kwargs):
        raise activities._ProviderUnavailable("sendpulse HTTP_403: Unauthorized action")

    sent = []

    async def resend(settings, to_email, key, ctx):
        sent.append((to_email, key))
        return "re_1"

    monkeypatch.setattr(activities, "_send_via_sendpulse", refused)
    async def subscribed(email):
        return False

    monkeypatch.setattr(activities, "_send_email", resend)
    monkeypatch.setattr(activities, "_unsubscribed", subscribed)
    settings = SimpleNamespace(crm_email_provider="sendpulse", crm_email_reply_to=None, crm_email_contact="business@x.y",
                               environment="production",
                               crm_test_recipients="", crm_video_links="{}",
                               api_public_base_url="https://api.example.sa", crm_unsubscribe_secret="s" * 40)
    ref = await activities._campaign_email(settings, {"email": "sara@elite.sa", "name": "سارة", "webinar": {}})
    assert ref.startswith("resend:re_1 (fallback") and sent == [("sara@elite.sa", "webinar_invite")]


# ------------------------------------------------------------------ SA-* tags


class _Repo:
    tags: set[tuple[str, str]] = set()

    def __init__(self, session) -> None:
        pass

    async def add_tag(self, *, subject_key: str, tag: str, **_) -> bool:
        if (subject_key, tag) in _Repo.tags:
            return False
        _Repo.tags.add((subject_key, tag))
        return True


class _Crm:
    def __init__(self) -> None:
        self.updates = []

    async def update_lead(self, lead_id, fields):
        self.updates.append((lead_id, fields))


async def test_tag_is_written_once_to_db_and_bitrix_field(monkeypatch) -> None:
    @asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(activities, "crm_session", session)
    monkeypatch.setattr(activities, "CrmRepository", _Repo)
    _Repo.tags = set()
    settings = SimpleNamespace(
        crm_tags_field="UF_CRM_SA_TAGS", crm_whatsapp_enabled=False, environment="development",
        crm_test_recipients="", crm_sendpulse_nurture_book_id=None, activecampaign_b2b_enabled=False,
    )
    target = activities._Target(
        entity="lead", bitrix_id=9000001, record=crm_record("lead", {"UF_CRM_SA_TAGS": ["SA-Registered"]}, settings),
        lead_row={"lead_id": "L1"},
        customer_email="sara@elite.sa", customer_phone="01023154225", customer_name="سارة", company="النخبة",
        assigned_user_id=14,
    )
    crm = _Crm()
    ref = await activities._apply_tag(bitrix(crm, settings), {"lead_id": "L1"}, target, settings, {"tag": "SA-Booked", "row": 3})
    assert ref == "db:SA-Booked,marketing,bitrix"  # marketing: the sales.milestone event was queued
    assert crm.updates == [(9000001, {"UF_CRM_SA_TAGS": ["SA-Registered", "SA-Booked"]})]
    with pytest.raises(activities._Skip, match="already_tagged"):
        await activities._apply_tag(bitrix(crm, settings), {"lead_id": "L1"}, target, settings, {"tag": "SA-Booked", "row": 3})


# ------------------------------------------------------------------ Sales Academy email design


def _academy_settings(assets: str) -> SimpleNamespace:
    return SimpleNamespace(
        crm_email_assets_base_url=assets, crm_email_reply_to=None, notifications_reply_to=None,
        crm_email_from="sales@x.y", notifications_from_email="n@x.y", crm_email_from_name="أكاديمية ماستري | الأعمال",
        support_from_email="s@x.y",
    )


def test_matrix_emails_use_the_academy_design_with_logo_only_and_dark_mode() -> None:
    from app.modules.messaging.infrastructure.b2b_emails import SalesEmailContext, build_sales_email

    ctx = SalesEmailContext(recipient_name="سارة", company="النخبة", rep_name="إبراهيم", meeting_date="الخميس 10 ديسمبر 2026",
                            meeting_time="11:00 ص", meeting_link="https://meet.google.com/x", reply_url="mailto:rep@x.y?subject=x")
    email = build_sales_email(_academy_settings("https://cdn.example/email/"), "meeting_confirmed", to_email="a@b.c", ctx=ctx)
    assert "expert-card.png" not in email.html  # no photos in emails, only the logo
    assert "prefers-color-scheme: dark" in email.html and "ma-logo-coral-white.png" in email.html
    assert "الخميس 10 ديسمبر 2026" in email.html and "https://meet.google.com/x" in email.html
    assert "تدريب يحرك مؤشرات الأداء" in email.html
    assert "الانضمام للاجتماع: https://meet.google.com/x" in email.text

    bare = build_sales_email(_academy_settings(""), "nurture_2", to_email="a@b.c", ctx=ctx)
    assert ".png" not in bare.html  # no asset host: the email still renders, without images


def test_arabic_meeting_labels() -> None:
    from datetime import datetime

    from app.modules.messaging.infrastructure.b2b_emails import arabic_date, arabic_time

    assert arabic_date(datetime(2026, 12, 10, 11, 0)) == "الخميس 10 ديسمبر 2026"
    assert arabic_time(datetime(2026, 12, 10, 15, 30)) == "3:30 م"
    assert arabic_time(datetime(2026, 12, 10, 0, 5)) == "12:05 ص"


def test_no_email_carries_an_image_but_the_logo() -> None:
    """Photos, icon PNGs and dashboard screenshots are gone; charts are HTML tables."""
    import re

    from app.modules.messaging.infrastructure.b2b_emails import MESSAGES, SalesEmailContext, build_sales_email

    ctx = SalesEmailContext(recipient_name="سارة", company="النخبة", rep_name="إبراهيم", meeting_date="الخميس 10 ديسمبر 2026",
                            meeting_time="11:00 ص", meeting_link="https://meet.google.com/x", reply_url="mailto:rep@x.y?subject=x",
                            proposal_url="https://x.y/p")
    for key in MESSAGES:
        try:
            email = build_sales_email(_academy_settings("https://cdn.example/email/"), key, to_email="a@b.c", ctx=ctx)
        except Exception:  # noqa: BLE001 - templates that need extra context
            continue
        assets = set(re.findall(r"cdn\.example/email/([a-z0-9-]+)\.png", email.html))
        assert assets <= {"ma-logo-coral-ink", "ma-logo-coral-white"}, (key, assets)


def test_proposal_email_charts_the_company_quote() -> None:
    from app.modules.messaging.infrastructure.b2b_emails import SalesEmailContext, build_sales_email

    # The offer page's quote for 15 users, 1 year (B2C offer_pricing defaults).
    q = {"users": 15, "years": 1, "pct": 20, "gross": 17820, "discount": 3564, "vat": 2138.4,
         "total": 16394.4, "total_display": 16395, "per_user_month": 79.2}
    ctx = SalesEmailContext(recipient_name="سارة", company="مختبرات الدقة العالية", proposal_url="https://x.y/p",
                            extra={"offer_quote": q})
    email = build_sales_email(_academy_settings("https://cdn.example/email/"), "proposal_sent", to_email="a@b.c", ctx=ctx)
    assert "16,395 ريال" in email.html and "3,564 ريال" in email.html and "proposal-dashboard" not in email.html
    assert "الإجمالي: 16,395 ريال" in email.text
