"""Signed unsubscribe links and the public unsubscribe routes (marketing emails only)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.modules.sales.domain.unsubscribe import make_token, read_token, unsubscribe_url
from app.modules.sales.infrastructure.emails import SalesEmailContext, build_sales_email
from app.modules.sales.presentation import router as crm_router

SECRET = "x" * 40


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_token_round_trip_normalizes_the_address() -> None:
    token = make_token(SECRET, " Sara@Elite.SA ")
    assert read_token(SECRET, token) == "sara@elite.sa"


def test_forged_or_broken_tokens_are_refused() -> None:
    token = make_token(SECRET, "sara@elite.sa")
    other = make_token(SECRET, "omar@elite.sa")
    assert read_token("y" * 40, token) is None  # another secret
    assert read_token(SECRET, token.split(".")[0] + "." + other.split(".")[1]) is None  # swapped signature
    for broken in ("", ".", "abc", "abc.", "!!!.123", token + "0"):
        assert read_token(SECRET, broken) is None


def test_no_link_without_a_long_enough_secret() -> None:
    assert unsubscribe_url("https://api.example.sa", None, "sara@elite.sa") is None
    assert unsubscribe_url("https://api.example.sa", "short", "sara@elite.sa") is None
    assert unsubscribe_url("https://api.example.sa", SECRET, None) is None
    url = unsubscribe_url("https://api.example.sa/", SECRET, "sara@elite.sa")
    assert url and url.startswith("https://api.example.sa/api/v1/crm/unsubscribe?t=")


def _settings():
    from app.core.config import Settings

    return Settings()


def _ctx(unsubscribe: str | None) -> SalesEmailContext:
    return SalesEmailContext(recipient_name="سارة", company="النخبة", booking_url="https://example.sa/book",
                             unsubscribe_url=unsubscribe)


def test_marketing_email_carries_the_link_and_one_click_headers() -> None:
    url = unsubscribe_url("https://api.example.sa", SECRET, "sara@elite.sa")
    email = build_sales_email(_settings(), "nobooking_d1", to_email="sara@elite.sa", ctx=_ctx(url))
    assert email.headers == {"List-Unsubscribe": f"<{url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
    assert url.replace("&", "&amp;") in email.html or url in email.html
    assert url in (email.text or "")


def test_transactional_email_has_no_unsubscribe() -> None:
    email = build_sales_email(_settings(), "meeting_confirmed", to_email="sara@elite.sa", ctx=_ctx(None))
    assert email.headers == {}
    assert "إلغاء الاشتراك" not in email.html


@pytest.mark.anyio
async def test_get_shows_a_confirmation_page_and_never_unsubscribes() -> None:
    settings = SimpleNamespace(crm_unsubscribe_secret=SECRET)
    page = await crm_router.unsubscribe_page(t=make_token(SECRET, "sara@elite.sa"), settings=settings)
    assert page.status_code == 200 and b'method="post"' in page.body
    bad = await crm_router.unsubscribe_page(t="forged.token", settings=settings)
    assert bad.status_code == 400 and b"<form" not in bad.body


@pytest.mark.anyio
async def test_post_tags_the_address_once(monkeypatch) -> None:
    tags: list[tuple[str, str]] = []

    class Repo:
        def __init__(self, session) -> None:
            pass

        async def add_tag(self, *, subject_key: str, tag: str, **_) -> bool:
            if (subject_key, tag) in tags:
                return False
            tags.append((subject_key, tag))
            return True

    monkeypatch.setattr(crm_router, "CrmRepository", Repo)
    settings = SimpleNamespace(crm_unsubscribe_secret=SECRET, activecampaign_b2b_enabled=False)
    token = make_token(SECRET, "sara@elite.sa")
    first = await crm_router.unsubscribe(t=token, session=None, settings=settings)
    again = await crm_router.unsubscribe(t=token, session=None, settings=settings)
    assert first.status_code == again.status_code == 200
    assert tags == [("email:sara@elite.sa", "SA-Unsubscribed")]
    refused = await crm_router.unsubscribe(t="forged.token", session=None, settings=settings)
    assert refused.status_code == 400 and len(tags) == 1
