"""The editable Sales Academy journeys (`/admin/crm/journeys/*`): what is sent to a customer, and when.

Reads: the eight journeys, one journey's steps, a dry run. Writes: change a journey's steps (checked and
dry-run first; publishing affects only customers who enter it afterwards), switch one on or off, reset it.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.ai.toolkit._routes import call
from app.ai.toolkit.base import Input, Risk, ToolContext, tool
from app.core.config import get_settings
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE

READ = (SALES_READ, SALES_WRITE)
WRITE = (SALES_WRITE,)
Key = Literal["registered", "meeting", "noshow", "attended", "quote", "won", "no_answer", "nurture"]


def _r():  # type: ignore[no-untyped-def]
    from app.modules.sales.presentation import journeys_router

    return journeys_router


def _session():  # type: ignore[no-untyped-def]
    from app.modules.sales.infrastructure.database import crm_session

    return crm_session()


class NoInput(Input):
    pass


@tool("journeys.list", title="Sales journeys", scopes=READ)
async def list_journeys(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """The eight customer journeys (registered, meeting, noshow, attended, quote, won, no_answer, nurture):
    when each starts and stops, on/off, changed by staff or built in, and customers in it now."""
    async with _session() as session:
        return await call(_r().list_journeys(_=ctx.user, session=session, settings=get_settings()))


class JourneyIn(Input):
    key: Key
    catalog: bool = Field(default=False, description="Also return the emails, WhatsApp messages and tags steps can use")


@tool("journeys.get", title="One sales journey", scopes=READ)
async def get_journey(ctx: ToolContext, data: JourneyIn) -> dict[str, Any]:
    """A journey's steps: `draft` (being edited), `published` (what customers get now), the draft's problems and
    a dry run of the draft with each message's hour. `draft_revision` is needed to edit it."""
    async with _session() as session:
        deps = {"_": ctx.user, "session": session, "settings": get_settings()}
        out = await call(_r().get_journey(key=data.key, **deps))
        out["dry_run"] = await call(_r().simulate_journey(body=_r().SimulateIn(), key=data.key, **deps))
        if data.catalog:
            out["catalog"] = await call(_r().journey_catalog(**deps))
    return out


class JourneyEditIn(Input):
    key: Key
    graph: dict[str, Any] = Field(description="The whole graph: start from `draft` of journeys_get and change it")
    base_revision: int = Field(ge=0, description="`draft_revision` from journeys_get")
    publish: bool = Field(default=False, description="Also make it live for customers who enter from now on")
    note: str | None = Field(default=None, max_length=300)
    dry_run: bool = Field(default=True, description="true only checks the graph and shows the timeline")


@tool("journeys.edit", title="Edit a sales journey", scopes=WRITE, risk=Risk.WRITE)
async def edit_journey(ctx: ToolContext, data: JourneyEditIn) -> dict[str, Any]:
    """Change what a journey sends and when. Run with dry_run=true first and show the timeline. Publishing never
    changes customers already in the journey. Stopping on a reply, unsubscribe, booking or stage change and the
    one-follow-up-WhatsApp-a-day limit always apply and are not part of the graph."""
    async with _session() as session:
        deps = {"session": session, "settings": get_settings()}
        simulation = await call(_r().simulate_journey(
            body=_r().SimulateIn(graph=data.graph), key=data.key, _=ctx.user, **deps))
        if data.dry_run or not simulation["ok"]:
            return {"saved": False, "dry_run": simulation}
        saved = await call(_r().save_journey_draft(
            body=_r().DraftIn(graph=data.graph, base_revision=data.base_revision), key=data.key, admin=ctx.user, **deps))
        version = None
        if data.publish:
            version = (await call(_r().publish_journey(
                body=_r().PublishIn(base_revision=saved["draft_revision"], note=data.note), key=data.key,
                admin=ctx.user, **deps)))["published_version"]
    ctx.record("journeys.edited", "journey", data.key, None, {"published_version": version, "note": data.note})
    return {"saved": True, "published_version": version, **saved, "dry_run": simulation}


class JourneySwitchIn(Input):
    key: Key
    action: Literal["on", "off", "reset"] = Field(description="reset = back to the built-in steps")


@tool("journeys.switch", title="Turn a journey on or off, or reset it", scopes=WRITE, risk=Risk.WRITE)
async def switch_journey(ctx: ToolContext, data: JourneySwitchIn) -> dict[str, Any]:
    """Off: nobody enters the journey and customers in it stop before their next message. Reset: the built-in
    steps run again for new customers; published versions stay in the history."""
    async with _session() as session:
        deps = {"session": session, "settings": get_settings()}
        if data.action == "reset":
            current = await call(_r().get_journey(key=data.key, _=ctx.user, **deps))
            await call(_r().reset_journey(body=_r().RevisionIn(base_revision=current["draft_revision"]), key=data.key,
                                          admin=ctx.user, **deps))
        else:
            await call(_r().switch_journey(body=_r().EnabledIn(enabled=data.action == "on"), key=data.key,
                                           admin=ctx.user, **deps))
    ctx.record("journeys.switched", "journey", data.key, None, {"action": data.action})
    return {"key": data.key, "action": data.action}
