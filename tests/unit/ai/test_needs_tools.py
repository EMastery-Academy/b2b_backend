"""MCP tools + resources for needs-analysis pages (app/ai/toolkit/needs.py), over a fake admin router."""

from __future__ import annotations

import base64
import copy
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import HTTPException

import app.ai.toolkit.needs as needs_tools
from app.ai.toolkit.base import TOOLKIT, AiAdmin, ToolContext
from app.core.mcp.toolkit import Risk, run_tool
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.sales.domain import needs_form
from app.modules.sales.presentation import needs_admin_router as real

pytestmark = pytest.mark.anyio
HASH = "nr1AYw7gLMvD"
BRAND = "47270824-8A02-42FE-B2EB-9ABD4ACEB7BC"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _ctx(capabilities=frozenset({"destructive"})) -> ToolContext:
    admin = AiAdmin(UUID(int=1), "admin@example.com", "Admin", "active", frozenset({"*"}))
    return ToolContext(admin=admin, session=None, secret="test-secret", token_scopes=frozenset({"*"}),
                       capabilities=capabilities)


class FakeRouter:
    """The needs admin routes, in memory (same shapes and HTTP errors)."""

    PageConfigIn = real.PageConfigIn
    RepIn = real.RepIn
    TemplateIn = real.TemplateIn
    BrandIn = real.BrandIn

    def __init__(self) -> None:
        self.page = {"hash": HASH, "kind": "needs", "company": "ساسكو", "slug": "sasco", "url": "https://x/sasco",
                     "bitrix_deal_id": None, "revision": 3, "revoked_at": None, "views": 2, "rep": {},
                     "brand": {"brand_id": BRAND}, "needs": {"form": needs_form.default_template(),
                                                             "copy": needs_form.default_copy()}}
        self.template = {"doc": needs_form.default_template(), "revision": 0, "custom": False}
        self.brand = {"brand_id": BRAND, "company": "ساسكو", "revision": 1, "primary": "#009DA0"}
        self.reopened = False
        self.logo = None

    @staticmethod
    def _who(admin) -> str:
        return f"admin:{admin.email}"

    async def get_page_config(self, *, page_hash, _, session, settings):
        if page_hash != HASH:
            raise HTTPException(404, {"code": "not_found"})
        return copy.deepcopy(self.page)

    async def update_page_config(self, *, page_hash, body, _, session, settings):
        if body.base_revision != self.page["revision"]:
            raise HTTPException(409, {"code": "conflict", "current_revision": self.page["revision"]})
        if body.form is not None:
            self.page["needs"]["form"] = body.form
        if body.copy_ is not None:
            self.page["needs"]["copy"] = body.copy_
        if body.rep is not None:
            self.page["rep"].update(body.rep.model_dump(exclude_unset=True))
        if body.company:
            self.page["company"] = body.company
        self.page["revision"] += 1
        return copy.deepcopy(self.page)

    async def reset_page_form(self, *, page_hash, body, _, session, settings):
        self.page["needs"]["form"] = copy.deepcopy(self.template["doc"])
        self.page["revision"] += 1
        return copy.deepcopy(self.page)

    async def get_page_answers(self, *, page_hash, _, session, settings):
        return {"status": "draft", "progress_pct": 20, "step": {"id": "s01b", "index": 3, "total": 12},
                "respondent_name": "سارة", "answers": {"name": "سارة"}, "sections": []}

    async def reopen_page_answers(self, *, page_hash, _, session):
        self.reopened = True
        return {"hash": page_hash, "status": "draft"}

    async def get_needs_template(self, *, _, session, settings):
        return copy.deepcopy(self.template)

    async def save_needs_template(self, *, body, admin, session, settings):
        if body.base_revision != self.template["revision"]:
            raise HTTPException(409, {"code": "conflict", "current_revision": self.template["revision"]})
        self.template = {"doc": body.doc, "revision": self.template["revision"] + 1, "custom": True}
        return copy.deepcopy(self.template)

    async def reset_needs_template(self, *, _, session, settings):
        self.template = {"doc": needs_form.default_template(), "revision": 0, "custom": False}
        return copy.deepcopy(self.template)

    async def list_brands(self, *, _, session, settings):
        return {"items": [self.brand], "fonts": ["mastery"]}

    async def get_brand(self, *, brand_id, _, session, settings):
        if brand_id != BRAND:
            raise HTTPException(404, {"code": "not_found"})
        return dict(self.brand, logo=bool(self.logo))

    async def update_brand(self, *, brand_id, body, admin, session, settings):
        self.brand.update({k: v for k, v in body.model_dump().items() if v is not None and k != "base_revision"})
        self.brand["revision"] += 1
        return dict(self.brand)


