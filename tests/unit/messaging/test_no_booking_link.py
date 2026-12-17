"""Every built-in email: staff schedule the meeting, so nothing links a self-booking page."""

import re

import pytest

from app.core.booking_links import contains_booking_link
from app.core.config import Settings
from app.modules.messaging.application import b2b_email
from app.modules.messaging.infrastructure.b2b_emails import (
    MESSAGES,
    SalesEmailContext,
    build_sales_email,
    reply_mailto,
)
from app.modules.messaging.infrastructure.email_documents import studio_keys

pytestmark = pytest.mark.anyio
REPLY = reply_mailto("rep@example.sa")


def _ctx(**extra) -> SalesEmailContext:
    return SalesEmailContext(
        recipient_name="سارة", company="النخبة", rep_name="إبراهيم", reply_url=REPLY,
        meeting_date="الخميس 10 ديسمبر 2026", meeting_time="11:00 ص", meeting_link="https://meet.google.com/x", **extra)


def test_reply_mailto() -> None:
    assert REPLY.startswith("mailto:rep@example.sa?subject=%D8")
    assert reply_mailto(None) is None and reply_mailto("nobody") is None


@pytest.mark.parametrize("key", sorted(MESSAGES))
def test_email_has_no_booking_page(key: str) -> None:
    email = build_sales_email(Settings(), key, to_email="a@b.c", ctx=_ctx())
    for text in (email.subject, email.html, email.text):
        assert not contains_booking_link(text)
        assert "رابط الحجز" not in (text or "") and "booking_url" not in (text or "")


@pytest.mark.parametrize("key", ["lead_welcome", "lead_followup", "lead_call_attempt", "lost_recontact", "meeting_cancelled",
                                 "meeting_reschedule", "nobooking_d1", "nobooking_video_d5", "nobooking_close_d10",
                                 "noshow_reschedule", "noshow_video_w1", "nurture_1", "nurture_2", "nurture_3",
                                 "proposal_followup"])
def test_booking_prompts_ask_for_a_reply(key: str) -> None:
    assert "ردّ" in build_sales_email(Settings(), key, to_email="a@b.c", ctx=_ctx()).text


# How both layouts draw a button: a padded link in a filled or outlined box.
BUTTON = re.compile(r'<a [^>]*style="display:inline-block;padding')
LINKS = {name: f"https://x.y/{name}" for name in ("case_study", "articles", "free_product", "offer", "review")}
CONTENT = {"subject": "س", "lines": ["سطر"], "button_label": "صفحة التهيئة", "button_url": "https://x.y/page"}


@pytest.mark.parametrize("key", [*sorted(studio_keys()), "mkt_onboarding_1"])
def test_customer_emails_have_no_buttons(key: str) -> None:
    extra = {"content": CONTENT if key.startswith("mkt_") else None, "webinar": {"title": "و", "link": "https://x.y/seat"}}
    ctx = _ctx(proposal_url="https://x.y/offer", calendar_url="https://x.y/cal", links=LINKS, extra=extra)
    html = build_sales_email(Settings(), key, to_email="a@b.c", ctx=ctx).html
    assert not BUTTON.search(html)
    needed = {"proposal_sent": "x.y/offer", "webinar_invite": "x.y/seat", "mkt_onboarding_1": "x.y/page",
              "meeting_confirmed": "meet.google.com/x", "meeting_reminder_24h": "meet.google.com/x"}
    assert f'href="https://{needed.get(key, "")}' in html  # kept as a text link


def test_the_button_check_sees_a_button() -> None:
    assert BUTTON.search(build_sales_email(Settings(), "internal_new_lead", to_email="a@b.c", ctx=_ctx(crm_url="https://x.y")).html)


def test_replies_always_reach_a_person() -> None:
    assert build_sales_email(Settings(), "nobooking_d1", to_email="a@b.c", ctx=_ctx(rep_email="rep@x.y")).reply_to == "rep@x.y"
    marketing = build_sales_email(Settings(), "mkt_x", to_email="a@b.c", ctx=_ctx(extra={"content": {"subject": "س"}}))
    assert marketing.reply_to == Settings().crm_email_contact


def test_attended_thanks_promises_the_offer_within_one_working_day() -> None:
    html = build_sales_email(Settings(), "attended_thanks", to_email="a@b.c", ctx=_ctx()).html
    assert "خلال يوم عمل" in html and "٣ أيام" not in html


async def test_send_is_blocked_when_stored_copy_still_links_the_page(monkeypatch) -> None:
    async def none(keys):
        return {}

    monkeypatch.setattr(b2b_email, "published_documents", none)
    ctx = _ctx(extra={"content": {"subject": "س", "lines": ["احجزوا: https://emastryacademy.bitrix24.site/a/?b24form_user=1"]}})
    with pytest.raises(b2b_email.EmailSkipped, match="booking_link_blocked"):
        await b2b_email.build(Settings(), "mkt_x", to_email="a@b.c", ctx=ctx)
