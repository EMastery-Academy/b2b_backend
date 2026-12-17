"""Backend marketing automations (domain/automations.py): routing, variants, the generic
workflow on Temporal's time-skipping server, intent scoring and the start service."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from tests.unit.sales.crm_fakes import crm_record
from app.modules.marketing.application.automations import MarketingAutomations
from app.modules.marketing.domain import intent
from app.modules.marketing.domain.automations import (
    AUTOMATIONS,
    LEAD_DONE,
    Key,
    automations_for,
    enabled,
    marketing_workflow_id,
    stop_reason,
    template_keys,
    variants,
)
from app.modules.sales.domain.policies import BusinessCalendar
from app.modules.marketing.domain.unsubscribe import click_url, read_click_token
from app.modules.messaging.infrastructure.b2b_emails import SalesEmailContext, _marketing_copy
from app.modules.marketing.workflows.marketing_workflow import MarketingAutomationWorkflow

pytestmark = pytest.mark.anyio
SECRET = "s" * 40


# ------------------------------------------------------------------ domain


def test_a01_routing_by_heat():
    assert automations_for("lead_created", ["stage:lead", "time:month"]) == ["hot"]
    assert automations_for("lead_created", ["time:3months"]) == ["warm"]
    assert automations_for("lead_created", ["time:exploring", "committee:missing_dm"]) == ["exploring", "committee"]
    assert automations_for("lead_created", ["stage:lead"]) == []
    assert automations_for("deal_won", []) == ["onboarding", "expansion"]
    assert automations_for("visitor_known", []) == ["known_visitor"]
    assert automations_for("dm_invited", []) == ["dm_invite"]


def test_a06_only_for_unbooked_leads():
    assert automations_for("pricing_visit", ["stage:lead"]) == ["pricing_return"]
    assert automations_for("pricing_visit", ["stage:lead", "stage:sql"]) == []
    assert automations_for("pricing_visit", ["stage:known"]) == []


def test_variants_most_specific_first():
    w1 = AUTOMATIONS["warm"].rows[0]
    assert variants(w1, ["pain:followup", "pain:turnover", "time:3months"]) == [
        "mkt_warm_1_followup",
        "mkt_warm_1_turnover",
        "mkt_warm_1",
    ]
    assert variants(w1, []) == ["mkt_warm_1"]
    assert variants(AUTOMATIONS["warm"].rows[2], ["pain:followup"]) == ["mkt_warm_3"]


def test_stop_reasons():
    warm = AUTOMATIONS["warm"]
    assert stop_reason(warm, ["stage:lead"], 10) is None
    assert stop_reason(warm, ["stage:lead", "stage:sql"], 0) == "tag:stage:sql"
    assert stop_reason(warm, ["stage:lead"], 60) == "goal:high_intent"
    assert stop_reason(AUTOMATIONS["onboarding"], ["stage:customer"], 99) is None
    assert stop_reason(AUTOMATIONS["known_visitor"], ["stage:known", "stage:lead"], 0) == "tag:stage:lead"


def test_switches():
    assert not enabled("warm", False, "all")
    assert enabled("warm", True, "all")
    assert enabled("warm", True, "hot, warm")
    assert not enabled("exploring", True, "hot,warm")
    assert not enabled("warm", True, "")


def test_ids_and_keys_are_stable():
    key = intent.email_key(" Someone@Example.com ")
    assert key == intent.email_key("someone@example.com") and len(key) == 64
    assert marketing_workflow_id("warm", key) == f"crm-mkt-warm-{key[:24]}"
    assert marketing_workflow_id("pricing_return", key, "202612").endswith("-202612")
    keys = template_keys()
    assert len(keys) == len(set(keys)) and all(k.startswith("mkt_") for k in keys)
    assert {a.then for a in AUTOMATIONS.values() if a.then} <= set(AUTOMATIONS)
    # every lead nurture ends once the lead books
    for key_ in (Key.HOT, Key.WARM, Key.EXPLORING, Key.COMMITTEE, Key.PRICING_RETURN):
        assert LEAD_DONE <= AUTOMATIONS[key_].stop_tags


def test_intent_points():
    assert intent.points_for("visited_pricing") == 10
    assert intent.points_for("pricing_click_growth") == 15
    assert intent.points_for("phone_click") == 0
    assert intent.scored(["visited_ai", "visited_ai", "compare_click", "mql"]) == [("visited_ai", 5), ("mql", 20)]


def test_click_token_round_trip_and_forgery():
    url = click_url("https://api.example.com", SECRET, "k" * 64, "https://business.example.com/?a=1", "mkt_warm_1")
    token = url.split("t=", 1)[1]
    assert read_click_token(SECRET, token) == {"k": "k" * 64, "u": "https://business.example.com/?a=1", "t": "mkt_warm_1"}
    assert read_click_token("x" * 40, token) is None
    assert read_click_token(SECRET, token[:-2] + "00") is None
    # no secret: plain link, never a broken one
    assert click_url("https://api", None, "k", "https://x.example/", "t") == "https://x.example/"


def test_marketing_copy_fills_placeholders():
    ctx = SalesEmailContext(
        recipient_name="سارة",
        company="شركة النخبة",
        reply_url="https://book.example/",
        extra={"content": {"subject": "{name}، خطوة لـ {company}", "lines": ["دعاك {invited_by} {unknown}", "{"]},
               "invited_by": "أحمد"},
    )
    message = _marketing_copy(ctx)
    assert message.subject == "سارة، خطوة لـ شركة النخبة"
    texts = [line for block in message.blocks if block["type"] == "text" for line in block["lines"]]
    assert texts == ["دعاك أحمد ", "{"]
    assert [block["type"] for block in message.blocks] == ["salutation", "text", "signature"]  # no link of its own: reply only


# ------------------------------------------------------------------ workflow (time-skipping)


class Contact:
    """What the gate and the steps see for one contact."""

    def __init__(self, *, tags=(), intent_score=0, cap_rows=()):
        self.tags = list(tags)
        self.intent = intent_score
        self.cap_rows = set(cap_rows)  # rows whose first gate answers "already mailed today"
        self.steps: list[tuple[str, str, dict, datetime]] = []
        self.gates: list[tuple[str, str | None]] = []
        self.started: list[dict] = []
        self.runs: list[dict] = []
        self.on_step: dict = {}

    def activities(self):
        contact = self

        @activity.defn(name="crm_marketing_gate")
        async def gate(cmd: dict) -> dict:
            automation = AUTOMATIONS[cmd["automation"]]
            reason = stop_reason(automation, contact.tags, contact.intent)
            contact.gates.append((cmd["row"], reason))
            if reason:
                return {"stop": reason}
            if cmd["row"] in contact.cap_rows:
                contact.cap_rows.discard(cmd["row"])
                return {"wait_until": (activity.info().current_attempt_scheduled_time + timedelta(days=1)).isoformat()}
            return {"tags": list(contact.tags), "intent": contact.intent}

        @activity.defn(name="crm_step")
        async def step(cmd: dict) -> dict:
            contact.steps.append((cmd["step_key"], cmd["action"], cmd["params"], activity.info().current_attempt_scheduled_time))
            hook = contact.on_step.get(cmd["step_key"])
            if hook:
                hook(contact)
            return {"status": "succeeded"}

        @activity.defn(name="crm_marketing_run")
        async def run(cmd: dict) -> None:
            contact.runs.append(cmd)

        @activity.defn(name="crm_start_marketing")
        async def start(cmd: dict) -> str:
            contact.started.append(cmd)
            return "started"

        return [gate, step, run, start]


def _spec(automation: str, anchor: datetime) -> dict:
    return {
        "automation": automation,
        "email": "lead@example.com",
        "email_key": intent.email_key("lead@example.com"),
        "lead_id": str(uuid.uuid4()),
        "anchor": anchor.isoformat(),
        "time_scale": 1.0,
    }


async def _run(contact: Contact, automation: str) -> tuple[str, datetime]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        queue = f"crm-mkt-{uuid.uuid4()}"
        async with Worker(env.client, task_queue=queue, workflows=[MarketingAutomationWorkflow], activities=contact.activities()):
            anchor = (await env.get_current_time()).astimezone(UTC)
            handle = await env.client.start_workflow(
                MarketingAutomationWorkflow.run, _spec(automation, anchor), id=f"crm-mkt-test-{uuid.uuid4()}", task_queue=queue
            )
            return await handle.result(), anchor


async def test_warm_sends_six_variants_then_hands_over_to_exploring():
    contact = Contact(tags=["stage:lead", "time:3months", "pain:followup", "sector:retail", "role:gm"])
    result, anchor = await _run(contact, "warm")
    assert result == "completed"
    assert [k for k, _, _, _ in contact.steps] == [f"warm:w{i}" for i in range(1, 7)]
    assert contact.steps[0][2]["templates"] == ["mkt_warm_1_followup", "mkt_warm_1"]
    assert contact.steps[1][2]["templates"] == ["mkt_warm_2_retail", "mkt_warm_2"]
    assert contact.steps[3][2]["templates"] == ["mkt_warm_4_gm", "mkt_warm_4"]
    assert all(action == "marketing_email" for _, action, _, _ in contact.steps)
    calendar = BusinessCalendar()
    for (_, _, _, when), row in zip(contact.steps, AUTOMATIONS["warm"].rows):
        due = calendar.next_open(anchor + row.offset)
        assert abs(when - due) < timedelta(minutes=1)
    assert contact.started == [{"automation": "exploring", "email": "lead@example.com", "lead_id": contact.steps[0][2]["lead_id"]}]
    assert contact.runs[-1]["status"] == "completed"


async def test_booking_stops_the_nurture_at_the_next_row():
    contact = Contact(tags=["stage:lead", "time:3months"])
    contact.on_step["warm:w2"] = lambda c: c.tags.append("stage:sql")
    result, _ = await _run(contact, "warm")
    assert result == "stopped:tag:stage:sql"
    assert [k for k, _, _, _ in contact.steps] == ["warm:w1", "warm:w2"]
    assert contact.started == []  # no handover to exploring
    assert contact.runs[-1]["status"] == "stopped" and contact.runs[-1]["detail"] == "tag:stage:sql"


async def test_intent_goal_ends_exploring():
    contact = Contact(tags=["stage:lead", "time:exploring"])
    contact.on_step["exploring:e1"] = lambda c: setattr(c, "intent", 65)
    result, _ = await _run(contact, "exploring")
    assert result == "stopped:goal:high_intent"
    assert [k for k, _, _, _ in contact.steps] == ["exploring:e1"]


async def test_daily_cap_defers_a_row_to_the_next_day():
    contact = Contact(tags=["stage:known"], cap_rows={"k1"})
    result, anchor = await _run(contact, "known_visitor")
    assert result == "completed"
    k1 = next(when for k, _, _, when in contact.steps if k == "known_visitor:k1")
    assert k1 - BusinessCalendar().next_open(anchor + timedelta(days=2)) >= timedelta(hours=20)
    assert [row for row, _ in contact.gates].count("k1") == 2


async def test_a06_signal_then_email():
    contact = Contact(tags=["stage:lead"])
    result, _ = await _run(contact, "pricing_return")
    assert result == "completed"
    assert [(k, a) for k, a, _, _ in contact.steps] == [
        ("pricing_return:p1", "marketing_signal"),
        ("pricing_return:p2", "marketing_email"),
    ]
    assert contact.steps[0][2]["signal"] == "pricing_return"


async def test_expansion_branches_on_plan():
    contact = Contact(tags=["stage:customer", "plan:lead"])
    await _run(contact, "expansion")
    assert contact.steps[0][2]["templates"] == ["mkt_expansion_lead", "mkt_expansion"]


# ------------------------------------------------------------------ start service + intent


class FakeRepo:
    def __init__(self):
        self.contacts: dict[str, dict] = {}
        self.signals: list[tuple[str, str, int, object]] = []
        self.runs: dict[str, dict] = {}

    async def upsert_marketing_contact(self, *, email_key, email, tags=None, full_name=None, company=None, lead_id=None, fields=None):
        row = self.contacts.setdefault(email_key, {"email_key": email_key, "email": email, "tags": [], "lead_id": None,
                                                   "intent_alerted_at": None, "fields": {}})
        row["tags"] = list(dict.fromkeys([*row["tags"], *(tags or [])]))
        row["lead_id"] = row["lead_id"] or lead_id
        return row["tags"]

    async def get_marketing_contact(self, email_key):
        return self.contacts.get(email_key)

    async def record_signal(self, *, email_key, signal, points, ksa_day, detail=None):
        if any(s[:2] == (email_key, signal) and s[3] == ksa_day for s in self.signals):
            return False
        self.signals.append((email_key, signal, points, ksa_day))
        return True

    async def intent_score(self, email_key, since):
        return sum(p for k, _, p, _ in self.signals if k == email_key)

    async def mark_intent_alert(self, email_key, at):
        self.contacts[email_key]["intent_alerted_at"] = at

    async def upsert_marketing_run(self, workflow_id, **values):
        self.runs[workflow_id] = values


class FakeStarter:
    def __init__(self, fail=False):
        self.fail = fail
        self.started: list[tuple[str, dict]] = []

    async def start_marketing(self, workflow_id, spec):
        if self.fail:
            raise RuntimeError("temporal down")
        self.started.append((workflow_id, spec))
        return workflow_id


class FakeSignals:
    """Stands in for publish_sales_signal (the marketing.sales_signal event)."""

    def __init__(self):
        self.calls = []

    async def __call__(self, signal, email, payload, *, key=None):
        self.calls.append((signal, email, payload))
        return 1


def _settings(**overrides):
    values = {
        "crm_enabled": True,
        "crm_marketing_automations_enabled": True,
        "crm_marketing_automations": "all",
        "crm_time_scale": 1.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def test_record_routes_and_starts_once_per_contact():
    repo, starter = FakeRepo(), FakeStarter()
    service = MarketingAutomations(repo, _settings(), starter)
    lead_id = str(uuid.uuid4())
    started = await service.record(email="a@b.co", tags=["stage:lead", "time:3months"], event="lead_created", lead_id=lead_id)
    key = intent.email_key("a@b.co")
    assert started == [f"crm-mkt-warm-{key[:24]}"]
    assert starter.started[0][1]["lead_id"] == lead_id
    assert repo.runs[started[0]]["automation"] == "warm"


async def test_allowlist_and_lead_only_rules():
    repo, starter = FakeRepo(), FakeStarter()
    service = MarketingAutomations(repo, _settings(crm_marketing_automations="known_visitor"), starter)
    assert await service.record(email="a@b.co", tags=["time:month"], event="lead_created", lead_id="x") == []
    assert await service.record(email="v@b.co", tags=["stage:known"], event="visitor_known") != []
    # lead-only automation without a lead is not started
    service = MarketingAutomations(FakeRepo(), _settings(), starter)
    assert await service.record(email="n@b.co", tags=["time:month"], event="lead_created") == []


async def test_switched_off_does_nothing():
    repo = FakeRepo()
    service = MarketingAutomations(repo, _settings(crm_marketing_automations_enabled=False), FakeStarter())
    assert await service.record(email="a@b.co", tags=["time:month"], event="lead_created", lead_id="x") == []
    assert repo.contacts == {}


async def test_failed_start_is_kept_for_the_reconciler():
    repo = FakeRepo()
    service = MarketingAutomations(repo, _settings(), FakeStarter(fail=True))
    assert await service.record(email="a@b.co", tags=["time:month"], event="lead_created", lead_id="x") == []
    (row,) = repo.runs.values()
    assert row["status"] == "pending_start" and row["automation"] == "hot"


async def test_intent_alert_and_pricing_return():
    repo, starter, signals = FakeRepo(), FakeStarter(), FakeSignals()
    service = MarketingAutomations(repo, _settings(), starter, signals)
    await service.record(email="a@b.co", tags=["stage:lead"], lead_id="lead-1")
    # behaviour flags count once, however often the page re-sends them
    assert await service.signals(email="a@b.co", codes=["pricing_click_growth", "faq_qiwa"]) == 25
    assert await service.signals(email="a@b.co", codes=["pricing_click_growth", "faq_qiwa"]) == 25
    assert signals.calls == []
    # back on /pricing: A06 starts, and 25 + 10 + 20 crosses the alert line
    score = await service.signals(email="a@b.co", codes=["mql"], daily=["visited_pricing"])
    assert score == 55
    assert [wid.split("-")[2] for wid, _ in starter.started] == ["pricing_return"]
    assert [c[0] for c in signals.calls] == ["high_intent"]
    # once per 30 days
    await service.signals(email="a@b.co", codes=["video_watched"])
    assert len(signals.calls) == 1


async def test_unknown_contacts_are_not_scored():
    service = MarketingAutomations(FakeRepo(), _settings(), FakeStarter(), FakeSignals())
    assert await service.signals(email="who@b.co", codes=["mql"]) is None


# ------------------------------------------------------------------ hooks in the journeys and the visitor endpoint

from contextlib import asynccontextmanager

from app.modules.marketing.application import mirror
from app.modules.marketing.application.visitors import KnownVisitorService
from app.modules.marketing.workflows import activities as mkt_activities
from app.modules.sales.workflows import activities
from tests.unit.marketing.test_segmentation import _row
from tests.unit.marketing.test_segmentation import _settings as _seg_settings


class HookRepo(FakeRepo):
    """FakeRepo shared across sessions (activities open a new one per call)."""

    shared: "HookRepo | None" = None

    def __new__(cls, session=None):
        return cls.shared

    def __init__(self, session=None):  # the shared instance keeps its state
        pass

    async def add_tag(self, **_):
        return True

    async def stage_map(self, entity):
        return {}


@pytest.fixture
def hooked(monkeypatch, outbox):
    repo = object.__new__(HookRepo)
    FakeRepo.__init__(repo)  # HookRepo.__init__ is a no-op
    HookRepo.shared = repo
    starter = FakeStarter()

    @asynccontextmanager
    async def session():
        yield None

    async def fake_sync(settings, **kwargs):
        return "contact:1"

    async def fake_user(user_id):
        return None

    async def get_starter(settings=None):
        return starter

    import app.modules.marketing.infrastructure.temporal as temporal_module

    monkeypatch.setattr(activities, "crm_session", session)
    monkeypatch.setattr(activities, "CrmRepository", HookRepo)
    monkeypatch.setattr(activities, "_user", fake_user)
    monkeypatch.setattr(mirror, "marketing_session", session)
    monkeypatch.setattr(mirror, "MarketingRepository", HookRepo)
    monkeypatch.setattr(mirror, "_sync_b2b_contact", fake_sync)
    monkeypatch.setattr(temporal_module, "get_marketing_starter", get_starter)

    async def tag(target, settings, tag_name):
        """The journey's tag step, then the outbox delivering its sales.milestone to marketing."""
        ref = await activities._apply_tag(None, {"lead_id": "L1"}, target, settings, {"tag": tag_name})
        monkeypatch.setattr(mirror, "get_settings", lambda: settings)
        await outbox.deliver()
        return ref

    return repo, starter, tag