@pytest.fixture
def router(monkeypatch):
    fake = FakeRouter()

    @asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(needs_tools, "_n", lambda: fake)
    monkeypatch.setattr(needs_tools, "_session", session)
    return fake


def test_tools_have_scopes_risks_and_the_pages_group() -> None:
    names = [n for n in TOOLKIT if n.startswith(("pages.needs_", "pages.brand"))]
    assert len(names) == 12
    for name in names:
        assert TOOLKIT[name].group == "pages"
        expected = (SALES_READ, SALES_WRITE) if TOOLKIT[name].risk is Risk.READ else (SALES_WRITE,)
        assert TOOLKIT[name].scopes == expected, name
    assert TOOLKIT["pages.needs_form_reset"].risk is Risk.DESTRUCTIVE


async def test_get_gives_outline_progress_and_downloads(router) -> None:
    out = await run_tool(TOOLKIT, _ctx(), "pages.needs_get", {"page_hash": HASH})
    assert out.ok, out.error
    assert out.data["revision"] == 3 and out.data["response"]["step"]["index"] == 3
    assert "questions" not in out.data["form"]["steps"][0]
    assert out.data["downloads"]["pdf"].endswith(f"/api/v1/crm/pages/{HASH}/needs/export?format=pdf")
    full = await run_tool(TOOLKIT, _ctx(), "pages.needs_get", {"page_hash": HASH, "questions": True})
    assert full.data["form"]["steps"][0]["questions"]


async def test_update_merges_copy_and_rep(router) -> None:
    out = await run_tool(TOOLKIT, _ctx(), "pages.needs_update", {
        "page_hash": HASH, "base_revision": 3, "copy": {"hero_title": "نموذج ساسكو", "thanks": None},
        "rep": {"name": "ابراهيم"}})
    assert out.ok, out.error
    copy_ = router.page["needs"]["copy"]
    assert copy_["hero_title"] == "نموذج ساسكو" and copy_["thanks"] == needs_form.DEFAULT_COPY["thanks"]
    assert copy_["intro"] == needs_form.DEFAULT_COPY["intro"] and router.page["rep"]["name"] == "ابراهيم"
    bad = await run_tool(TOOLKIT, _ctx(), "pages.needs_update",
                         {"page_hash": HASH, "base_revision": 4, "copy": {"nope": "x"}})
    assert not bad.ok and bad.error["code"] == "invalid_input"
    stale = await run_tool(TOOLKIT, _ctx(), "pages.needs_update",
                           {"page_hash": HASH, "base_revision": 3, "company": "x"})
    assert not stale.ok and stale.error["code"] == "conflict"


async def test_form_edit_dry_run_then_save_page_and_template(router) -> None:
    ops = [{"op": "step_update", "step_id": "s01d", "set": {"hidden": True}}]
    dry = await run_tool(TOOLKIT, _ctx(), "pages.needs_form_edit",
                         {"page_hash": HASH, "base_revision": 3, "ops": ops, "dry_run": True})
    assert dry.ok and dry.data["valid"] and router.page["revision"] == 3
    done = await run_tool(TOOLKIT, _ctx(), "pages.needs_form_edit", {"page_hash": HASH, "base_revision": 3, "ops": ops})
    assert done.ok and done.data["revision"] == 4
    assert next(s for s in router.page["needs"]["form"]["steps"] if s["id"] == "s01d")["hidden"] is True

    tpl = await run_tool(TOOLKIT, _ctx(), "pages.needs_form_edit", {
        "template": True, "base_revision": 0,
        "ops": [{"op": "question_update", "question_id": "company", "set": {"hint": "كما في السجل التجاري"}}]})
    assert tpl.ok and router.template["revision"] == 1 and router.template["custom"]


async def test_form_edit_refuses_invalid_results_and_bad_targets(router) -> None:
    broken = await run_tool(TOOLKIT, _ctx(), "pages.needs_form_edit", {
        "page_hash": HASH, "base_revision": 3,
        "ops": [{"op": "question_update", "question_id": "company", "set": {"type": "bogus"}}]})
    assert not broken.ok and broken.error["code"] == "validation_failed" and router.page["revision"] == 3
    unknown = await run_tool(TOOLKIT, _ctx(), "pages.needs_form_edit",
                             {"page_hash": HASH, "base_revision": 3, "ops": [{"op": "step_remove", "step_id": "x"}]})
    assert not unknown.ok and unknown.error["issues"][0]["path"] == "/ops/0"
    both = await run_tool(TOOLKIT, _ctx(), "pages.needs_form_edit",
                          {"page_hash": HASH, "template": True, "base_revision": 3, "ops": [{"op": "x"}]})
    assert not both.ok and both.error["code"] == "invalid_input"


