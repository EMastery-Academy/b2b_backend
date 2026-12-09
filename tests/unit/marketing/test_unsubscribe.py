"""Signed unsubscribe links and the public unsubscribe routes (marketing emails only)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.modules.marketing.domain.unsubscribe import make_token, read_token, unsubscribe_url
from app.modules.messaging.infrastructure.b2b_emails import SalesEmailContext, build_sales_email
from app.modules.marketing.presentation import router as crm_router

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
async def test_post_stores_the_unsubscribe_and_tells_sales_once(monkeypatch, outbox) -> None:
    contacts: dict[str, list[str]] = {}

    class Repo:
        def __init__(self, session) -> None:
            pass

        async def get_marketing_contact(self, key):
            return {"tags": contacts[key]} if key in contacts else None

        async def upsert_marketing_contact(self, *, email_key, email, tags=None, **_):
            contacts[email_key] = list(dict.fromkeys([*contacts.get(email_key, []), *(tags or [])]))
            return contacts[email_key]

    monkeypatch.setattr(crm_router, "MarketingRepository", Repo)
    settings = SimpleNamespace(crm_unsubscribe_secret=SECRET, activecampaign_b2b_enabled=False)
    token = make_token(SECRET, "sara@elite.sa")
    first = await crm_router.unsubscribe(t=token, session=None, settings=settings)
    again = await crm_router.unsubscribe(t=token, session=None, settings=settings)
    assert first.status_code == again.status_code == 200
    assert list(contacts.values()) == [["SA-Unsubscribed"]]
    (event,) = outbox.named("marketing.unsubscribed")
    assert event.payload == {"email": "sara@elite.sa"}
    refused = await crm_router.unsubscribe(t="forged.token", session=None, settings=settings)
    assert refused.status_code == 400 and len(outbox.events) == 1


@pytest.mark.anyio
async def test_sales_stops_journey_marketing_after_the_event(monkeypatch, outbox) -> None:
    from contextlib import asynccontextmanager

    from app.modules.sales.application import subscribers
    from app.platform.events import IntegrationEvent

    tags: list[tuple[str, str]] = []

    class SalesRepo:
        def __init__(self, session) -> None:
            pass

        async def add_tag(self, *, subject_key: str, tag: str, **_) -> bool:
            if (subject_key, tag) in tags:
                return False
            tags.append((subject_key, tag))
            return True

    @asynccontextmanager
    async def session():
        yield None

    import app.modules.sales.infrastructure.database as sales_db
    import app.modules.sales.infrastructure.repositories as sales_repos

    monkeypatch.setattr(sales_db, "crm_session", session)
    monkeypatch.setattr(sales_repos, "CrmRepository", SalesRepo)
    event = IntegrationEvent("marketing.unsubscribed", "unsubscribed:k", {"email": "sara@elite.sa"})
    await subscribers.on_unsubscribed(event)
    await subscribers.on_unsubscribed(event)  # redelivery
    assert tags == [("email:sara@elite.sa", "SA-Unsubscribed")]