def _hook_settings(**overrides):
    values = dict(crm_enabled=True, crm_marketing_automations_enabled=True, crm_marketing_automations="all", crm_time_scale=1.0)
    values.update(overrides)
    return _seg_settings(**values)


def _lead_target(record=None):
    return activities._Target(
        entity="lead", bitrix_id=3472, record=crm_record("lead", record or {}, _hook_settings()), lead_row=_row(),
        customer_email="sara@elite.sa", customer_phone="0551234567", customer_name="سارة", company="النخبة",
        assigned_user_id=14,
    )


async def test_intake_routes_the_lead_and_the_invited_decision_maker(hooked):
    repo, starter, tag = hooked
    await tag(_lead_target(), _hook_settings(), "SA-Registered")
    started = {spec["automation"]: spec for _, spec in starter.started}
    assert set(started) == {"hot", "dm_invite"}  # _row(): time:month + an invited decision maker
    assert started["hot"]["email"] == "sara@elite.sa" and started["hot"]["lead_id"] == "L1"
    assert started["dm_invite"]["email"] == "ceo@elite.sa" and started["dm_invite"]["lead_id"] is None
    lead = repo.contacts[intent.email_key("sara@elite.sa")]
    assert {"SA-Registered", "stage:lead", "stage:mql", "time:month", "evt:lead_created", "form:booking"} <= set(lead["tags"])
    invitee = repo.contacts[intent.email_key("ceo@elite.sa")]
    assert {"invite:dm", "evt:dm_invited"} <= set(invitee["tags"])
    assert ("mql" in {s[1] for s in repo.signals})


