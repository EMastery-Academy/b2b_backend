"""ActiveCampaign marketing mirror: client safety/idempotency, journey tags (sales.milestone ->
marketing mirror), form submissions (sales.form_submitted -> marketing mirror)."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest

from app.modules.sales.application.forms import FormNotifier
from app.modules.integrations.infrastructure.activecampaign import client as ac
from app.modules.integrations.infrastructure.activecampaign.client import (
    ActiveCampaignClient,
    ActiveCampaignEndpointNotAllowed,
    ActiveCampaignError,
    ActiveCampaignNotConfigured,
    allowed,
    parse_tags,
    sync_b2b_contact,
)
from app.modules.marketing.application import mirror
from app.modules.sales.workflows import activities
from tests.unit.marketing import bridge

pytestmark = pytest.mark.anyio


class FakeAC:
    """In-memory ActiveCampaign API behind an httpx.MockTransport."""

    def __init__(self, *, fail_first: int = 0, status: int = 429) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.tags: dict[str, str] = {"b2b": "1"}
        self.contact_tags: set[tuple[str, str]] = set()
        self.lists: list[tuple[str, str]] = []
        self.fail_first = fail_first
        self.status = status
        self.headers: list[str | None] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/3")
        body = json.loads(request.content or b"{}")
        self.calls.append((request.method, path, body))
        self.headers.append(request.headers.get("Api-Token"))
        if self.fail_first:
            self.fail_first -= 1
            return httpx.Response(self.status, json={"message": "slow down"})
        if (request.method, path) == ("POST", "/contact/sync"):
            return httpx.Response(201, json={"contact": {"id": "77", "email": body["contact"]["email"]}})
        if (request.method, path) == ("GET", "/tags"):
            search = request.url.params.get("search", "").lower()
            found = [{"id": tid, "tag": name} for name, tid in self.tags.items() if search in name]
            return httpx.Response(200, json={"tags": found})
        if (request.method, path) == ("POST", "/tags"):
            name = body["tag"]["tag"]
            tid = str(100 + len(self.tags))
            self.tags[name.lower()] = tid
            return httpx.Response(201, json={"tag": {"id": tid, "tag": name}})
        if (request.method, path) == ("POST", "/contactTags"):
            pair = (body["contactTag"]["contact"], body["contactTag"]["tag"])
            if pair in self.contact_tags:
                return httpx.Response(422, json={"errors": [{"title": "duplicate"}]})
            self.contact_tags.add(pair)
            return httpx.Response(201, json={"contactTag": {"id": "5"}})
        if (request.method, path) == ("POST", "/contactLists"):
            self.lists.append((body["contactList"]["contact"], body["contactList"]["list"]))
            return httpx.Response(201, json={"contactList": {}})
        return httpx.Response(404)

    def client(self) -> ActiveCampaignClient:
        return ActiveCampaignClient(
            "https://acct.api-us1.com/", "secret-key", transport=httpx.MockTransport(self.handler),
            requests_per_second=1000,
        )


@pytest.fixture(autouse=True)
def _instant_sleep(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(ac.asyncio, "sleep", no_sleep)


def _settings(**overrides) -> SimpleNamespace:
    values = dict(
        activecampaign_b2b_enabled=True, activecampaign_b2b_url="https://acct.api-us1.com",
        activecampaign_b2b_key="secret-key", activecampaign_b2b_list_id="3",
        activecampaign_b2b_base_tags="B2B, B2B-Sales-Academy",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


# ------------------------------------------------------------------ client


def test_allowlist_and_config() -> None:
    assert allowed("POST", "/contact/sync") and allowed("POST", "/contactTags")
    assert not allowed("DELETE", "/contacts/1") and not allowed("GET", "/contacts")
    with pytest.raises(ActiveCampaignNotConfigured):
        ActiveCampaignClient("https://acct.api-us1.com", None)
    assert parse_tags(" B2B, ,B2B-Sales-Academy ") == ["B2B", "B2B-Sales-Academy"]


async def test_disallowed_endpoint_is_never_sent() -> None:
    fake = FakeAC()
    with pytest.raises(ActiveCampaignEndpointNotAllowed):
        await fake.client().request("DELETE", "/contacts/1")
    assert fake.calls == []


async def test_sync_tags_and_list_are_idempotent() -> None:
    fake = FakeAC()
    client = fake.client()
    ref = await sync_b2b_contact(
        _settings(), email="sara@elite.sa", full_name="عبد الله الأحمد", phone="966551234567",
        tags=["B2B", "SA-Registered"], subscribe=True, client=client,
    )
    assert ref == "contact:77;tags:2"
    sync = fake.calls[0]
    assert sync[1] == "/contact/sync"
    assert sync[2]["contact"] == {
        "email": "sara@elite.sa", "firstName": "عبد الله", "lastName": "الأحمد", "phone": "966551234567",
    }
    assert set(fake.headers) == {"secret-key"}
    assert "sa-registered" in fake.tags  # created on first use
    assert fake.lists == [("77", "3")]
    # Second run: tag ids come from the cache, duplicate contactTags (422) count as done.
    before = sum(1 for c in fake.calls if c[:2] == ("GET", "/tags"))
    await sync_b2b_contact(_settings(), email="sara@elite.sa", tags=["B2B", "SA-Registered"], client=client)
    assert sum(1 for c in fake.calls if c[:2] == ("GET", "/tags")) == before
    assert len(fake.contact_tags) == 2


async def test_throttling_is_retried_and_client_errors_are_not() -> None:
    fake = FakeAC(fail_first=2)
    assert await fake.client().sync_contact("a@b.co") == "77"
    assert len(fake.calls) == 3

    fake = FakeAC(fail_first=1, status=400)
    with pytest.raises(ActiveCampaignError) as exc:
        await fake.client().sync_contact("a@b.co")
    assert exc.value.code == "HTTP_400" and len(fake.calls) == 1
    assert "secret-key" not in str(exc.value)


async def test_no_email_is_skipped() -> None:
    fake = FakeAC()
    assert await sync_b2b_contact(_settings(), email=None, tags=["B2B"], client=fake.client()) == "skipped:no_email"
    assert fake.calls == []


# ------------------------------------------------------------------ journey tags (_apply_tag)


class _Repo:
    def __init__(self, session) -> None:
        pass

    async def add_tag(self, **_) -> bool:
        return True


def _target(**lead_row) -> activities._Target:
    return activities._Target(
        entity="lead", bitrix_id=9000001, record=None, lead_row={"lead_id": "L1", **lead_row},
        customer_email="sara@elite.sa", customer_phone="0551234567", customer_name="سارة", company="النخبة",
        assigned_user_id=14,
    )


def _journey_settings(**overrides) -> SimpleNamespace:
    values = dict(
        crm_tags_field=None, crm_whatsapp_enabled=False, environment="development",
        crm_test_recipients="sara@elite.sa", crm_sendpulse_nurture_book_id=None,
    )
    values.update(overrides)
    return _settings(**values)


class _Calls(list):
    """ActiveCampaign calls; ``flush(settings)`` delivers the queued milestones to marketing."""


@pytest.fixture
def journey(monkeypatch, outbox):
    @asynccontextmanager
    async def session():
        yield None

    calls = _Calls()

    async def fake_sync(settings, **kwargs):
        calls.append(kwargs)
        return "contact:77"

    monkeypatch.setattr(activities, "crm_session", session)
    monkeypatch.setattr(activities, "CrmRepository", _Repo)

    async def no_user(user_id):
        return None

    monkeypatch.setattr(activities, "_user", no_user)
    calls.flush = bridge.install(monkeypatch, outbox, fake_sync)
    calls.fake_sync = fake_sync
    return calls


async def test_registered_tag_adds_base_and_source_tags(journey) -> None:
    target = _target(source="booking_form", full_name="سارة المطيري")
    ref = await activities._apply_tag(None, {"lead_id": "L1"}, target, _journey_settings(), {"tag": "SA-Registered"})
    assert ref == "db:SA-Registered,marketing"
    await journey.flush(_journey_settings())
    call = journey[0]
    assert {k: call[k] for k in ("email", "full_name", "phone", "tags", "subscribe", "event")} == {
        "email": "sara@elite.sa", "full_name": "سارة المطيري", "phone": "966551234567",
        "tags": ["B2B", "B2B-Sales-Academy", "form:booking", "stage:lead", "SA-Registered", "evt:lead_created"],
        "subscribe": True, "event": "lead_created",
    }


async def test_milestone_tag_only_adds_that_tag(journey) -> None:
    await activities._apply_tag(None, {"lead_id": "L1"}, _target(), _journey_settings(), {"tag": "SA-Won"})
    await journey.flush(_journey_settings())
    assert journey[0]["tags"] == ["SA-Won", "stage:customer", "evt:deal_won"] and journey[0]["subscribe"] is False


async def test_disabled_or_not_test_recipient_sends_nothing(journey) -> None:
    off = _journey_settings(activecampaign_b2b_enabled=False)
    assert await activities._apply_tag(None, {"lead_id": "L1"}, _target(), off, {"tag": "SA-Won"}) == "db:SA-Won,marketing"
    await journey.flush(off)
    other = _journey_settings(crm_test_recipients="other@x.y")
    await activities._apply_tag(None, {"lead_id": "L2"}, _target(lead_id="L2"), other, {"tag": "SA-Won"})
    await journey.flush(other)
    assert journey == []


async def test_activecampaign_failure_never_fails_the_step(monkeypatch, journey) -> None:
    async def broken(settings, **kwargs):
        raise ActiveCampaignError("/contact/sync", "HTTP_500", retryable=True)

    monkeypatch.setattr(mirror, "_sync_b2b_contact", broken)
    ref = await activities._apply_tag(None, {"lead_id": "L1"}, _target(), _journey_settings(), {"tag": "SA-Booked"})
    assert ref == "db:SA-Booked,marketing"
    assert await journey.flush(_journey_settings()) == 1  # logged by the mirror, never raised


# ------------------------------------------------------------------ form submissions


def _row(**extra) -> dict:
    return {
        "submission_id": "S1", "form_key": "team-training-48h", "full_name": "Omar Ali", "email": "omar@corp.sa",
        "phone": "+966551234567", "payload_json": json.dumps({"name": "Omar Ali"}), **extra,
    }


def _mirror_with(monkeypatch, settings, fake):
    monkeypatch.setattr(mirror, "get_settings", lambda: settings)

    async def sync(s, **kwargs):
        return await sync_b2b_contact(s, client=fake.client(), **kwargs)

    return sync


async def test_form_submission_is_mirrored_with_form_tag(monkeypatch, outbox) -> None:
    fake = FakeAC()
    notifier = FormNotifier(None, None, _settings())
    assert await notifier.publish_marketing(_row()) == "queued"
    (event,) = outbox.named("sales.form_submitted")
    assert event.key == "form:S1" and event.payload["email"] == "omar@corp.sa"
    await mirror.on_form_submitted(event, sync=_mirror_with(monkeypatch, _settings(), fake))
    names = {name for name, tid in fake.tags.items() if any(tid == t for _, t in fake.contact_tags)}
    assert names == {"b2b", "b2b-sales-academy", "form:team-training-48h", "evt:lead_created"}
    assert fake.lists == [("77", "3")]


async def test_a_finished_assessment_joins_only_its_own_list(monkeypatch) -> None:
    from app.platform.events import IntegrationEvent

    fake = FakeAC()
    settings = _settings(activecampaign_b2b_assessment_list_id="14")
    payload = {"form_key": "sales-assessment", "email": "a@b.co", "lead_created": False, "assessment": {"score": 55}}
    await mirror.on_form_submitted(IntegrationEvent("sales.form_submitted", "k", payload), sync=_mirror_with(monkeypatch, settings, fake))
    assert fake.lists == [("77", "14")]


async def test_form_submission_skips_and_swallows_errors(monkeypatch, outbox) -> None:
    assert await FormNotifier(None, None, _settings()).publish_marketing(_row(email=None, payload_json="{}")) == "skipped"
    assert await FormNotifier(None, None, _settings()).publish_marketing(_row()) == "queued"
    assert await FormNotifier(None, None, _settings()).publish_marketing(_row()) == "skipped"  # same submission
    (event,) = outbox.named("sales.form_submitted")
    off = FakeAC()
    await mirror.on_form_submitted(event, sync=_mirror_with(monkeypatch, _settings(activecampaign_b2b_enabled=False), off))
    assert off.calls == []
    fake = FakeAC(fail_first=10, status=500)
    await mirror.on_form_submitted(event, sync=_mirror_with(monkeypatch, _settings(), fake))  # logged, never raised
    assert fake.calls
