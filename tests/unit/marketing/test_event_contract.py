"""The sales <-> marketing event contract: vocabulary, payload, delivery and the gate."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from app.modules.integrations.domain.models import (
    CrmRecord,
    EntityKind,
    EntityRef,
    StageGroup,
)
from app.modules.marketing.domain import events as mkt_events
from app.modules.marketing.domain.intent import email_key
from app.modules.marketing.workflows import activities as mkt_activities
from app.modules.sales.domain.automation_matrix import Tag as SalesTag
from app.modules.sales.domain.signals import SALES_SIGNALS
from app.modules.sales.workflows import activities
from app.platform.events import subscriptions
from app.platform.webhooks import SUBSCRIBER as WEBHOOKS
from tests.unit.marketing import bridge
from tests.unit.sales.crm_fakes import crm_record
from tests.unit.sales.crm_fakes import user as crm_user

pytestmark = pytest.mark.anyio


def test_vocabulary_matches_on_both_sides() -> None:
    assert {t.value for t in mkt_events.Tag} <= {t.value for t in SalesTag}
    assert mkt_events.SALES_SIGNAL_KEYS == frozenset(SALES_SIGNALS)
    routes = subscriptions()
    assert routes["sales.milestone"] == ("app.modules.marketing.application.mirror:on_sales_milestone", WEBHOOKS)
    assert routes["marketing.sales_signal"] == ("app.modules.sales.application.subscribers:on_sales_signal", WEBHOOKS)
    assert "marketing.unsubscribed" in routes and "sales.form_submitted" in routes


# ------------------------------------------------------------------ sales.milestone


def _settings(**overrides):
    values = dict(
        crm_tags_field=None, crm_whatsapp_enabled=False, environment="development",
        crm_test_recipients="sara@elite.sa", crm_sendpulse_nurture_book_id=None,
        crm_loss_reason_field="UF_CRM_LOSS", crm_users="{}", crm_lead_meeting_field="UF_MEETING",
        activecampaign_b2b_enabled=True, activecampaign_b2b_base_tags="B2B", crm_marketing_emails="journeys",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class _TagRepo:
    def __init__(self, session=None) -> None:
        pass

    async def add_tag(self, **_) -> bool:
        return True


@pytest.fixture
def journey(monkeypatch):
    @asynccontextmanager
    async def session():
        yield None

    async def owner(user_id):
        return crm_user("Ebrahim")

    monkeypatch.setattr(activities, "crm_session", session)
    monkeypatch.setattr(activities, "CrmRepository", _TagRepo)
    monkeypatch.setattr(activities, "_user", owner)


def _deal_target(**overrides):
    record = crm_record("deal", {"OPPORTUNITY": "45000.00", "CURRENCY_ID": "USD", "UF_CRM_LOSS": "السعر"}, _settings())
    values = dict(
        entity="deal", bitrix_id=1152, record=record,
        lead_row={"lead_id": "L1", "bitrix_lead_id": 3472, "full_name": "سارة المطيري", "source": "booking_form",
                  "created_at": __import__("datetime").datetime(2026, 12, 1, 9, 0)},
        customer_email="sara@elite.sa", customer_phone="0551234567", customer_name="سارة", company="النخبة",
        assigned_user_id=14,
    )
    values.update(overrides)
    return activities._Target(**values)


async def test_tag_step_publishes_a_snapshot_once_per_lead_and_tag(journey, outbox) -> None:
    cmd = {"lead_id": "L1", "workflow_id": "crm-deal-1152", "step_key": "r09:tag"}
    assert await activities._apply_tag(None, cmd, _deal_target(), _settings(), {"tag": "SA-Won"}) == "db:SA-Won,marketing"
    (event,) = outbox.named("sales.milestone")
    assert event.key == "milestone:lead:L1:SA-Won"
    p = event.payload
    assert (p["tag"], p["event"], p["flags"]) == ("SA-Won", None, [])
    assert (p["lead_id"], p["entity"], p["crm_id"], p["crm_lead_id"], p["crm_deal_id"]) == ("L1", "deal", 1152, 3472, 1152)
    assert (p["owner"], p["deal_value"], p["currency"], p["loss_reason"]) == ("Ebrahim", "45000.00", "USD", "السعر")
    assert p["phone"] == "966551234567" and p["lead"]["created_at"] == "2026-12-01T09:00:00"
    # the same milestone from the other journey is the same event
    await activities._publish_milestone(_settings(), _deal_target(), cmd, key=event.key, tag="SA-Won")
    assert len(outbox.named("sales.milestone")) == 1


async def test_no_email_no_event(journey, outbox) -> None:
    ref = await activities._apply_tag(None, {"lead_id": "L1"}, _deal_target(customer_email=None), _settings(), {"tag": "SA-Won"})
    assert ref == "db:SA-Won" and outbox.events == []


class _Contacts:
    rows: dict[str, dict] = {}

    def __init__(self, session=None) -> None:
        pass

    async def upsert_marketing_contact(self, *, email_key, email, tags=None, full_name=None, company=None,
                                       lead_id=None, fields=None):
        row = _Contacts.rows.setdefault(email_key, {"email": email, "tags": [], "fields": {}, "lead_id": None})
        row["tags"] = list(dict.fromkeys([*row["tags"], *(tags or [])]))
        row["fields"].update({k: v for k, v in (fields or {}).items() if v not in (None, "")})
        row["lead_id"] = row["lead_id"] or lead_id
        row.update({k: v for k, v in (("full_name", full_name), ("company", company)) if v})
        return row["tags"]

    async def get_marketing_contact(self, key):
        return _Contacts.rows.get(key)


async def test_duplicate_flag_reaches_activecampaign_and_links_the_contact(journey, monkeypatch, outbox) -> None:
    sent = []

    async def sync(settings, **kwargs):
        sent.append(kwargs)

    _Contacts.rows = {}
    flush = bridge.install(monkeypatch, outbox, sync, repo_cls=_Contacts)
    target = _deal_target(entity="lead", bitrix_id=3472, record=crm_record("lead", {}, _settings()))
    await activities._publish_milestone(_settings(), target, {"lead_id": "L1"}, key="milestone:duplicate:lead:3472",
                                        flags=["flag:duplicate"])
    await flush(_settings())
    assert sent == [{"email": "sara@elite.sa", "tags": ["flag:duplicate"]}]
    contact = _Contacts.rows[email_key("sara@elite.sa")]
    assert contact["lead_id"] == "L1" and contact["fields"] == {"crm_lead_id": 3472}
    assert contact["full_name"] == "سارة المطيري" and contact["company"] == "النخبة"


# ------------------------------------------------------------------ the automation gate and rows


class _Crm:
    def __init__(self, records):
        self.records = records
        self.notes = []

    async def get(self, ref):
        return self.records.get((ref.kind, ref.id))

    async def add_note(self, ref, text):
        self.notes.append((ref, text))
        return "n1"


def _record(kind, group):
    return CrmRecord(ref=EntityRef(kind, "1"), stage_group=group)


async def test_gate_reads_closure_through_the_crm_port(monkeypatch) -> None:
    crm = _Crm({(EntityKind.DEAL, "1152"): _record(EntityKind.DEAL, StageGroup.LOST),
                (EntityKind.LEAD, "3472"): _record(EntityKind.LEAD, StageGroup.OPEN)})
    monkeypatch.setattr(mkt_activities, "_crm", lambda settings: crm)
    s = SimpleNamespace()
    assert await mkt_activities._crm_closed(s, {"fields": {"crm_lead_id": 3472, "crm_deal_id": 1152}}) == "deal:lost"
    assert await mkt_activities._crm_closed(s, {"fields": {"crm_lead_id": 3472}}) is None
    assert await mkt_activities._crm_closed(s, {"fields": {"crm_lead_id": 9}}) == "lead_deleted"
    assert await mkt_activities._crm_closed(s, {"fields": {}}) is None  # no CRM ids yet: never stops on a guess


async def test_gate_stops_an_unsubscribed_contact(monkeypatch) -> None:
    @asynccontextmanager
    async def session():
        yield None

    class Repo:
        def __init__(self, session=None):
            pass

        async def get_marketing_contact(self, key):
            return {"tags": ["stage:lead", "SA-Unsubscribed"], "fields": {}}

        async def intent_score(self, key, since):
            return 0

    monkeypatch.setattr(mkt_activities, "marketing_session", session)
    monkeypatch.setattr(mkt_activities, "MarketingRepository", Repo)
    monkeypatch.setattr(mkt_activities, "_settings", lambda: SimpleNamespace(
        crm_enabled=True, crm_marketing_automations_enabled=True, crm_marketing_automations="all"))
    gate = await mkt_activities.crm_marketing_gate(
        {"automation": "warm", "email": "a@b.co", "email_key": "k", "row": "w1", "action": "email", "capped": True}
    )
    assert gate == {"stop": "unsubscribed"}


async def test_signal_row_becomes_a_sales_task(monkeypatch, outbox) -> None:
    ref = await mkt_activities._perform(
        {"workflow_id": "crm-mkt-pricing_return-k", "step_key": "pricing_return:r1", "action": "marketing_signal",
         "params": {"signal": "pricing_return", "email": "sara@elite.sa", "automation": "pricing_return", "row": "r1"}},
        SimpleNamespace(),
    )
    assert ref == "signal_queued"
    (event,) = outbox.named("marketing.sales_signal")
    assert event.key == "signal:crm-mkt-pricing_return-k:pricing_return:r1"

    from app.modules.sales.application import signals as sales_signals
    from app.modules.sales.application import subscribers

    handled = []

    class Service:
        def __init__(self, repo, settings):
            pass

        async def handle(self, signal, email, payload):
            handled.append((signal, email, payload))
            return "task_created"

    @asynccontextmanager
    async def session():
        yield None

    import app.modules.sales.infrastructure.database as sales_db

    monkeypatch.setattr(sales_signals, "SalesSignalService", Service)
    monkeypatch.setattr(sales_db, "crm_session", session)
    monkeypatch.setattr(subscribers, "get_settings", lambda: SimpleNamespace(crm_enabled=True))
    await outbox.deliver("marketing.sales_signal")
    assert handled == [("pricing_return", "sara@elite.sa", {"automation": "pricing_return", "row": "r1"})]


async def test_unknown_signal_is_dropped_not_retried() -> None:
    from app.modules.sales.application.signals import SalesSignalService

    class Repo:
        async def find_lead_by_email(self, email):
            raise AssertionError("must not look up")

    assert await SalesSignalService(Repo(), SimpleNamespace()).handle("bogus", "a@b.co", {}) == "unknown_signal"


async def test_contact_snapshot_links_and_keeps_unsubscribes(monkeypatch) -> None:
    from app.modules.marketing.application import mirror
    from app.platform.events import IntegrationEvent

    @asynccontextmanager
    async def session():
        yield None

    _Contacts.rows = {}
    monkeypatch.setattr(mirror, "marketing_session", session)
    monkeypatch.setattr(mirror, "MarketingRepository", _Contacts)
    await mirror.on_contact_snapshot(IntegrationEvent("sales.contact_snapshot", "s1", {
        "email": "sara@elite.sa", "lead_id": "L1", "crm_lead_id": 3472, "crm_deal_id": None, "unsubscribed": True,
    }))
    await mirror.on_contact_snapshot(IntegrationEvent("sales.contact_snapshot", "s2", {"email": "x@y.co", "unsubscribed": False}))
    sara = _Contacts.rows[email_key("sara@elite.sa")]
    assert sara["tags"] == ["SA-Unsubscribed"] and sara["lead_id"] == "L1" and sara["fields"] == {"crm_lead_id": 3472}
    assert _Contacts.rows[email_key("x@y.co")]["tags"] == []
