"""AI tools for emails, segment campaigns and ActiveCampaign: registration, dry runs never send,
exclusions, the outside-production recipient filter and the confirm step. No real AC/Resend/Temporal."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import httpx
import pytest

import app.ai.toolkit  # noqa: F401 - registers the toolkit (and its prompts) in order
import app.ai.toolkit.activecampaign as ac_tools
import app.ai.toolkit.campaigns  # noqa: F401
import app.ai.toolkit.emails as email_tools
from app.ai.toolkit.base import TOOLKIT, AiAdmin, ToolContext
from app.core.config import get_settings
from app.core.mcp.toolkit import Risk, run_tool
from app.modules.integrations.infrastructure.activecampaign.client import ActiveCampaignClient, allowed
from app.modules.sales.application import outreach
from app.modules.sales.application.outreach import AudienceFilters, EmailOutreachService, campaign_keys

pytestmark = pytest.mark.anyio

KEY = campaign_keys()[0]
OURS = ("emails.", "campaigns.", "activecampaign.")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _settings(environment: str = "development", recipients: str = "ok@example.com"):
    return get_settings().model_copy(update={"environment": environment, "crm_test_recipients": recipients,
                                             "crm_campaign_daily_cap": 2})


def _ctx(*, capabilities=frozenset({"finance", "publish"})) -> ToolContext:
    admin = AiAdmin(UUID(int=1), "admin@example.com", "Admin", "active", frozenset({"*"}))
    return ToolContext(admin=admin, session=None, secret="test-secret", token_scopes=frozenset({"*"}),
                       capabilities=capabilities)


def _lead(email: str, **extra) -> dict:
    return {"lead_id": uuid4(), "email": email, "full_name": "Lead", "company": "Co", **extra}


class Runner:
    def __init__(self) -> None:
        self.cmds: list[dict] = []

    async def __call__(self, cmd: dict) -> dict:
        self.cmds.append(cmd)
        return {"status": "succeeded", "ref": "msg-1"}


class Starter:
    def __init__(self) -> None:
        self.started: list[tuple[str, dict]] = []

    async def start_email_campaign(self, campaign_id: str, spec: dict) -> str:
        self.started.append((campaign_id, spec))
        return f"crm-campaign-{campaign_id}"


class Marketing:
    def __init__(self) -> None:
        self.events: list[tuple[str, str]] = []

    async def track_event(self, email: str, event: str, data: str) -> bool:
        self.events.append((email, event))
        return True


@pytest.fixture
def world(monkeypatch):
    """Audience, tags and services faked at the module boundary."""
    state = {
        "leads": [
            _lead("ok@example.com"),
            _lead("OK@example.com"),  # duplicate
            _lead("unsub@example.com"),
            _lead("bounce@example.com"),
            _lead("other@example.com"),  # not a test recipient outside production
            _lead(""),
            _lead("vip@example.com"),
        ],
        "tagged": {"unsub@example.com": {"SA-Unsubscribed"}, "bounce@example.com": {"SA-Bounced"},
                   "vip@example.com": {"vip:keep-out"}},
        "settings": _settings(recipients="ok@example.com,unsub@example.com,bounce@example.com,vip@example.com"),
        "runner": Runner(), "starter": Starter(), "marketing": Marketing(),
    }

    async def fake_audience(session, filters):
        return state["leads"]

    async def fake_tagged(session, tags):
        return {email: found & set(tags) for email, found in state["tagged"].items()}

    @asynccontextmanager
    async def fake_session():
        yield None

    def service(session):
        return EmailOutreachService(session, state["settings"], step_runner=state["runner"],
                                    starter=state["starter"], marketing=state["marketing"])

    monkeypatch.setattr(outreach, "resolve_audience", fake_audience)
    monkeypatch.setattr(outreach, "_tagged_emails", fake_tagged)
    monkeypatch.setattr(email_tools, "_crm_session", fake_session)
    monkeypatch.setattr(email_tools, "outreach_service", service)
    return state


# --------------------------------------------------------------------------- registration


def test_tools_registered_with_risk_and_scopes() -> None:
    ours = {name: item for name, item in TOOLKIT.items() if name.startswith(OURS)}
    assert len(ours) == 19
    for name, item in ours.items():
        assert item.scopes, name
    assert TOOLKIT["campaigns.send_to_segment"].risk is Risk.FINANCE
    assert TOOLKIT["campaigns.send_to_segment"].capability == "finance"
    assert TOOLKIT["campaigns.send_to_segment"].scopes == ("campaigns:send",)
    assert TOOLKIT["emails.publish"].capability == "publish"
    assert TOOLKIT["emails.send_to_lead"].risk is Risk.WRITE and TOOLKIT["emails.send_to_lead"].scopes == ("sales:write",)
    assert TOOLKIT["activecampaign.add_to_automation"].scopes == ("marketing:write",)
    assert "integrations:read" in TOOLKIT["activecampaign.contact"].scopes
    for name in ("emails.list", "emails.get", "emails.preview", "campaigns.runs", "campaigns.audience_preview",
                 "activecampaign.status", "activecampaign.automations"):
        assert TOOLKIT[name].risk is Risk.READ, name


def test_segment_campaign_prompt_registered() -> None:
    from app.ai.mcp.prompts import PROMPTS

    prompt = next(p for p in PROMPTS if p.name == "segment-email-campaign")
    assert "dry_run=true" in prompt.template and "confirm_token" in prompt.template


# --------------------------------------------------------------------------- campaign plan


async def test_exclusions_and_outside_prod_filter(world) -> None:
    plan = await email_tools.outreach_service(None).plan_campaign(
        KEY, AudienceFilters(segment="S01", exclude_tags=["vip:keep-out"]))
    summary = plan.summary()
    assert summary["matched"] == 7
    assert [r["email"] for r in plan.recipients] == ["ok@example.com"]
    assert summary["excluded"] == {"no_email": 1, "duplicate_email": 1, "unsubscribed": 1, "bounced": 1,
                                   "excluded_tag": 1, "not_in_test_recipients": 1}
    assert len(summary["sample"]) == 1 and summary["sample"][0].endswith("@example.com")
    assert "ok@example.com" not in summary["sample"]


async def test_production_sends_to_everyone_not_excluded(world) -> None:
    world["settings"] = _settings(environment="production", recipients="")
    plan = await email_tools.outreach_service(None).plan_campaign(KEY, AudienceFilters(tag="SA-Hot"))
    assert sorted(r["email"] for r in plan.recipients) == ["ok@example.com", "other@example.com", "vip@example.com"]
    assert plan.summary()["deferred_by_daily_cap"] == 1  # cap 2


async def test_campaign_needs_a_filter_and_a_marketing_email(world) -> None:
    no_filter = await run_tool(TOOLKIT, _ctx(), "campaigns.audience_preview", {"template_key": KEY, "audience": {}})
    assert not no_filter.ok and no_filter.error["code"] in {"validation_failed", "invalid_input"}
    transactional = await run_tool(TOOLKIT, _ctx(), "campaigns.audience_preview",
                                   {"template_key": "booking_confirmed_zzz", "audience": {"tag": "SA-Hot"}})
    assert not transactional.ok


# --------------------------------------------------------------------------- send_to_segment


async def test_segment_dry_run_never_sends_and_confirm_starts_once(world) -> None:
    args = {"template_key": KEY, "audience": {"segment": "S03"}, "campaign_id": "dec-hot-leads"}
    dry = await run_tool(TOOLKIT, _ctx(), "campaigns.send_to_segment", args)
    assert dry.ok and dry.data["dry_run"] and dry.data["sendable"] == 2
    assert dry.data["confirm_token"]
    assert world["starter"].started == [] and world["runner"].cmds == []

    missing = await run_tool(TOOLKIT, _ctx(), "campaigns.send_to_segment", {**args, "dry_run": False})
    assert not missing.ok and missing.error["code"] == "confirm_required"
    assert world["starter"].started == []

    done = await run_tool(TOOLKIT, _ctx(), "campaigns.send_to_segment",
                          {**args, "dry_run": False, "confirm_token": dry.data["confirm_token"]})
    assert done.ok and done.data["started"]
    assert [c for c, _ in world["starter"].started] == ["dec-hot-leads"]
    spec = world["starter"].started[0][1]
    assert spec["template"] == KEY and spec["filters"]["segment"] == "S03" and spec["daily_cap"] == 2
    assert world["runner"].cmds == []  # the workflow sends, not the tool
    assert done.changes and done.changes[0]["action"] == "crm.email_campaign_started"


async def test_segment_token_is_void_when_the_audience_changes(world) -> None:
    args = {"template_key": KEY, "audience": {"segment": "S03"}, "campaign_id": "dec-hot-leads"}
    dry = await run_tool(TOOLKIT, _ctx(), "campaigns.send_to_segment", args)
    world["leads"].append(_lead("new@example.com"))
    world["settings"] = _settings(recipients="ok@example.com,new@example.com")
    stale = await run_tool(TOOLKIT, _ctx(), "campaigns.send_to_segment",
                           {**args, "dry_run": False, "confirm_token": dry.data["confirm_token"]})
    assert not stale.ok and stale.error["code"] == "invalid_input"
    assert world["starter"].started == []


async def test_segment_send_needs_the_finance_capability(world) -> None:
    outcome = await run_tool(TOOLKIT, _ctx(capabilities=frozenset()), "campaigns.send_to_segment",
                             {"template_key": KEY, "audience": {"tag": "x"}, "campaign_id": "abc"})
    assert not outcome.ok and outcome.error["code"] == "capability_required"


# --------------------------------------------------------------------------- send_to_lead


async def test_send_to_lead_dry_run_then_confirm(world) -> None:
    args = {"key": KEY, "email": "ok@example.com"}
    dry = await run_tool(TOOLKIT, _ctx(), "emails.send_to_lead", args)
    assert dry.ok and dry.data["will_send"] and dry.data["to"] != "ok@example.com"
    assert world["runner"].cmds == []

    missing = await run_tool(TOOLKIT, _ctx(), "emails.send_to_lead", {**args, "dry_run": False})
    assert not missing.ok and missing.error["code"] == "confirm_required"
    assert world["runner"].cmds == []

    done = await run_tool(TOOLKIT, _ctx(), "emails.send_to_lead",
                          {**args, "dry_run": False, "confirm_token": dry.data["confirm_token"]})
    assert done.ok and done.data["status"] == "succeeded"
    assert len(world["runner"].cmds) == 1
    cmd = world["runner"].cmds[0]
    assert cmd["action"] == "campaign_email" and cmd["params"]["email"] == "ok@example.com"
    assert world["marketing"].events == [("ok@example.com", "b2b_email_sent")]


async def test_send_to_lead_with_a_bitrix_record_uses_the_lead_timeline(world, monkeypatch) -> None:
    lead = _lead("ok@example.com", bitrix_deal_id=42)

    async def fake_lead(self, lead_id):
        return lead

    monkeypatch.setattr(EmailOutreachService, "_lead", fake_lead)
    args = {"key": KEY, "lead_id": str(lead["lead_id"])}
    dry = await run_tool(TOOLKIT, _ctx(), "emails.send_to_lead", args)
    assert dry.data["crm_record"] == "deal:42"
    done = await run_tool(TOOLKIT, _ctx(), "emails.send_to_lead",
                          {**args, "dry_run": False, "confirm_token": dry.data["confirm_token"]})
    assert done.ok
    cmd = world["runner"].cmds[0]
    assert cmd["action"] == "email" and cmd["workflow_id"] == f"crm-lead-{lead['lead_id']}"
    assert cmd["entity"] == "deal" and cmd["bitrix_id"] == 42


@pytest.mark.parametrize(("email", "reason"), [
    ("other@example.com", "not_in_test_recipients"),
    ("unsub@example.com", "unsubscribed"),
    ("bounce@example.com", "bounced"),
])
async def test_blocked_recipients_get_no_token_and_never_send(world, email, reason) -> None:
    dry = await run_tool(TOOLKIT, _ctx(), "emails.send_to_lead", {"key": KEY, "email": email})
    assert dry.ok and not dry.data["will_send"] and reason in dry.data["blocked"]
    assert dry.data["confirm_token"] is None
    result = await email_tools.outreach_service(None).send_to_lead(KEY, email=email)
    assert result["status"] == "skipped"
    assert world["runner"].cmds == []


# --------------------------------------------------------------------------- ActiveCampaign


class FakeAcApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/3")
        self.calls.append((request.method, path))
        if (request.method, path) == ("GET", "/contacts"):
            email = request.url.params.get("email")
            found = [{"id": "77", "email": email, "firstName": "A"}] if email == "known@example.com" else []
            return httpx.Response(200, json={"contacts": found})
        if (request.method, path) == ("GET", "/contacts/77/contactTags"):
            return httpx.Response(200, json={"contactTags": [{"tag": "5"}, {"tag": "6"}]})
        if request.method == "GET" and path.startswith("/tags/"):
            tag_id = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"tag": {"id": tag_id, "tag": {"5": "B2B", "6": "SA-Hot"}[tag_id]}})
        if (request.method, path) == ("GET", "/contacts/77/contactAutomations"):
            return httpx.Response(200, json={"contactAutomations": [{"automation": "3", "status": "1",
                                                                     "adddate": "2026-12-01"}]})
        if (request.method, path) == ("GET", "/automations"):
            return httpx.Response(200, json={"automations": [{"id": "3", "name": "Welcome", "status": "1"},
                                                             {"id": "4", "name": "Nurture", "status": "1"}]})
        if (request.method, path) == ("GET", "/lists"):
            return httpx.Response(200, json={"lists": [{"id": "11", "name": "B2B"}]})
        if (request.method, path) == ("POST", "/contactAutomations"):
            body = json.loads(request.content)
            assert body == {"contactAutomation": {"contact": "77", "automation": "4"}}
            return httpx.Response(201, json={"contactAutomation": {"id": "900"}})
        return httpx.Response(404)

    def client(self) -> ActiveCampaignClient:
        return ActiveCampaignClient("https://acct.api-us1.com", "secret-key",
                                    transport=httpx.MockTransport(self.handler), requests_per_second=1000)


def test_contact_reads_need_an_exact_email() -> None:
    assert not allowed("GET", "/contacts")
    assert not allowed("GET", "/contacts", {"email": ""})
    assert allowed("GET", "/contacts", {"email": "a@b.co"})
    assert allowed("GET", "/contacts/12/contactAutomations") and allowed("POST", "/contactAutomations")
    assert not allowed("DELETE", "/contactAutomations/1")


async def test_client_reads() -> None:
    client = FakeAcApi().client()
    assert (await client.get_contact("KNOWN@example.com"))["id"] == "77"
    assert await client.get_contact("nobody@example.com") is None
    assert await client.contact_tags("77") == ["B2B", "SA-Hot"]
    assert (await client.contact_automations("77"))[0]["automation_id"] == "3"
    assert [a["name"] for a in await client.automations()] == ["Welcome", "Nurture"]
    assert await client.lists() == [{"id": "11", "name": "B2B"}]
    assert await client.add_to_automation("77", "4") == "900"


@pytest.fixture
def ac_api(monkeypatch):
    from app.modules.marketing.application.activecampaign_admin import ActiveCampaignAdmin

    api = FakeAcApi()
    monkeypatch.setattr(ac_tools, "admin", lambda: ActiveCampaignAdmin(get_settings(), client=api.client()))
    return api


async def test_contact_tool_returns_tags_and_named_automations(ac_api) -> None:
    out = await run_tool(TOOLKIT, _ctx(), "activecampaign.contact", {"email": "known@example.com"})
    assert out.ok and out.data["tags"] == ["B2B", "SA-Hot"]
    assert out.data["automations"][0]["name"] == "Welcome"
    missing = await run_tool(TOOLKIT, _ctx(), "activecampaign.contact", {"email": "nobody@example.com"})
    assert not missing.ok and missing.error["code"] == "not_found"


async def test_add_to_automation_needs_the_confirm_step(ac_api) -> None:
    args = {"email": "known@example.com", "automation_id": "4"}
    dry = await run_tool(TOOLKIT, _ctx(), "activecampaign.add_to_automation", args)
    assert dry.ok and dry.data["automation"]["name"] == "Nurture" and dry.data["already_in_automation"] == []
    assert ("POST", "/contactAutomations") not in ac_api.calls

    missing = await run_tool(TOOLKIT, _ctx(), "activecampaign.add_to_automation", {**args, "dry_run": False})
    assert not missing.ok and missing.error["code"] == "confirm_required"
    assert ("POST", "/contactAutomations") not in ac_api.calls

    done = await run_tool(TOOLKIT, _ctx(), "activecampaign.add_to_automation",
                          {**args, "dry_run": False, "confirm_token": dry.data["confirm_token"]})
    assert done.ok and done.data["contact_automation_id"] == "900"
    assert ac_api.calls.count(("POST", "/contactAutomations")) == 1


async def test_unknown_automation_is_refused(ac_api) -> None:
    out = await run_tool(TOOLKIT, _ctx(), "activecampaign.add_to_automation",
                         {"email": "known@example.com", "automation_id": "99"})
    assert not out.ok and out.error["code"] == "not_found"
