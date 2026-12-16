"""Staff-scheduled Google Meet meetings of Sales Academy leads and deals (`/admin/crm/meetings`).

Scheduling creates the calendar event with its Meet link and writes date + link to the CRM; the customer
then gets the details by email and WhatsApp from the journey. Connecting a host's Google account needs the
host's own sign-in, so it exists only in the dashboard (Integrations).
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import AwareDatetime, Field

from app.ai.toolkit._routes import call
from app.ai.toolkit._sales import LEADS_READ, LEADS_WRITE, crm_db
from app.ai.toolkit.base import Input, Risk, ToolContext, tool
from app.core.config import get_settings


def _r():  # noqa: ANN202
    from app.modules.sales.presentation import meetings_router

    return meetings_router


class HostsIn(Input):
    pass


class ListIn(Input):
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    host_user_id: int | None = None
    entity: Literal["lead", "deal"] | None = None
    bitrix_id: int | None = None
    status: Literal["scheduled", "done", "cancelled", "failed"] | None = "scheduled"
    limit: int = Field(default=50, ge=1, le=500)


class AvailabilityIn(Input):
    host_user_id: int = Field(gt=0, description="CRM user id of a connected host (meetings_hosts)")
    date: date
    duration_minutes: int = Field(default=30, ge=10, le=240)


class MeetingFields(Input):
    start: AwareDatetime = Field(description="With offset, e.g. 2026-12-20T11:00:00+03:00 (Riyadh)")
    duration_minutes: int = Field(default=30, ge=10, le=240)
    host_user_id: int | None = Field(default=None, gt=0, description="Default: the rep, else the fallback host")
    title: str | None = Field(default=None, max_length=200)
    agenda: str | None = Field(default=None, max_length=2000, description="The guests can read it")
    guests: list[str] = Field(default_factory=list, max_length=20, description="Extra guest emails")
    force: bool = Field(default=False, description="Schedule although the host is busy")


class ScheduleIn(MeetingFields):
    entity: Literal["lead", "deal"]
    bitrix_id: int = Field(gt=0)


class RescheduleIn(MeetingFields):
    meeting_id: str = Field(min_length=32, max_length=32)
    revision: int = Field(ge=1, description="From meetings_list")


class CancelIn(Input):
    meeting_id: str = Field(min_length=32, max_length=32)
    notify: bool = Field(default=True, description="Tell the customer by email and WhatsApp")


@tool("meetings.hosts", title="Meeting hosts", scopes=LEADS_READ)
async def hosts(ctx: ToolContext, data: HostsIn) -> dict[str, Any]:
    """Who can host a meeting and whether their Google Calendar is connected."""
    async with crm_db() as session:
        return await call(_r().google_accounts(_=ctx.user, session=session, settings=get_settings()))


@tool("meetings.list", title="Scheduled meetings", scopes=LEADS_READ)
async def list_(ctx: ToolContext, data: ListIn) -> list[dict[str, Any]]:
    """Meetings by date range, host, lead or deal, with the Meet link and whether the CRM has them."""
    async with crm_db() as session:
        return await call(_r().list_meetings(
            start=data.start, end=data.end, host_user_id=data.host_user_id, lead_id=None, entity=data.entity,
            bitrix_id=data.bitrix_id, meeting_status=data.status, limit=data.limit, _=ctx.user, session=session))


@tool("meetings.availability", title="Free meeting times", scopes=LEADS_READ)
async def availability(ctx: ToolContext, data: AvailabilityIn) -> dict[str, Any]:
    """A day's slots in KSA working hours, free or busy in the host's Google Calendar."""
    async with crm_db() as session:
        return await call(_r().availability(
            host_user_id=data.host_user_id, day=data.date, duration_minutes=data.duration_minutes, _=ctx.user,
            session=session, settings=get_settings()))


@tool("meetings.schedule", title="Schedule a meeting", scopes=LEADS_WRITE, risk=Risk.WRITE)
async def schedule(ctx: ToolContext, data: ScheduleIn) -> dict[str, Any]:
    """Schedule a Google Meet with a lead or deal. The customer receives the details by email and WhatsApp,
    so check time and host with the user first. `host_busy` means another time, or force=true."""
    body = _r().ScheduleIn(**data.model_dump())
    async with crm_db() as session:
        out = await call(_r().schedule_meeting(body=body, admin=ctx.user, session=session, settings=get_settings()))
    ctx.record("crm.meeting_scheduled", "crm.meeting", out["meeting_id"], None, {"start_at": out["start_at"]})
    return out


@tool("meetings.reschedule", title="Change a meeting", scopes=LEADS_WRITE, risk=Risk.WRITE)
async def reschedule(ctx: ToolContext, data: RescheduleIn) -> dict[str, Any]:
    """Replace a meeting's time, host, title, agenda and guests (send all of them). The customer is told
    about a new time or link."""
    body = _r().RescheduleIn(**data.model_dump(exclude={"meeting_id"}))
    async with crm_db() as session:
        out = await call(_r().reschedule_meeting(
            meeting_id=data.meeting_id, body=body, _=ctx.user, session=session, settings=get_settings()))
    ctx.record("crm.meeting_changed", "crm.meeting", data.meeting_id, None, {"start_at": out["start_at"]})
    return out


@tool("meetings.cancel", title="Cancel a meeting", scopes=LEADS_WRITE, risk=Risk.WRITE)
async def cancel(ctx: ToolContext, data: CancelIn) -> dict[str, Any]:
    """Cancel a meeting: deletes the calendar event, clears the CRM date and (unless notify=false) tells the
    customer by email and WhatsApp. Confirm with the user first."""
    body = _r().CancelIn(notify=data.notify)
    async with crm_db() as session:
        out = await call(_r().cancel_meeting(
            meeting_id=data.meeting_id, body=body, _=ctx.user, session=session, settings=get_settings()))
    ctx.record("crm.meeting_cancelled", "crm.meeting", data.meeting_id, None, {"notify": data.notify})
    return out