async def test_booking_scores_and_tells_the_invitee(hooked):
    repo, starter, tag = hooked
    settings = _hook_settings()
    await tag(_lead_target(), settings, "SA-Registered")
    target = _lead_target(record={"UF_MEETING": "2026-12-10T10:00:00+03:00"})
    await tag(target, settings, "SA-Booked")
    assert "stage:sql" in repo.contacts[intent.email_key("sara@elite.sa")]["tags"]
    assert "demo_requested" in {s[1] for s in repo.signals}
    assert [spec["automation"] for _, spec in starter.started][-1] == "dm_booked"


async def test_hook_is_silent_when_switched_off(hooked):
    repo, starter, tag = hooked
    settings = _hook_settings(crm_marketing_automations_enabled=False)
    assert "marketing" in await tag(_lead_target(), settings, "SA-Registered")
    # The contact is linked to its lead (the visitor endpoint needs it), nothing else happens.
    (contact,) = repo.contacts.values()
    assert contact["tags"] == [] and contact["lead_id"] == "L1" and starter.started == []


async def test_known_visitor_starts_and_page_visits_score(hooked):
    repo, starter, _ = hooked
    settings = _hook_settings()
    service = KnownVisitorService(repo, settings, sync=lambda *a, **k: None, automations=MarketingAutomations(repo, settings, starter))

    async def no_sync(settings, **kwargs):
        return None

    service._sync = no_sync
    assert await service.handle({"email": "v@elite.sa", "source": "hero", "behavior": ["video_watched"]}) == "visitor_synced"
    assert [spec["automation"] for _, spec in starter.started] == ["known_visitor"]
    assert await service.handle({"email": "v@elite.sa", "source": "page", "page": "/pricing"}) == "page_scored"
    assert await service.handle({"email": "nobody@elite.sa", "source": "page", "page": "/pricing"}) in (
        "page_unknown_contact", "skipped",
    )
    assert sorted(s[1] for s in repo.signals) == ["video_watched", "visited_pricing"]