async def test_reset_is_two_steps(router) -> None:
    router.page["needs"]["form"]["steps"].pop()
    no_token = await run_tool(TOOLKIT, _ctx(), "pages.needs_form_reset", {"page_hash": HASH, "dry_run": False})
    assert not no_token.ok and no_token.error["code"] == "confirm_required"
    dry = await run_tool(TOOLKIT, _ctx(), "pages.needs_form_reset", {"page_hash": HASH})
    done = await run_tool(TOOLKIT, _ctx(), "pages.needs_form_reset",
                          {"page_hash": HASH, "dry_run": False, "confirm_token": dry.data["confirm_token"]})
    assert done.ok and router.page["needs"]["form"] == router.template["doc"]
    denied = await run_tool(TOOLKIT, _ctx(capabilities=frozenset()), "pages.needs_form_reset", {"template": True})
    assert not denied.ok and denied.error["code"] == "capability_required"


async def test_brand_update_and_logo(router, monkeypatch) -> None:
    import app.modules.sales.infrastructure.needs_repository as repo_module

    class Repo:
        def __init__(self, session) -> None:
            pass

        async def set_brand_logo(self, brand_id, *, data, content_type, etag, updated_by):
            router.logo = (data, content_type) if data else None
            return 1 if brand_id == BRAND else None

    monkeypatch.setattr(repo_module, "NeedsRepository", Repo)
    out = await run_tool(TOOLKIT, _ctx(), "pages.brand_update",
                         {"brand_id": BRAND, "base_revision": 1, "accent": "#00838C", "font": "ibm-plex-arabic"})
    assert out.ok and router.brand["accent"] == "#00838C" and router.brand["revision"] == 2

    data_url = "data:image/png;base64," + base64.b64encode(PNG).decode()
    logo = await run_tool(TOOLKIT, _ctx(), "pages.brand_logo", {"brand_id": BRAND, "image_base64": data_url})
    assert logo.ok and router.logo == (PNG, "image/png")
    gif = await run_tool(TOOLKIT, _ctx(), "pages.brand_logo",
                         {"brand_id": BRAND, "image_base64": base64.b64encode(b"GIF89a....").decode()})
    assert not gif.ok and gif.error["code"] == "invalid_input"
    cleared = await run_tool(TOOLKIT, _ctx(), "pages.brand_logo", {"brand_id": BRAND})
    assert cleared.ok and router.logo is None


async def test_reopen(router) -> None:
    out = await run_tool(TOOLKIT, _ctx(), "pages.needs_reopen", {"page_hash": HASH})
    assert out.ok and router.reopened


async def test_resources_and_templates(router) -> None:
    from app.ai.mcp.resources import resources
    from app.core.mcp.resources import ResourceNotFound

    registry = resources()
    caller = SimpleNamespace(admin=_ctx().admin, token_scopes=frozenset({"*"}), groups=frozenset())
    uris = {r.uri for r in registry.visible(caller)}
    assert {"b2b://reference/needs-form", "b2b://needs/template", "b2b://needs/pages"} <= uris

    reference = json.loads((await registry.read(caller, "b2b://reference/needs-form"))[0])
    assert "importance_matrix" in json.dumps(reference) and set(reference["edit_ops"]) >= {"step_update", "notes"}
    template = json.loads((await registry.read(caller, "b2b://needs/template"))[0])
    assert template["revision"] == 0
    page = json.loads((await registry.read(caller, f"b2b://needs/pages/{HASH}"))[0])
    assert page["form"]["steps"][0]["questions"] and page["downloads"]["xlsx"].endswith("format=xlsx")
    answers = json.loads((await registry.read(caller, f"b2b://needs/pages/{HASH}/answers"))[0])
    assert answers["step"]["index"] == 3 and "answers" not in answers
    brand = json.loads((await registry.read(caller, f"b2b://needs/brands/{BRAND}"))[0])
    assert brand["primary"] == "#009DA0"
    with pytest.raises(ResourceNotFound):
        await registry.read(caller, "b2b://needs/pages/AAAAAAAAAAAA")

    other_group = SimpleNamespace(admin=_ctx().admin, token_scopes=frozenset({"*"}), groups=frozenset({"leads"}))
    assert "b2b://needs/template" not in {r.uri for r in registry.visible(other_group)}


async def test_prompt_renders_with_optional_arguments() -> None:
    from app.ai.mcp.prompts import prompts

    registry = prompts()
    caller = SimpleNamespace(admin=_ctx().admin, token_scopes=frozenset({"*"}), groups=frozenset())
    names = [p.name for p in registry.visible(caller)]
    assert "set-up-needs-page" in names
