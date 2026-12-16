"""Company pages (`/admin/crm/pages*`): the personalized offer / onboarding page of a Bitrix deal
(`/{slug}/{hash}` on the B2B landing). Only Sales Academy deals are offered as candidates.

Creating (or refreshing) a page is WRITE: the link goes to the customer only when a rep shares it.
Revoking makes a shared link stop working, so it is DESTRUCTIVE and two steps.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.ai.toolkit._routes import call
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.core.config import get_settings
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE

READ = (SALES_READ, SALES_WRITE)
WRITE = (SALES_WRITE,)


def _r():  # type: ignore[no-untyped-def]
    from app.modules.sales.presentation import admin_router

    return admin_router


def _session():  # type: ignore[no-untyped-def]
    from app.modules.sales.infrastructure.database import crm_session

    return crm_session()


class ListIn(Input):
    limit: int = Field(default=50, ge=1, le=500)


@tool("pages.list", title="Company pages", scopes=READ)
async def list_pages(ctx: ToolContext, data: ListIn) -> list[dict[str, Any]]:
    """Company pages, newest first: deal, kind (offer / onboarding), URL, views, revoked or live."""
    async with _session() as session:
        return await call(_r().list_company_pages(limit=data.limit, _=ctx.user, session=session,
                                                  settings=get_settings()))


class CandidatesIn(Input):
    kind: Literal["offer", "onboarding", "needs"] = "offer"
    q: str | None = Field(default=None, max_length=120, description="Deal id, title, company, name or email contains")


@tool("pages.candidates", title="Deals that can get a page", scopes=READ)
async def candidates(ctx: ToolContext, data: CandidatesIn) -> dict[str, Any]:
    """Sales Academy deals that can get this kind of page now (offer: proposal and hesitant stages;
    onboarding: won), read live from the CRM, each with its live page if one exists."""
    async with _session() as session:
        return await call(_r().company_page_candidates(kind=data.kind, q=data.q, _=ctx.user, session=session,
                                                       settings=get_settings()))


class CreateIn(Input):
    bitrix_deal_id: int | None = Field(default=None, gt=0, description="Required for offer / onboarding")
    kind: Literal["offer", "onboarding", "needs"] = "offer"
    company: str | None = Field(default=None, max_length=200, description="Needs page without a deal: the company name")
    slug: str | None = Field(default=None, max_length=48, description="Needs page: link slug (a-z, 0-9, -), e.g. sasco")


@tool("pages.create", title="Create a company page", scopes=WRITE, risk=Risk.WRITE)
async def create(ctx: ToolContext, data: CreateIn) -> dict[str, Any]:
    """Create (or refresh) the offer / onboarding page of a deal, whatever its stage, or a
    needs-analysis page («نموذج تحليل الاحتياج») for a deal or a company. Returns its URL."""
    r = _r()
    async with _session() as session:
        out = await call(r.create_company_page(body=r.CompanyPageIn(**data.model_dump()), admin=ctx.user,
                                               session=session, settings=get_settings()))
    ctx.record("company_page.created", "crm.company_page", out["hash"], None,
               {"deal": data.bitrix_deal_id, "kind": data.kind, "ref": out.get("url")})
    return {key: out.get(key) for key in ("hash", "kind", "url")}


class RevokeIn(Input):
    page_hash: str = Field(min_length=8, max_length=80)
    dry_run: bool = True
    confirm_token: str | None = None


@tool("pages.revoke", title="Revoke a company page", scopes=WRITE, risk=Risk.DESTRUCTIVE)
async def revoke(ctx: ToolContext, data: RevokeIn) -> dict[str, Any]:
    """The page's link stops working (404) for everyone it was shared with. Two steps: dry run, confirm."""
    r = _r()
    target = f"company_page:{data.page_hash}:revoke"
    if data.dry_run:
        from app.modules.sales.infrastructure.repositories import CrmRepository

        async with _session() as session:
            page = await CrmRepository(session).get_company_page(data.page_hash)
        if page is None or page.get("revoked_at") is not None:
            raise ToolError("not_found", "Page not found or already revoked")
        return {"dry_run": True, "page": {k: page.get(k) for k in ("bitrix_deal_id", "kind", "slug", "views",
                                                                    "created_at")},
                "confirm_token": ctx.confirm_token(target)}
    ctx.check_confirm(data.confirm_token, target)
    async with _session() as session:
        out = await call(r.revoke_company_page(page_hash=data.page_hash, _=ctx.user, session=session,
                                               settings=get_settings()))
    ctx.record("company_page.revoked", "crm.company_page", data.page_hash, None, None)
    return out


class NeedsIn(Input):
    page_hash: str = Field(min_length=12, max_length=12)
    version_id: str | None = Field(default=None, max_length=36, description="One sent version (from people[].versions)")
    response_id: str | None = Field(default=None, max_length=36, description="Unsent answers (from people[].drafts)")


@tool("pages.needs_answers", title="A company's needs-analysis answers", scopes=READ)
async def needs_answers(ctx: ToolContext, data: NeedsIn) -> dict[str, Any]:
    """Everyone at the company who filled the form with their numbered versions and unsent drafts, and
    one of them in full (default the latest version): sender, progress, every question with its answer
    as readable Arabic text, and what changed since that person's version before."""
    from app.modules.sales.presentation import needs_admin_router as n

    async with _session() as session:
        out = await call(n.get_page_answers(page_hash=data.page_hash, version_id=data.version_id,
                                            response_id=data.response_id, _=ctx.user, session=session,
                                            settings=get_settings()))
    out.pop("answers", None)
    return out