# ------------------------------------------------------------------ the email step


def _mail_settings(**overrides):
    values = dict(
        environment="development", crm_test_recipients="sara@elite.sa", crm_unsubscribe_secret=SECRET,
        api_public_base_url="https://api.example.com", crm_landing_form_url="https://business.example.com/#booking",
        crm_email_provider="sendpulse", crm_video_links="{}",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class MailRepo:
    template: dict | None = None
    marked: list = []

    def __init__(self, session=None):
        pass

    async def ready_template(self, keys):
        return MailRepo.template if MailRepo.template and MailRepo.template["template_key"] in keys else None

    async def get_marketing_contact(self, key):
        return {"full_name": "سارة المطيري", "company": "النخبة", "fields": {}, "tags": []}

    async def mark_marketing_email(self, key, at):
        MailRepo.marked.append(key)


@pytest.fixture
def mail(monkeypatch):
    @asynccontextmanager
    async def session():
        yield None

    sent = []

    async def send(settings, to_email, key, ctx):
        sent.append((to_email, key, ctx))
        return "sendpulse-email:1"

    from app.modules.messaging.application import b2b_email

    MailRepo.template, MailRepo.marked = None, []
    monkeypatch.setattr(mkt_activities, "marketing_session", session)
    monkeypatch.setattr(mkt_activities, "MarketingRepository", MailRepo)
    async def no_documents(keys):
        return {}

    monkeypatch.setattr(b2b_email, "send_via_sendpulse", send)
    monkeypatch.setattr(b2b_email, "published_documents", no_documents)
    return sent


def _mail_params(**extra):
    return {"email": "sara@elite.sa", "email_key": intent.email_key("sara@elite.sa"), "automation": "warm",
            "row": "w1", "templates": ["mkt_warm_1_followup", "mkt_warm_1"], "capped": True, **extra}


async def test_email_without_ready_copy_is_skipped(mail):
    with pytest.raises(mkt_activities._Skip, match="copy_missing:mkt_warm_1"):
        await mkt_activities._marketing_email(_mail_settings(), _mail_params())
    assert mail == []


VARIANT = "mkt_warm_1" + "_followup"


async def test_email_uses_the_variant_and_tracks_the_click(mail):
    MailRepo.template = {"template_key": VARIANT, "subject": "{name}، المتابعة", "lines": ["سطر"],
                         "heading": None, "button_label": None, "button_url": None}
    ref = await mkt_activities._marketing_email(_mail_settings(), _mail_params())
    assert ref == "sendpulse-email:1"
    (to, sent_template, ctx), = mail
    assert to == "sara@elite.sa" and sent_template == VARIANT and ctx.recipient_name == "سارة"
    assert ctx.reply_url.startswith("https://api.example.com/api/v1/crm/r?t=")
    assert read_click_token(SECRET, ctx.reply_url.split("t=", 1)[1])["u"].startswith("https://business.example.com/")
    assert ctx.unsubscribe_url and MailRepo.marked == [intent.email_key("sara@elite.sa")]


async def test_published_studio_document_beats_the_copy_and_tracks_its_links(mail, monkeypatch):
    """Email studio: a published document for the variant wins over the base key's ready copy."""
    from app.modules.messaging.application import b2b_email

    MailRepo.template = {"template_key": "mkt_warm_1", "subject": "نسخة", "lines": ["سطر"],
                         "heading": None, "button_label": None, "button_url": None}

    async def published(keys):
        return {VARIANT: {"schema_version": 1, "meta": {"subject": "من الاستوديو"}, "theme": {},
                          "blocks": [{"type": "button", "label": "احجز", "url": "https://business.example.com/x"}]}}

    monkeypatch.setattr(b2b_email, "published_documents", published)
    await mkt_activities._marketing_email(_mail_settings(), _mail_params())
    (_, sent_template, ctx), = mail
    assert sent_template == VARIANT and ctx.link_wrap is not None
    tracked = ctx.link_wrap("https://business.example.com/x")
    assert read_click_token(SECRET, tracked.split("t=", 1)[1])["u"] == "https://business.example.com/x"


async def test_copy_wins_when_it_is_more_specific_than_the_document(mail, monkeypatch):
    from app.modules.messaging.application import b2b_email

    MailRepo.template = {"template_key": VARIANT, "subject": "نسخة", "lines": ["سطر"],
                         "heading": None, "button_label": None, "button_url": None}

    async def published(keys):
        return {"mkt_warm_1": {"schema_version": 1, "meta": {"subject": "عام"}, "theme": {}, "blocks": [{"type": "rule"}]}}

    monkeypatch.setattr(b2b_email, "published_documents", published)
    await mkt_activities._marketing_email(_mail_settings(), _mail_params())
    (_, sent_template, ctx), = mail
    assert sent_template == VARIANT and ctx.link_wrap is None


async def test_email_respects_test_recipients(mail):
    with pytest.raises(mkt_activities._Skip, match="not_in_test_recipients"):
        await mkt_activities._marketing_email(_mail_settings(), _mail_params(email="other@x.co"))
