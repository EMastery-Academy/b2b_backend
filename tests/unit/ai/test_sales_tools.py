"""AI tools for leads, pipeline and CRM records: registration, manual tags, Sales Academy scoping."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

import app.ai.toolkit.crm  # noqa: F401 - registers tools
import app.ai.toolkit.crm_stages  # noqa: F401
import app.ai.toolkit.stage_automations  # noqa: F401
import app.ai.toolkit.whatsapp  # noqa: F401
import app.ai.toolkit.leads  # noqa: F401
import app.ai.toolkit.pipeline  # noqa: F401
from app.ai.toolkit.base import TOOLKIT, AiAdmin, ToolContext
from app.core.errors import NotFoundError, ValidationError
from app.core.mcp.toolkit import Risk, run_tool
from app.modules.identity.domain.scopes import (
    CRM_READ,
    CRM_WRITE,
    INTEGRATIONS_ADMIN,
    MARKETING_WRITE,
    SALES_READ,
    SALES_WRITE,
)
from app.modules.integrations.domain.conventions import ORIGINATOR_ID
from app.modules.integrations.domain.models import (
    CrmRecord,
    CrmUser,
    EntityKind,
    EntityRef,
    Pipeline,
)
from app.modules.sales.application.admin_crm import (
    LeadTagService,
    OutOfScopeError,
    SalesAcademyCrm,
    check_manual_tag,
)

pytestmark = pytest.mark.anyio

OURS = ("leads.", "pipeline.", "crm.")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --------------------------------------------------------------------------- registration


def test_tools_registered_with_scopes_matching_the_routes() -> None:
    ours = {name: item for name, item in TOOLKIT.items() if name.startswith(OURS)}
    assert len(ours) == 41
    stage_admin = {"crm.stage_create", "crm.stage_update", "crm.stage_delete", "crm.pipeline_create",
                   "crm.pipeline_rename"}
    for name, item in ours.items():
        assert item.scopes, name
        if name in stage_admin:
            expected = (INTEGRATIONS_ADMIN,)
        elif name.startswith("crm."):
            expected = (CRM_WRITE,) if item.risk is not Risk.READ else (CRM_READ, CRM_WRITE)
        else:
            expected = (SALES_WRITE,) if item.risk is not Risk.READ else (SALES_READ, SALES_WRITE)
        assert item.scopes == expected, name
    assert TOOLKIT["leads.tag_remove"].risk is Risk.DESTRUCTIVE
    assert TOOLKIT["leads.tag_remove"].capability == "destructive"
    assert TOOLKIT["leads.tag_add"].risk is Risk.WRITE and TOOLKIT["leads.tag_add"].capability is None
    assert TOOLKIT["leads.journey_stop"].risk is Risk.DESTRUCTIVE
    assert TOOLKIT["crm.move"].risk is Risk.WRITE and TOOLKIT["crm.mark_no_answer"].risk is Risk.WRITE
    assert TOOLKIT["leads.sync_from_crm"].risk is Risk.WRITE
    assert TOOLKIT["crm.stage_delete"].risk is Risk.DESTRUCTIVE
    assert TOOLKIT["crm.stage_delete"].capability == "destructive"
    for name in ("crm.update_record", "crm.update_contact", "crm.convert_lead", "crm.move_pipeline",
                 "crm.stage_create", "crm.stage_update", "crm.pipeline_create", "crm.pipeline_rename"):
        assert TOOLKIT[name].risk is Risk.WRITE, name
    assert TOOLKIT["crm.permissions"].risk is Risk.READ and TOOLKIT["crm.fields"].risk is Risk.READ
    assert TOOLKIT["stage_automations.attach"].scopes == (MARKETING_WRITE,)
    assert TOOLKIT["stage_automations.attach"].risk is Risk.WRITE
    assert TOOLKIT["stage_automations.list"].risk is Risk.READ


def test_reference_resources_and_prompts_registered() -> None:
    from app.ai.mcp.prompts import PROMPTS
    from app.ai.mcp.resources import EXTRA

    uris = {resource.uri for resource in EXTRA}
    assert {"b2b://reference/tags", "b2b://reference/segments", "b2b://reference/stages",
            "b2b://reference/stage-automations", "b2b://reference/bitrix-permissions",
            "b2b://reference/messages"} <= uris
    assert {"investigate-lead", "weekly-pipeline-review"} <= {prompt.name for prompt in PROMPTS}
    tags = next(r for r in EXTRA if r.uri == "b2b://reference/tags").reader()
    assert "SA-Booked" in tags and "time:month" in tags and "plan:start" in tags


# --------------------------------------------------------------------------- manual tags


@pytest.mark.parametrize("tag", ["SA-Booked", "sa-won", "time:month", "plan:start", "role:gm", "evt:deal_won",
                                 "form:booking", "stage:mql", "beh:pricing", "nocolon", "Bad Tag:x", "a:" + "x" * 61])
def test_system_and_malformed_tags_are_refused(tag: str) -> None:
    with pytest.raises(ValidationError):
        check_manual_tag(tag)


def test_manual_tag_is_normalised() -> None:
    assert check_manual_tag(" Campaign:Ramadan ") == "campaign:ramadan"


class FakeRepo:
    def __init__(self, lead: dict | None = None, *, by_bitrix=None, by_deal=None, executions=None) -> None:
        self.lead = lead
        self.tags: dict[str, list[str]] = {}
        self.by_bitrix = by_bitrix or {}
        self.by_deal = by_deal or {}
        self.executions = executions or {}

    async def get_lead(self, lead_id):
        return self.lead if self.lead and str(self.lead["lead_id"]) == str(lead_id) else None

    async def tags_for(self, subject_key):
        return list(self.tags.get(subject_key, []))

    async def add_tag(self, *, subject_key, tag, **_):
        bucket = self.tags.setdefault(subject_key, [])
        if tag in bucket:
            return False
        bucket.append(tag)
        return True

    async def remove_tag(self, *, subject_key, tag):
        bucket = self.tags.get(subject_key, [])
        if tag not in bucket:
            return False
        bucket.remove(tag)
        return True

    async def get_lead_by_bitrix(self, bitrix_id):
        return self.by_bitrix.get(bitrix_id)

    async def get_lead_by_deal(self, bitrix_deal_id):
        return self.by_deal.get(bitrix_deal_id)

    async def get_execution(self, workflow_id):
        return self.executions.get(workflow_id)


def _lead(**extra) -> dict:
    return {"lead_id": uuid4(), "email": "buyer@example.com", "phone": "966500000000", "full_name": "Buyer",
            "company": "Acme", "bitrix_lead_id": 11, "bitrix_deal_id": None, **extra}


def _settings(category=None):
    return SimpleNamespace(crm_deal_category_id=category, crm_manager_user_id=None)


async def test_adding_a_tag_queues_the_marketing_milestone(outbox) -> None:
    lead = _lead()
    repo = FakeRepo(lead)
    service = LeadTagService(repo, _settings())
    first = await service.add(lead["lead_id"], "campaign:ramadan")
    again = await service.add(lead["lead_id"], "campaign:ramadan")
    assert first["created"] and first["marketing"]
    assert not again["created"] and not again["marketing"]
    (event,) = outbox.named("sales.milestone")
    assert event.payload["tag"] == "campaign:ramadan"
    assert event.payload["email"] == "buyer@example.com"
    assert event.payload["lead_id"] == str(lead["lead_id"])


async def test_removing_a_tag_and_unknown_lead() -> None:
    lead = _lead()
    repo = FakeRepo(lead)
    service = LeadTagService(repo, _settings())
    await service.add(lead["lead_id"], "campaign:ramadan")
    assert (await service.remove(lead["lead_id"], "campaign:ramadan"))["removed"]
    with pytest.raises(NotFoundError):
        await service.remove(lead["lead_id"], "campaign:ramadan")
    with pytest.raises(NotFoundError):
        await service.add(uuid4(), "campaign:ramadan")


# --------------------------------------------------------------------------- tag_remove two steps


def _ctx(*, capabilities=frozenset({"destructive"})) -> ToolContext:
    admin = AiAdmin(UUID(int=1), "admin@example.com", "Admin", "active", frozenset({"*"}))
    return ToolContext(admin=admin, session=None, secret="test-secret", token_scopes=frozenset({"*"}),
                       capabilities=capabilities)


@pytest.fixture
def fake_crm_db(monkeypatch):
    import app.ai.toolkit.leads as leads_module
    import app.modules.sales.infrastructure.repositories as repositories

    repo = FakeRepo(_lead())

    @asynccontextmanager
    async def fake_db():
        yield None

    monkeypatch.setattr(leads_module, "crm_db", fake_db)
    monkeypatch.setattr(repositories, "CrmRepository", lambda session: repo)
    return repo


async def test_tag_remove_needs_a_dry_run_then_the_confirm_token(fake_crm_db, outbox) -> None:
    lead_id = str(fake_crm_db.lead["lead_id"])
    ctx = _ctx()
    added = await run_tool(TOOLKIT, ctx, "leads.tag_add", {"lead_id": lead_id, "tag": "campaign:ramadan"})
    assert added.ok and added.data["created"]

    no_token = await run_tool(TOOLKIT, _ctx(), "leads.tag_remove",
                              {"lead_id": lead_id, "tag": "campaign:ramadan", "dry_run": False})
    assert not no_token.ok and no_token.error["code"] == "confirm_required"

    dry = await run_tool(TOOLKIT, _ctx(), "leads.tag_remove", {"lead_id": lead_id, "tag": "campaign:ramadan"})
    assert dry.ok and dry.data["dry_run"]
    assert fake_crm_db.tags[f"lead:{lead_id}"] == ["campaign:ramadan"]

    done = await run_tool(TOOLKIT, _ctx(), "leads.tag_remove", {
        "lead_id": lead_id, "tag": "campaign:ramadan", "dry_run": False, "confirm_token": dry.data["confirm_token"]})
    assert done.ok and done.data["removed"]
    assert fake_crm_db.tags[f"lead:{lead_id}"] == []


async def test_tag_remove_needs_the_destructive_capability(fake_crm_db) -> None:
    outcome = await run_tool(TOOLKIT, _ctx(capabilities=frozenset()), "leads.tag_remove",
                             {"lead_id": str(fake_crm_db.lead["lead_id"]), "tag": "campaign:ramadan"})
    assert not outcome.ok and outcome.error["code"] == "capability_required"


async def test_tag_add_refuses_system_tags(fake_crm_db) -> None:
    outcome = await run_tool(TOOLKIT, _ctx(), "leads.tag_add",
                             {"lead_id": str(fake_crm_db.lead["lead_id"]), "tag": "SA-Won"})
    assert not outcome.ok and outcome.error["code"] == "invalid_input"


# --------------------------------------------------------------------------- Sales Academy scope


def _rec(kind: str, rid: str, **extra) -> CrmRecord:
    return CrmRecord(ref=EntityRef(EntityKind(kind), rid), **extra)


class FakeCrm:
    name = "fake"

    def __init__(self, records: list[CrmRecord], deals_by_lead=None) -> None:
        self.records = {(r.ref.kind.value, r.ref.id): r for r in records}
        self.deals_by_lead = deals_by_lead or {}
        self.notes: list[tuple] = []
        self.tasks: list = []

    async def get(self, ref):
        return self.records.get((ref.kind.value, ref.id))

    async def deals_for_lead(self, lead_id):
        return self.deals_by_lead.get(lead_id, [])

    async def list_deals(self, *, pipeline, statuses, limit=50):
        return [r for (kind, _), r in self.records.items() if kind == "deal"
                and (pipeline is None or r.pipeline == pipeline)]

    async def get_user(self, user_id):
        return CrmUser(id=user_id, name="Rep")

    async def add_note(self, ref, text):
        self.notes.append((ref, text))
        return "n1"

    async def add_task(self, task):
        self.tasks.append(task)
        return "t1"

    async def list_pipelines(self):
        return [Pipeline(id="0", name="Closing"), Pipeline(id="7", name="Other campaign")]

    async def list_stages(self, kind, pipeline=None):
        return []

    def record_url(self, ref):
        return f"https://crm.example/{ref.kind.value}/{ref.id}"


def _crm(records, *, category=None, repo=None, **kwargs) -> tuple[SalesAcademyCrm, FakeCrm]:
    fake = FakeCrm(records, **kwargs)
    return SalesAcademyCrm(repo or FakeRepo(), fake, _settings(category)), fake


async def test_leads_in_scope_by_originator_source_or_our_row() -> None:
    records = [
        _rec("lead", "1", originator=ORIGINATOR_ID),
        _rec("lead", "2", source_description="B2B Sales Academy — fallback"),
        _rec("lead", "3"),
        _rec("lead", "4", source_description="Another campaign"),
    ]
    service, _ = _crm(records, repo=FakeRepo(by_bitrix={3: {"lead_id": "x"}}))
    for rid in ("1", "2", "3"):
        view = await service.get("lead", rid)
        assert view["ref"]["id"] == rid and "raw" not in view and view["url"].endswith(f"/lead/{rid}")
    with pytest.raises(OutOfScopeError):
        await service.get("lead", "4")
    with pytest.raises(NotFoundError):
        await service.get("lead", "99")


async def test_deals_follow_the_pinned_pipeline() -> None:
    records = [_rec("deal", "10", pipeline="0"), _rec("deal", "11", pipeline="7")]
    service, _ = _crm(records, category=0)
    assert (await service.get("deal", "10"))["ref"]["id"] == "10"
    with pytest.raises(OutOfScopeError):
        await service.get("deal", "11")
    assert [d["ref"]["id"] for d in await service.list_deals()] == ["10"]


async def test_without_a_pipeline_only_deals_converted_from_our_leads() -> None:
    records = [_rec("deal", "20", lead_id="3"), _rec("deal", "21", lead_id="4"), _rec("deal", "22")]
    service, _ = _crm(records, repo=FakeRepo(by_bitrix={3: {"lead_id": "x"}}, by_deal={22: {"lead_id": "y"}}))
    assert {d["ref"]["id"] for d in await service.list_deals()} == {"20", "22"}
    with pytest.raises(OutOfScopeError):
        await service.get("deal", "21")


async def test_writes_refuse_other_campaigns_and_contacts_need_their_deal() -> None:
    records = [_rec("lead", "4", source_description="Another campaign"), _rec("deal", "10", pipeline="0",
               contact_id="55", assignee_id="14"), _rec("contact", "55"), _rec("contact", "56")]
    service, fake = _crm(records, category=0)
    with pytest.raises(OutOfScopeError):
        await service.add_note("lead", "4", "hello")
    assert fake.notes == []
    assert (await service.add_note("deal", "10", "متابعة"))["note_id"] == "n1"
    task = await service.add_task("deal", "10", title="اتصل بالعميل")
    assert task["assignee_id"] == "14" and fake.tasks[0].links[0].id == "10"
    assert (await service.contact("55", deal_id="10"))["ref"]["id"] == "55"
    with pytest.raises(OutOfScopeError):
        await service.contact("56", deal_id="10")


def test_rest_routes_are_served() -> None:
    from app.main import app

    spec = app.openapi()["paths"]  # routers are included lazily: read the served paths from the spec
    paths = {(method.upper(), path) for path, item in spec.items() for method in item}
    for expected in [
        ("POST", "/api/v1/admin/crm/leads/{lead_id}/tags"),
        ("DELETE", "/api/v1/admin/crm/leads/{lead_id}/tags/{tag}"),
        ("GET", "/api/v1/admin/crm/bitrix/{entity}/{entity_id}"),
        ("GET", "/api/v1/admin/crm/bitrix/leads/{lead_id}/deals"),
        ("GET", "/api/v1/admin/crm/bitrix/contacts/{contact_id}"),
        ("GET", "/api/v1/admin/crm/bitrix/deals"),
        ("GET", "/api/v1/admin/crm/bitrix/pipelines"),
        ("GET", "/api/v1/admin/crm/bitrix/stages"),
        ("GET", "/api/v1/admin/crm/bitrix/users/{user_id}"),
        ("POST", "/api/v1/admin/crm/bitrix/{entity}/{entity_id}/notes"),
        ("POST", "/api/v1/admin/crm/bitrix/{entity}/{entity_id}/tasks"),
    ]:
        assert expected in paths, expected
