"""Email studio documents: validation, merge tags, and parity with the code builders."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from app.modules.messaging.domain import email_documents as docs
from app.modules.messaging.infrastructure import email_documents as studio
from app.modules.messaging.infrastructure.b2b_emails import MESSAGES, SalesEmailContext, build_sales_email


def _settings() -> SimpleNamespace:
    return SimpleNamespace(
        crm_email_assets_base_url="https://cdn.example/email/", crm_email_reply_to=None, notifications_reply_to=None,
        crm_email_from="sales@x.y", notifications_from_email="n@x.y", crm_email_from_name="أكاديمية ماستري | الأعمال",
        support_from_email="s@x.y", crm_email_contact=None,
    )


def _norm(html: str) -> str:
    return re.sub(r">\s+<", "><", html).strip()


def _doc(*blocks: dict, **meta: str) -> dict:
    return {"schema_version": 1, "meta": {"subject": "عنوان", **meta}, "theme": {}, "blocks": list(blocks)}


# --------------------------------------------------------------------------- parity


@pytest.mark.parametrize("sample", ["lead", "deal"])
@pytest.mark.parametrize("key", studio.studio_keys())
def test_seeded_document_sends_exactly_what_the_code_sends(key: str, sample: str) -> None:
    """Every block-layout email seeded into the studio renders byte-for-byte like its builder."""
    doc = studio.seed_document(key)
    assert doc is not None
    studio_email = build_sales_email(_settings(), key, to_email="a@b.c", ctx=studio.preview_context(sample), document=doc)
    ctx = studio.preview_context(sample)
    if not MESSAGES[key](ctx).blocks:
        # Older layout: the document moves it to the Sales Academy design; the copy must survive.
        message = MESSAGES[key](ctx)
        for line in message.lines:
            assert line in studio_email.text
        return
    code_email = build_sales_email(_settings(), key, to_email="a@b.c", ctx=ctx)
    assert studio_email.subject == code_email.subject
    assert studio_email.text == code_email.text
    assert _norm(studio_email.html) == _norm(code_email.html)


def test_internal_notifications_stay_in_code() -> None:
    assert studio.seed_document("internal_new_lead") is None
    assert "internal_escalation" not in studio.studio_keys()


def test_proposal_without_a_quote_lists_what_the_offer_covers() -> None:
    doc = studio.seed_document("proposal_sent")
    ctx = studio.preview_context("lead")
    ctx.proposal_url = "https://x.y/offer"
    email = build_sales_email(_settings(), "proposal_sent", to_email="a@b.c", ctx=ctx, document=doc)
    assert "تشخيص احتياج فريق المبيعات" in email.html and "ملخصه" not in email.html


# --------------------------------------------------------------------------- validation


def test_validation_lists_every_problem_with_its_path() -> None:
    with pytest.raises(docs.DocumentError) as err:
        docs.validate_document(_doc(
            {"type": "text", "lines": ["مرحبًا {nickname}"]},
            {"type": "button", "label": "اضغط", "url": "http://insecure.example"},
            {"type": "marquee"},
        ))
    joined = " | ".join(err.value.errors)
    assert "blocks[0].lines[0]: unknown merge tag {nickname}" in joined
    assert "blocks[1].url" in joined and "https://" in joined
    assert "blocks[2].type" in joined


def test_validation_whitelists_fields_and_normalizes() -> None:
    doc = docs.validate_document({
        "meta": {"subject": "س", "script": "<x>"},
        "theme": {"accent": "#FF0000", "header": "none"},
        "blocks": [{"type": "text", "lines": ["أ"], "onclick": "x"}, {"type": "button", "label": "ب", "url": "{proposal_url}?a=1"}],
    })
    assert "script" not in doc["meta"] and "onclick" not in doc["blocks"][0]
    assert doc["theme"] == {"accent": "#ff0000", "header": "none"}
    assert doc["blocks"][1]["style"] == "coral"


def test_the_retired_booking_page_is_refused_and_old_documents_still_render() -> None:
    for url in ("https://emastryacademy.bitrix24.site/a/?b24form_user=1.x", "{booking_url}"):
        with pytest.raises(docs.DocumentError):
            docs.validate_document(_doc({"type": "button", "label": "احجز", "url": url}))
    stored = _doc({"type": "button", "label": "احجز", "url": "{booking_url}"})  # published before the change
    ctx = SalesEmailContext(recipient_name="س", reply_url="mailto:rep@x.y")
    assert studio.document_message(stored, ctx).blocks[0]["url"] == "mailto:rep@x.y"


def test_bad_accent_and_empty_document_are_refused() -> None:
    with pytest.raises(docs.DocumentError):
        docs.validate_document({"meta": {"subject": "x"}, "theme": {"accent": "red"}, "blocks": [{"type": "rule"}]})
    with pytest.raises(docs.DocumentError):
        docs.validate_document({"meta": {"subject": "x"}, "blocks": []})


# --------------------------------------------------------------------------- merge tags and conditions


def test_merge_tags_fallbacks_and_dropped_links() -> None:
    doc = docs.validate_document(_doc(
        {"type": "salutation"},
        {"type": "text", "lines": ["أهلًا بـ{company}", "احجزوا من هنا: {reply_url}", "مع {rep_name}"]},
        {"type": "button", "label": "العرض", "url": "{proposal_url}"},
        {"type": "links", "items": [["التقويم", "{calendar_url}"], ["الموقع", "https://x.y"]]},
        {"type": "text", "lines": ["للعملاء الذين حجزوا"], "when": "meeting_date"},
        {"type": "text", "lines": ["لم تحجزوا بعد"], "unless": "meeting_date"},
    ))
    ctx = SalesEmailContext(recipient_name="سارة")
    message = studio.document_message(doc, ctx)
    kinds = [b["type"] for b in message.blocks]
    assert kinds == ["salutation", "text", "links", "text"]
    assert message.blocks[1]["lines"] == ["أهلًا بـشركتكم", "مع خبير المبيعات"]  # fallbacks; the empty link line is gone
    assert message.blocks[2]["items"] == [("الموقع", "https://x.y")]
    assert message.blocks[3]["lines"] == ["لم تحجزوا بعد"]


def test_a_tag_holding_a_list_becomes_one_line_per_item() -> None:
    doc = docs.validate_document(_doc({"type": "text", "lines": ["{webinar.lines}"]}, {"type": "rule"}))
    ctx = SalesEmailContext(recipient_name="س", extra={"webinar": {"lines": ["أولًا", "ثانيًا"]}})
    assert studio.document_message(doc, ctx).blocks[0]["lines"] == ["أولًا", "ثانيًا"]


def test_marketing_links_go_through_the_click_tracker() -> None:
    doc = docs.validate_document(_doc({"type": "button", "label": "احجز", "url": "{reply_url}"}))
    ctx = SalesEmailContext(recipient_name="س", reply_url="https://b.k/x", link_wrap=lambda url: "https://t.k/r?u=" + url)
    assert studio.document_message(doc, ctx).blocks[0]["url"] == "https://t.k/r?u=https://b.k/x"


def test_theme_reaches_the_template() -> None:
    doc = docs.validate_document({**_doc({"type": "text", "lines": ["نص"]}, preheader="معاينة", eyebrow="أكاديمية"), "theme": {"accent": "#123456", "header": "none"}})
    email = build_sales_email(_settings(), "nurture_1", to_email="a@b.c", ctx=SalesEmailContext(recipient_name="س"), document=doc)
    assert "#123456" in email.html and "ma-logo-coral-ink" not in email.html and "معاينة" in email.html


def test_image_block_renders_and_links() -> None:
    doc = docs.validate_document(_doc({"type": "image", "src": "https://cdn.example/a.png", "alt": "صورة", "href": "{reply_url}", "width": 300}))
    email = build_sales_email(_settings(), "nurture_1", to_email="a@b.c",
                              ctx=SalesEmailContext(recipient_name="س", reply_url="https://b.k/x"), document=doc)
    assert 'src="https://cdn.example/a.png"' in email.html and "https://b.k/x" in email.html


def test_marketing_seed_uses_the_copy_or_a_brief() -> None:
    doc = studio.marketing_seed({"subject": "س", "heading": "ع", "lines": ["سطر"], "button_label": "صفحة", "button_url": "{onboarding_url}"}, "mkt_x")
    assert doc["meta"]["subject"] == "س" and doc["blocks"][1]["lines"] == ["سطر"]
    assert doc["blocks"][2]["type"] == "links"
    blank = studio.marketing_seed(None, "mkt_y")
    assert blank["meta"]["subject"] == "mkt_y" and [b["type"] for b in blank["blocks"]] == ["salutation", "text", "signature"]
