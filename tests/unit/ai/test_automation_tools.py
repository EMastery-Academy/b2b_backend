"""AI tools for automations, flows, WhatsApp, forms, company pages, site config, settings, catalog, team."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID

import pytest

import app.ai.toolkit.automations  # noqa: F401 - registers tools
import app.ai.toolkit.catalog  # noqa: F401
import app.ai.toolkit.flows as flow_tools
import app.ai.toolkit.forms  # noqa: F401
import app.ai.toolkit.pages  # noqa: F401
import app.ai.toolkit.runtime_settings as settings_tools
import app.ai.toolkit.site  # noqa: F401
import app.ai.toolkit.team as team_tools
import app.ai.toolkit.whatsapp  # noqa: F401
from app.ai.toolkit.base import TOOLKIT, AiAdmin, ToolContext, ToolError
from app.core.mcp.toolkit import Risk, run_tool
from app.modules.identity.domain.scopes import (
    CATALOG_WRITE,
    FLOWS_PUBLISH,
    IDENTITY_ADMIN,
    INTEGRATIONS_ADMIN,
    MARKETING_READ,
    MARKETING_WRITE,
    SALES_WRITE,
)
from app.modules.marketing.application.flow_builder import FlowBuildError, Trigger, build_graph
from app.modules.marketing.domain import flows

pytestmark = pytest.mark.anyio

GROUPS = ("automations.", "flows.", "whatsapp.", "forms.", "pages.", "site.", "settings.", "catalog.", "team.", "journeys.")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _ctx(scopes=frozenset({"*"}), capabilities=frozenset({"publish", "destructive"})) -> ToolContext:
    admin = AiAdmin(UUID(int=1), "admin@example.com", "Admin", "active", frozenset(scopes))
    return ToolContext(admin=admin, session=None, secret="test-secret", token_scopes=frozenset({"*"}),
                       capabilities=capabilities)


# --------------------------------------------------------------------------- registration


def test_tools_registered_with_scopes_and_risks() -> None:
    ours = {name: item for name, item in TOOLKIT.items() if name.startswith(GROUPS)}
    assert len(ours) == 80  # incl. 10 needs-analysis page tools, 4 WhatsApp text and template tools and 9 journey tools
    for name, item in ours.items():
        assert item.scopes, name
        assert item.description, name
    assert TOOLKIT["flows.publish"].scopes == (FLOWS_PUBLISH,)
    assert TOOLKIT["flows.publish"].risk is Risk.PUBLISH and TOOLKIT["flows.publish"].capability == "publish"
    assert TOOLKIT["flows.create_from_segment"].scopes == (MARKETING_WRITE,)
    assert TOOLKIT["flows.list"].scopes == (MARKETING_READ, MARKETING_WRITE)
    assert TOOLKIT["automations.set_switches"].scopes == (INTEGRATIONS_ADMIN,)
    assert TOOLKIT["settings.update"].risk is Risk.PUBLISH
    assert TOOLKIT["site.config_save"].risk is Risk.PUBLISH
    assert TOOLKIT["pages.create"].scopes == (SALES_WRITE,)
    assert TOOLKIT["whatsapp.template_save"].scopes == (SALES_WRITE,)
    assert TOOLKIT["whatsapp.template_save"].risk is Risk.WRITE
    for name in ("automations.cancel_run", "pages.revoke", "pages.needs_form_reset", "catalog.unpublish", "whatsapp.template_delete", "team.invite", "team.update",
                 "team.api_key_revoke"):
        assert TOOLKIT[name].risk is Risk.DESTRUCTIVE, name
    assert TOOLKIT["catalog.company_save"].scopes == (CATALOG_WRITE,)
    assert {TOOLKIT[n].scopes for n in ("team.users", "team.invite", "team.update")} == {(IDENTITY_ADMIN,)}
    # never offered over MCP: API key creation and secret writes
    assert "team.api_key_create" not in TOOLKIT
    assert not [name for name in TOOLKIT if name.startswith("settings.") and "secret" in name]


def test_flow_reference_and_prompt_registered() -> None:
    from app.ai.mcp.prompts import PROMPTS
    from app.ai.mcp.resources import EXTRA

    reference = next(r for r in EXTRA if r.uri == "b2b://reference/flows")
    text = reference.reader()
    assert "send_email" in text and "S03" in text and '"nodes": 80' in text
    prompt = next(p for p in PROMPTS if p.name == "build-automation-from-segment")
    assert "flows.create_from_segment" in prompt.template.format(segment="S03", goal="x")


def test_from_trigger_route_exists() -> None:
    from app.modules.marketing.presentation import flow_router

    routes = {(route.path, tuple(sorted(route.methods))) for route in flow_router.router.routes}
    assert ("/admin/crm/flows/from-trigger", ("POST",)) in routes


# --------------------------------------------------------------------------- from_trigger


def test_segment_trigger_builds_a_valid_flow_a_sample_contact_gets_through() -> None:
    trigger = Trigger("segment", "S03")
    graph = build_graph(trigger, [
        {"type": "send_email", "template_key": "warm_intro"},
        {"type": "wait", "amount": 2, "unit": "days"},
        {"type": "add_tag", "tag": "campaign:warm"},
    ])
    issues = flows.validate(graph, emails=["warm_intro"], whatsapp=[])
    assert flows.errors(issues) == []
    simulation = flows.simulate(graph, tags=trigger.sample_tags(), is_lead=True, events=trigger.sample_events(),
                                email_key="sim")
    assert simulation["ok"] and simulation["ended"] not in ("not_admitted", "step_limit")
    trigger_props = graph["nodes"][0]["props"]
    assert trigger_props["require_tags"] == ["time:3months"] and "flag:duplicate" in trigger_props["exit_tags"]


def test_tag_trigger_and_unknown_email_is_an_error() -> None:
    graph = build_graph(Trigger("tag", "campaign:ramadan"), [{"type": "send_email", "template_key": "missing"}])
    assert flows.errors(flows.validate(graph, emails=["other"], whatsapp=[]))


@pytest.mark.parametrize("code", ["S12", "S99"])
def test_segments_that_cannot_trigger_are_refused(code: str) -> None:
    with pytest.raises(FlowBuildError):
        build_graph(Trigger("segment", code), [{"type": "wait", "amount": 1, "unit": "days"}])


def test_unknown_step_type_is_refused() -> None:
    with pytest.raises(FlowBuildError):
        build_graph(Trigger("tag", "campaign:x"), [{"type": "condition"}])


async def test_from_trigger_service_refuses_errors_before_saving(monkeypatch) -> None:
    from app.modules.marketing.application import flow_builder

    created: list[str] = []

    class Repo:
        def __init__(self, session) -> None:
            pass

        async def create(self, flow_id, **kwargs) -> None:
            created.append(flow_id)

    async def no_emails(session):
        return []

    monkeypatch.setattr(flow_builder, "FlowRepository", Repo)
    monkeypatch.setattr(flow_builder, "email_choices", no_emails)
    monkeypatch.setattr(flow_builder, "sales_whatsapp_templates", lambda: [])
    builder = flow_builder.FlowBuilder(session=None)
    with pytest.raises(FlowBuildError) as caught:
        await builder.from_trigger(name="x", trigger=Trigger("segment", "S03"), by="t",
                                   steps=[{"type": "send_email", "template_key": "nope"}])
    assert caught.value.issues and created == []
    built = await builder.from_trigger(name="x", trigger=Trigger("segment", "S03"), by="t",
                                       steps=[{"type": "wait", "amount": 1, "unit": "days"}])
    assert built.flow_id == created[0] and built.simulation["ok"]


# --------------------------------------------------------------------------- publish needs confirm


@pytest.fixture
def fake_flow(monkeypatch):
    from app.modules.marketing.presentation import flow_router

    published: list[int] = []
    flow = {"flow_id": "abcdef123456", "name": "Warm", "status": "draft", "draft_revision": 3,
            "published_version": None, "daily_cap": 500, "issues": [],
            "draft": {"nodes": [{"id": "trigger", "type": "trigger", "props": {"on": "tag_added"}}]}}

    @asynccontextmanager
    async def session():
        yield None

    async def get_flow(*, flow_id, _, session):
        return flow

    async def publish_flow(*, flow_id, body, admin, session):
        published.append(body.base_revision)
        return flow_router.PublishOut(published_version=1)

    monkeypatch.setattr(flow_tools, "_session", session)
    monkeypatch.setattr(flow_router, "get_flow", get_flow)
    monkeypatch.setattr(flow_router, "publish_flow", publish_flow)
    return SimpleNamespace(flow=flow, published=published)


async def test_publish_needs_a_confirm_token(fake_flow) -> None:
    args = {"flow_id": "abcdef123456"}
    no_token = await run_tool(TOOLKIT, _ctx(), "flows.publish", {**args, "dry_run": False})
    assert not no_token.ok and no_token.error["code"] == "confirm_required"
    assert fake_flow.published == []

    dry = await run_tool(TOOLKIT, _ctx(), "flows.publish", args)
    assert dry.ok and dry.data["confirm_token"] and fake_flow.published == []

    fake_flow.flow["draft_revision"] = 4  # someone edited the draft after the dry run
    stale = await run_tool(TOOLKIT, _ctx(), "flows.publish",
                           {**args, "dry_run": False, "confirm_token": dry.data["confirm_token"]})
    assert not stale.ok and fake_flow.published == []

    fake_flow.flow["draft_revision"] = 3
    done = await run_tool(TOOLKIT, _ctx(), "flows.publish",
                          {**args, "dry_run": False, "confirm_token": dry.data["confirm_token"]})
    assert done.ok and fake_flow.published == [3]


async def test_publish_needs_flows_publish_and_the_capability(fake_flow) -> None:
    writer = await run_tool(TOOLKIT, _ctx(scopes={MARKETING_WRITE}), "flows.publish", {"flow_id": "abcdef123456"})
    assert not writer.ok and writer.error["code"] == "forbidden"
    no_cap = await run_tool(TOOLKIT, _ctx(capabilities=frozenset()), "flows.publish", {"flow_id": "abcdef123456"})
    assert not no_cap.ok and no_cap.error["code"] == "capability_required"


async def test_publish_dry_run_gives_no_token_while_the_draft_has_errors(fake_flow) -> None:
    fake_flow.flow["issues"] = [{"level": "error", "message": "no steps"}]
    dry = await run_tool(TOOLKIT, _ctx(), "flows.publish", {"flow_id": "abcdef123456"})
    assert dry.ok and dry.data["confirm_token"] is None and dry.data["errors"]


# --------------------------------------------------------------------------- settings never leak secrets

SECRET = "sk-live-not-for-models"


@pytest.fixture
def fake_settings(monkeypatch):
    overview = {"store": "db", "groups": [{"id": "crm", "label": "CRM", "entries": [
        {"key": "CRM_MARKETING_AUTOMATIONS_ENABLED", "secret": False, "value": True, "default": True,
         "is_set": True, "source": "env"},
        {"key": "BREVO_API_KEY", "secret": True, "value": SECRET, "default": SECRET, "is_set": True,
         "source": "env"},
    ]}]}
    updates: list[dict] = []

    class Service:
        async def overview(self):
            return overview

        async def update_values(self, values, *, actor):
            updates.append(values)
            return {"updated": sorted(values), "restart_required": []}

    monkeypatch.setattr(settings_tools, "service", lambda ctx: Service())
    monkeypatch.setattr(settings_tools, "_enabled", lambda: None)
    return updates


async def test_settings_list_masks_secrets(fake_settings) -> None:
    outcome = await run_tool(TOOLKIT, _ctx(), "settings.list", {})
    assert outcome.ok
    assert SECRET not in repr(outcome.data)
    secret = next(e for g in outcome.data["groups"] for e in g["entries"] if e["key"] == "BREVO_API_KEY")
    assert secret["value"] is None and secret["default"] is None and secret["is_set"] is True


async def test_settings_update_refuses_secrets_and_needs_confirm(fake_settings) -> None:
    refused = await run_tool(TOOLKIT, _ctx(), "settings.update", {"values": {"BREVO_API_KEY": "x"}})
    assert not refused.ok and refused.error["code"] == "forbidden" and SECRET not in repr(refused.error)

    values = {"CRM_MARKETING_AUTOMATIONS_ENABLED": False}
    no_token = await run_tool(TOOLKIT, _ctx(), "settings.update", {"values": values, "dry_run": False})
    assert not no_token.ok and no_token.error["code"] == "confirm_required" and fake_settings == []
    dry = await run_tool(TOOLKIT, _ctx(), "settings.update", {"values": values})
    assert dry.ok and dry.data["changes"][0]["from"] is True
    done = await run_tool(TOOLKIT, _ctx(), "settings.update",
                          {"values": values, "dry_run": False, "confirm_token": dry.data["confirm_token"]})
    assert done.ok and fake_settings == [values]


# --------------------------------------------------------------------------- team: never beyond what you hold


def test_team_cannot_grant_scopes_the_caller_lacks() -> None:
    ctx = _ctx(scopes={IDENTITY_ADMIN, MARKETING_READ})
    assert team_tools.check_grantable(ctx, [MARKETING_READ]) == [MARKETING_READ]
    with pytest.raises(ToolError) as caught:
        team_tools.check_grantable(ctx, [MARKETING_WRITE])
    assert caught.value.code == "forbidden"
    with pytest.raises(ToolError):
        team_tools.check_grantable(ctx, ["nope:read"])


async def test_team_update_refuses_own_account() -> None:
    outcome = await run_tool(TOOLKIT, _ctx(), "team.update",
                             {"admin_user_id": str(UUID(int=1)), "scopes": ["*"]})
    assert not outcome.ok and outcome.error["code"] == "forbidden"
