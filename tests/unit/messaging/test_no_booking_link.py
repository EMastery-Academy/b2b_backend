"""Every built-in email: staff schedule the meeting, so nothing links a self-booking page."""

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


@pytest.mark.parametrize("key", ["lead_welcome", "nobooking_d1", "nobooking_close_d10", "noshow_reschedule",
                                 "noshow_video_w1", "proposal_followup", "meeting_confirmed", "meeting_reminder_24h"])
def test_booking_prompts_became_a_reply(key: str) -> None:
    assert "mailto:rep@example.sa?subject=" in build_sales_email(Settings(), key, to_email="a@b.c", ctx=_ctx()).html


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
