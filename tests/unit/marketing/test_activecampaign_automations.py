"""ActiveCampaign B2B automations: lifecycle events, contact fields, account setup, the
marketing-email switch and AC -> backend sales signals."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI

from tests.unit.sales.crm_fakes import crm_record, user as crm_user
from app.core.config import get_settings
from app.modules.sales.application.forms import FormNotifier
from app.modules.marketing.application.signals import contact_email
from app.modules.sales.application.signals import SalesSignalService
from app.modules.sales.domain.automation_matrix import MATRIX_EMAILS, Tag
from app.modules.marketing.domain.events import (
    CONTACT_FIELDS,
    EVENT_FOR_TAG,
    MARKETING_EMAILS,
    MarketingEvent,
    contact_fields,
    event_data,
    event_tag,
    marketing_owned_by_activecampaign,
)
from app.modules.integrations.infrastructure.activecampaign import client as ac
from app.modules.integrations.infrastructure.activecampaign.client import (
    ActiveCampaignClient,
    sync_b2b_contact,
)
from app.modules.marketing.application import mirror
from app.modules.marketing.presentation import router as crm_router
from tests.unit.marketing import bridge
from app.modules.sales.workflows import activities

pytestmark = pytest.mark.anyio


class FakeAC:
    """ActiveCampaign API + trackcmp.net event intake behind an httpx.MockTransport."""

    def __init__(self, *, event_status: int = 200, event_success: int = 1) -> None:
        self.calls: list[tuple[str, str, dict]] = []
        self.tags: dict[str, str] = {}
        self.contact_tags: set[tuple[str, str]] = set()
        self.fields: dict[str, str] = {"B2B_COMPANY": "11"}
        self.field_rels: list[str] = []
        self.tracking = False
        self.event_names: set[str] = set()
        self.events: list[dict] = []
        self.event_status = event_status
        self.event_success = event_success

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "trackcmp.net":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            self.events.append(form)
            return httpx.Response(self.event_status, json={"success": self.event_success, "message": "ok"})
        path = request.url.path.removeprefix("/api/3")
        body = json.loads(request.content or b"{}")
        self.calls.append((request.method, path, body))
        key = (request.method, path)
        if key == ("POST", "/contact/sync"):
            return httpx.Response(201, json={"contact": {"id": "77"}})
        if key == ("GET", "/tags"):
            search = request.url.params.get("search", "").lower()
            return httpx.Response(200, json={"tags": [{"id": t, "tag": n} for n, t in self.tags.items() if n == search]})
        if key == ("POST", "/tags"):
            tid = str(100 + len(self.tags))
            self.tags[body["tag"]["tag"].lower()] = tid
            return httpx.Response(201, json={"tag": {"id": tid}})
        if key == ("POST", "/contactTags"):
            self.contact_tags.add((body["contactTag"]["contact"], body["contactTag"]["tag"]))
            return httpx.Response(201, json={})
        if key == ("POST", "/contactLists"):
            return httpx.Response(201, json={})
        if key == ("GET", "/fields"):
            return httpx.Response(200, json={"fields": [{"id": i, "perstag": p} for p, i in self.fields.items()]})
        if key == ("POST", "/fields"):
            fid = str(200 + len(self.fields))
            self.fields[body["field"]["perstag"]] = fid
            return httpx.Response(201, json={"field": {"id": fid}})
        if key == ("POST", "/fieldRels"):
            self.field_rels.append(body["fieldRel"]["field"])
            return httpx.Response(201, json={})
        if key == ("GET", "/eventTracking"):
            return httpx.Response(200, json={"eventTracking": {"enabled": self.tracking}})
        if key == ("PUT", "/eventTracking"):
            self.tracking = bool(body["eventTracking"]["enabled"])
            return httpx.Response(200, json={})
        if key == ("GET", "/eventTrackingEvents"):
            return httpx.Response(200, json={"eventTrackingEvents": [{"name": n} for n in self.event_names]})
        if key == ("POST", "/eventTrackingEvents"):
            self.event_names.add(body["eventTrackingEvent"]["name"])
            return httpx.Response(201, json={})
        return httpx.Response(404)

    def client(self) -> ActiveCampaignClient:
        return ActiveCampaignClient(
            "https://acct.api-us1.com", "secret-key", transport=httpx.MockTransport(self.handler), requests_per_second=1000
        )

    def tag_names(self) -> set[str]:
        ids = {t for _, t in self.contact_tags}
        return {name for name, tid in self.tags.items() if tid in ids}


@pytest.fixture(autouse=True)
def _instant_sleep(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(ac.asyncio, "sleep", no_sleep)


def _settings(**overrides) -> SimpleNamespace:
    values = dict(
        activecampaign_b2b_enabled=True, activecampaign_b2b_url="https://acct.api-us1.com",
        activecampaign_b2b_key="secret-key", activecampaign_b2b_list_id=None,
        activecampaign_b2b_base_tags="B2B,B2B-Sales-Academy", activecampaign_b2b_account_id="479077997",
        activecampaign_b2b_event_key="evt-secret", crm_marketing_emails="journeys",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


# ------------------------------------------------------------------ domain


def test_every_milestone_tag_has_an_event_and_marketing_emails_exist() -> None:
    milestones = {Tag.REGISTERED, Tag.BOOKED, Tag.ATTENDED, Tag.NOSHOW, Tag.NURTURE, Tag.QUOTE, Tag.WON}
    # Lifecycle milestones carry an AC event; the track-2 tags (SA-NoBooking…) sync as plain tags.
    assert set(EVENT_FOR_TAG) == {t.value for t in milestones}
    assert event_tag("deal_won") == "evt:deal_won"
    # The switch only ever touches nurture-type emails, never confirmations or reminders.
    assert {"nurture_1", "nurture_2", "nurture_3"} <= MARKETING_EMAILS
    assert not MARKETING_EMAILS & {"lead_welcome", "meeting_confirmed", "meeting_reminder_24h", "proposal_sent", "deal_won"}
    assert set(MATRIX_EMAILS) & MARKETING_EMAILS == {"nurture_1", "nurture_2", "nurture_3"}
    assert marketing_owned_by_activecampaign(" ActiveCampaign ") and not marketing_owned_by_activecampaign(None)


def test_contact_fields_skip_empty_values() -> None:
    fields = contact_fields(
        lead_row={"company": "النخبة", "employees_band": "51-200", "sales_employees": 12, "country_name": "", "source": "booking_form"},
        stage=MarketingEvent.PROPOSAL_SENT, deal_value="45000.00", owner=None,
    )
    assert fields == {
        "B2B_COMPANY": "النخبة", "B2B_COMPANY_SIZE": "51-200", "B2B_SALES_TEAM": "12", "B2B_SOURCE": "booking_form",
        "B2B_STAGE": "proposal_sent", "B2B_DEAL_VALUE": "45000",
    }
    assert set(fields) <= {f.perstag for f in CONTACT_FIELDS}
    assert contact_fields(lead_row=None, deal_value="0") == {}
    assert json.loads(event_data(company="X", value=None, reason="")) == {"company": "X"}


# ------------------------------------------------------------------ client


async def test_fields_and_event_are_sent_with_the_contact() -> None:
    fake = FakeAC()
    ref = await sync_b2b_contact(
        _settings(), email="sara@elite.sa", tags=["SA-Booked", "evt:demo_requested"],
        fields={"B2B_COMPANY": "النخبة", "B2B_UNKNOWN": "x"}, event="demo_requested", event_data='{"a":1}',
        client=fake.client(),
    )
    assert ref == "contact:77;tags:2;event:demo_requested"
    sync = next(c for c in fake.calls if c[1] == "/contact/sync")
    assert sync[2]["contact"]["fieldValues"] == [{"field": "11", "value": "النخبة"}]  # unknown perstag skipped
    assert fake.events == [{
        "actid": "479077997", "key": "evt-secret", "event": "demo_requested", "eventdata": '{"a":1}',
        "visit": '{"email": "sara@elite.sa"}',
    }]


async def test_event_needs_account_and_key_and_failures_are_swallowed() -> None:
    fake = FakeAC()
    ref = await sync_b2b_contact(
        _settings(activecampaign_b2b_event_key=None), email="a@b.co", tags=[], event="deal_won", client=fake.client()
    )
    assert ";event:" not in ref and fake.events == []

    fake = FakeAC(event_success=0)
    ref = await sync_b2b_contact(_settings(), email="a@b.co", tags=["SA-Won"], event="deal_won", client=fake.client())
    assert ref == "contact:77;tags:1"  # the evt tag path still worked; no exception
    assert len(fake.events) == 1  # a refused event is not retried

    client = FakeAC(event_status=500).client()
    with pytest.raises(ac.ActiveCampaignError) as exc:
        await client.track_event(account_id="1", event_key="evt-secret", email="a@b.co", event="deal_won")
    assert "evt-secret" not in str(exc.value)


async def test_setup_is_idempotent() -> None:
    fake = FakeAC()
    client = fake.client()
    fields = [(f.perstag, f.title, f.type) for f in CONTACT_FIELDS]
    events = [e.value for e in MarketingEvent]
    report = await client.ensure_marketing_setup(fields=fields, events=events, enable_event_tracking=True)
    assert "B2B_COMPANY" not in report["fields_created"] and len(report["fields_created"]) == len(fields) - 1
    assert len(fake.field_rels) == len(fields) - 1
    assert report["event_tracking"] is True and fake.event_names == set(events)
    again = await client.ensure_marketing_setup(fields=fields, events=events, enable_event_tracking=True)
    assert again == {"fields_created": [], "events_created": [], "event_tracking": True}
    assert not any(c[0] == "DELETE" for c in fake.calls)


async def test_setup_leaves_event_tracking_alone_when_not_asked() -> None:
    fake = FakeAC()
    report = await fake.client().ensure_marketing_setup(fields=[], events=["deal_won"], enable_event_tracking=False)
    assert report["event_tracking"] is False and not fake.tracking and fake.event_names == set()


# ------------------------------------------------------------------ journeys


class _Repo:
    def __init__(self, session) -> None:
        pass

    async def add_tag(self, **_) -> bool:
        return True


def _target(entity="lead", record=None, **lead_row) -> activities._Target:
    return activities._Target(
        entity=entity, bitrix_id=1152 if entity == "deal" else 3472,
        record=crm_record(entity, record or {}, _journey_settings()),
        lead_row={"lead_id": "L1", "company": "النخبة", "source": "booking_form", **lead_row},
        customer_email="sara@elite.sa", customer_phone="0551234567", customer_name="سارة", company="النخبة",
        assigned_user_id=14,
    )


def _journey_settings(**overrides) -> SimpleNamespace:
    values = dict(
        crm_tags_field=None, crm_whatsapp_enabled=False, environment="development",
        crm_test_recipients="sara@elite.sa", crm_sendpulse_nurture_book_id=None,
        crm_loss_reason_field="UF_CRM_LOSS", crm_users='{"14": {"NAME": "Ebrahim"}}',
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

    async def fake_user(user_id):
        return crm_user("Ebrahim") if user_id else None

    monkeypatch.setattr(activities, "crm_session", session)
    monkeypatch.setattr(activities, "CrmRepository", _Repo)
    monkeypatch.setattr(activities, "_user", fake_user)
    calls.flush = bridge.install(monkeypatch, outbox, fake_sync)
    return calls


async def test_milestone_tag_carries_its_lifecycle_event(journey) -> None:
    ref = await activities._apply_tag(None, {"lead_id": "L1"}, _target(), _journey_settings(), {"tag": "SA-Booked"})
    assert ref == "db:SA-Booked,marketing"
    await journey.flush(_journey_settings())
    call = journey[0]
    assert call["tags"] == ["SA-Booked", "stage:sql", "evt:demo_requested"]
    assert call["event"] == "demo_requested"
    assert call["fields"]["B2B_STAGE"] == "demo_requested" and call["fields"]["B2B_OWNER"] == "Ebrahim"
    assert json.loads(call["event_data"])["lead_id"] == 3472


async def test_registered_keeps_intake_tags_and_adds_lead_created(journey) -> None:
    await activities._apply_tag(None, {"lead_id": "L1"}, _target(), _journey_settings(), {"tag": "SA-Registered"})
    await journey.flush(_journey_settings())
    assert journey[0]["tags"] == [
        "B2B", "B2B-Sales-Academy", "form:booking", "stage:lead", "SA-Registered", "evt:lead_created"
    ]
    assert journey[0]["subscribe"] is True


async def test_deal_lost_event_with_value_and_reason(journey) -> None:
    target = _target("deal", record={"OPPORTUNITY": "45000.00", "CURRENCY_ID": "USD", "UF_CRM_LOSS": "السعر"})
    ref = await activities._marketing_event(target, _journey_settings(), {"event": "deal_lost"}, {})
    assert ref == "marketing:deal_lost"
    await journey.flush(_journey_settings())
    call = journey[0]
    assert call["tags"] == ["evt:deal_lost"] and call["event"] == "deal_lost"
    assert call["fields"]["B2B_DEAL_VALUE"] == "45000" and call["fields"]["B2B_LOSS_REASON"] == "السعر"
    data = json.loads(call["event_data"])
    assert data == {"company": "النخبة", "source": "booking_form", "deal_id": 1152, "value": "45000",
                    "currency": "USD", "owner": "Ebrahim", "reason": "السعر"}


async def test_deal_lost_respects_switch_and_test_recipients(journey) -> None:
    # Sales always reports the event; marketing applies its switch and the test-recipient filter.
    for settings in (_journey_settings(activecampaign_b2b_enabled=False), _journey_settings(crm_test_recipients="x@y.z")):
        cmd = {"workflow_id": f"crm-deal-1152-{settings.crm_test_recipients}", "step_key": "lost"}
        assert await activities._marketing_event(_target("deal"), settings, {"event": "deal_lost"}, cmd) == "marketing:deal_lost"
        await journey.flush(settings)
    assert journey == []
    no_email = activities._Target(**{**_target("deal").__dict__, "customer_email": None})
    with pytest.raises(activities._Skip, match="no_customer_email"):
        await activities._marketing_event(no_email, _journey_settings(), {"event": "deal_lost"}, {})


async def test_marketing_emails_skip_only_when_activecampaign_owns_them(monkeypatch) -> None:
    def no_bitrix():
        raise AssertionError("must skip before touching Bitrix")

    monkeypatch.setattr(activities, "_crm", no_bitrix)
    cmd = {"action": "email", "entity": "lead", "bitrix_id": 3472, "params": {"template": "nurture_2"}}
    with pytest.raises(activities._Skip, match="activecampaign_owns_marketing"):
        await activities._perform(cmd, _journey_settings(crm_marketing_emails="activecampaign"))
    # Sales emails and the default owner go on to the normal path (which needs Bitrix here).
    for template, owner in (("meeting_confirmed", "activecampaign"), ("nurture_2", "journeys")):
        with pytest.raises(AssertionError):
            await activities._perform(
                {**cmd, "params": {"template": template}}, _journey_settings(crm_marketing_emails=owner)
            )


# ------------------------------------------------------------------ forms


async def test_form_submission_sends_lead_created(monkeypatch, outbox) -> None:
    fake = FakeAC()
    row = {"submission_id": "S1", "form_key": "team-training-48h", "full_name": "Omar", "email": "omar@corp.sa",
           "phone": None, "company": "Corp", "payload_json": "{}"}
    assert await FormNotifier(None, None, _settings()).publish_marketing(row) == "queued"
    (event,) = outbox.named("sales.form_submitted")
    monkeypatch.setattr(mirror, "get_settings", lambda: _settings())

    async def sync(settings, **kwargs):
        return await sync_b2b_contact(settings, client=fake.client(), **kwargs)

    await mirror.on_form_submitted(event, sync=sync)
    assert fake.tag_names() == {"b2b", "b2b-sales-academy", "form:team-training-48h", "evt:lead_created"}
    assert fake.events[0]["event"] == "lead_created"
    assert json.loads(fake.events[0]["eventdata"]) == {"source": "form:team-training-48h", "company": "Corp"}


# ------------------------------------------------------------------ AC -> backend signals


class SignalRepo:
    def __init__(self, lead=None) -> None:
        self.lead = lead
        self.keys: set[str] = set()
        self.marks: list[tuple[str, str]] = []

    async def find_lead_by_email(self, email):
        return self.lead

    async def record_event(self, *, dedupe_key, **_):
        if dedupe_key in self.keys:
            return None
        self.keys.add(dedupe_key)
        return f"E{len(self.keys)}"

    async def mark_event(self, event_id, status, error=None):
        self.marks.append((event_id, status))


async def test_signal_creates_one_task_per_day_on_the_deal() -> None:
    performed = []

    async def perform(cmd, settings):
        performed.append(cmd)
        return "task:9"

    repo = SignalRepo({"lead_id": "L1", "bitrix_lead_id": 3472, "bitrix_deal_id": 1152})
    service = SalesSignalService(repo, _settings(), perform=perform)
    assert await service.handle("high_intent", "sara@elite.sa", {"contact[email]": "sara@elite.sa"}) == "task_created"
    assert await service.handle("high_intent", "sara@elite.sa", {}) == "duplicate"
    assert await service.handle("reengaged", "sara@elite.sa", {}) == "task_created"
    assert [c["entity"] for c in performed] == ["deal", "deal"] and performed[0]["bitrix_id"] == 1152
    assert performed[0]["action"] == "task" and "{company}" in performed[0]["params"]["title"]
    assert repo.marks == [("E1", "signalled"), ("E2", "signalled")]


async def test_signal_for_unknown_or_unsynced_contact_does_nothing() -> None:
    async def perform(cmd, settings):
        raise AssertionError("no task expected")

    assert await SalesSignalService(SignalRepo(None), _settings(), perform=perform).handle("high_intent", "x@y.z", {}) == "unknown_contact"
    repo = SignalRepo({"lead_id": "L1", "bitrix_lead_id": None, "bitrix_deal_id": None})
    assert await SalesSignalService(repo, _settings(), perform=perform).handle("high_intent", "x@y.z", {}) == "not_in_bitrix"


async def test_signal_failure_is_recorded() -> None:
    async def perform(cmd, settings):
        raise RuntimeError("bitrix down")

    repo = SignalRepo({"lead_id": "L1", "bitrix_lead_id": 3472, "bitrix_deal_id": None})
    assert await SalesSignalService(repo, _settings(), perform=perform).handle("proposal_inactive", "a@b.co", {}) == "failed"
    assert repo.marks == [("E1", "failed")]


def test_contact_email_from_ac_webhook_bodies() -> None:
    assert contact_email({"contact[email]": " sara@elite.sa "}) == "sara@elite.sa"
    assert contact_email({"contact": {"email": "a@b.co"}}) == "a@b.co"
    assert contact_email({"contact[email]": ""}) is None


@pytest.fixture
def webhook_app(monkeypatch, outbox):
    received = outbox

    monkeypatch.setattr(crm_router, "crm_ready", lambda settings: True)
    settings = SimpleNamespace(
        activecampaign_b2b_webhook_token="t" * 32, crm_enabled=True, crm_webhook_max_payload_bytes=65536
    )
    app = FastAPI()
    app.include_router(crm_router.router)
    app.dependency_overrides[get_settings] = lambda: settings
    return app, settings, received


async def test_webhook_endpoint_checks_token_signal_and_email(webhook_app) -> None:
    app, settings, received = webhook_app
    form = {"contact[email]": "sara@elite.sa", "contact[id]": "77"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as http:
        url = "/crm/webhooks/activecampaign"
        assert (await http.post(f"{url}/high_intent", data=form)).status_code == 401
        assert (await http.post(f"{url}/high_intent?token=wrong", data=form)).status_code == 401
        assert (await http.post(f"{url}/bogus?token={'t' * 32}", data=form)).status_code == 404
        no_email = await http.post(f"{url}/high_intent?token={'t' * 32}", data={"contact[id]": "1"})
        assert no_email.json() == {"status": "ignored"}
        ok = await http.post(f"{url}/high_intent?token={'t' * 32}", data=form)
        assert ok.status_code == 202 and ok.json() == {"status": "accepted"}
        (event,) = received.named("marketing.sales_signal")
        assert event.payload["signal"] == "high_intent" and event.payload["email"] == "sara@elite.sa"
        settings.activecampaign_b2b_webhook_token = None
        assert (await http.post(f"{url}/high_intent?token=x", data=form)).status_code == 503
    assert len(received.named("marketing.sales_signal")) == 1
