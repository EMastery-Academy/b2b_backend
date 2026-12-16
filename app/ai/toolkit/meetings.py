"""Staff-scheduled Google Meet meetings of Sales Academy leads and deals (`/admin/crm/meetings`).

Scheduling creates the calendar event with its Meet link and writes date + link to the CRM; the customer
then gets the details by email and WhatsApp from the journey. That reaches a real person, so schedule, change
and cancel are two steps (dry run → confirm_token). A host connects Google with their own sign-in: the tools
only hand out the one-time link.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import AwareDatetime, Field

from app.ai.toolkit._routes import call, fingerprint
from app.ai.toolkit._sales import LEADS_READ, LEADS_WRITE, crm_db
from app.ai.toolkit.base import Input, Risk, ToolContext, ToolError, tool
from app.core.config import get_settings


def _r():  # noqa: ANN202
    from app.modules.sales.presentation import meetings_router

    return meetings_router


async def _preview(session: Any, ask: Callable[[Any], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
    """Run one of the service's checks with the routes' error mapping."""
    return await call(_r().run(lambda: ask(_r().service(session, get_settings()))))


def _values(data: Input, *other: str) -> dict[str, Any]:
    return data.model_dump(exclude={"dry_run", "confirm_token", *other})


def _bind(body: Any, plan: dict[str, Any]) -> int:
    """The confirm token covers everything shown: another time, guest or host needs a new dry run."""
    return fingerprint(body.model_dump_json(), plan["host_user_id"], plan.get("revision"))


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
    dry_run: bool = True
    confirm_token: str | None = None


class ScheduleIn(MeetingFields):
    entity: Literal["lead", "deal"]
    bitrix_id: int = Field(gt=0)


class RescheduleIn(MeetingFields):
    meeting_id: str = Field(min_length=32, max_length=32)
    revision: int = Field(ge=1, description="From meetings_list")


class CancelIn(Input):
    meeting_id: str = Field(min_length=32, max_length=32)
    notify: bool = Field(default=True, description="Tell the customer by email and WhatsApp")
    dry_run: bool = True
    confirm_token: str | None = None


class HostIn(Input):
    crm_user_id: int = Field(gt=0, description="From meetings_hosts")


class HostDisconnectIn(HostIn):
    dry_run: bool = True
    confirm_token: str | None = None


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


@tool("meetings.schedule", title="Schedule a meeting", scopes=LEADS_WRITE, risk=Risk.WRITE, idempotent=False)
async def schedule(ctx: ToolContext, data: ScheduleIn) -> dict[str, Any]:
    """Schedule a Google Meet with a lead or deal. The customer gets the details by email and WhatsApp, so it is
    two steps: dry_run=true checks the record, the host and the time and shows who is invited; after the user
    agrees, call again with the same values, dry_run=false and the confirm_token. A busy host is refused:
    propose another time (meetings_availability) or force=true."""
    body = _r().ScheduleIn(**_values(data))
    target = f"meeting:{data.entity}:{data.bitrix_id}"
    async with crm_db() as session:
        plan = await _preview(session, lambda service: service.preview(body.entity, body.bitrix_id, body.to_input()))
        revision = _bind(body, plan)
        if data.dry_run:
            return {"dry_run": True, **plan, "tells_customer": True, "confirm_token": ctx.confirm_token(target, revision)}
        ctx.check_confirm(data.confirm_token, target, revision)
        out = await call(_r().schedule_meeting(body=body, admin=ctx.user, session=session, settings=get_settings()))
    ctx.record("crm.meeting_scheduled", "crm.meeting", out["meeting_id"], None, {"start_at": out["start_at"]})
    return {"dry_run": False, **out}


@tool("meetings.reschedule", title="Change a meeting", scopes=LEADS_WRITE, risk=Risk.WRITE)
async def reschedule(ctx: ToolContext, data: RescheduleIn) -> dict[str, Any]:
    """Replace a meeting's time, host, title, agenda and guests (send all of them). The customer is told about
    a new time or link. Two steps: dry_run=true shows the meeting now and after the change, then confirm."""
    body = _r().RescheduleIn(**_values(data, "meeting_id"))
    target = f"meeting:{data.meeting_id}:move"
    async with crm_db() as session:
        plan = await _preview(session, lambda service: service.preview_move(data.meeting_id, body.to_input()))
        if plan["revision"] != data.revision:
            raise ToolError("conflict", "The meeting changed since you read it; read it again",
                            current_revision=plan["revision"])
        revision = _bind(body, plan)
        if data.dry_run:
            return {"dry_run": True, **plan, "confirm_token": ctx.confirm_token(target, revision)}
        ctx.check_confirm(data.confirm_token, target, revision)
        out = await call(_r().reschedule_meeting(
            meeting_id=data.meeting_id, body=body, _=ctx.user, session=session, settings=get_settings()))
    ctx.record("crm.meeting_changed", "crm.meeting", data.meeting_id, {"start_at": plan["now"]["start_at"]},
               {"start_at": out["start_at"]})
    return {"dry_run": False, **out}


@tool("meetings.cancel", title="Cancel a meeting", scopes=LEADS_WRITE, risk=Risk.DESTRUCTIVE)
async def cancel(ctx: ToolContext, data: CancelIn) -> dict[str, Any]:
    """Cancel a meeting: deletes the calendar event, clears the CRM date and (unless notify=false) tells the
    customer by email and WhatsApp. Two steps: dry_run=true shows the meeting, then confirm."""
    target = f"meeting:{data.meeting_id}:cancel"
    async with crm_db() as session:
        meeting = await _preview(session, lambda service: service.scheduled(data.meeting_id))
        revision = fingerprint(meeting["revision"], data.notify)
        if data.dry_run:
            return {"dry_run": True, "meeting": meeting, "tells_customer": data.notify,
                    "confirm_token": ctx.confirm_token(target, revision)}
        ctx.check_confirm(data.confirm_token, target, revision)
        out = await call(_r().cancel_meeting(
            meeting_id=data.meeting_id, body=_r().CancelIn(notify=data.notify), _=ctx.user, session=session,
            settings=get_settings()))
    ctx.record("crm.meeting_cancelled", "crm.meeting", data.meeting_id, {"start_at": meeting["start_at"]},
               {"notify": data.notify})
    return {"dry_run": False, **out}


# --------------------------------------------------------------------------- Google hosts


@tool("meetings.host_connect", title="Google sign-in link for a host", scopes=LEADS_WRITE, risk=Risk.WRITE,
      idempotent=False)
async def host_connect(ctx: ToolContext, data: HostIn) -> dict[str, Any]:
    """A one-time Google sign-in link (10 minutes) that connects this host's calendar. Give it only to that
    person: whoever signs in with it becomes the calendar used for their meetings. Check meetings_hosts after."""
    async with crm_db() as session:
        out = await call(_r().connect_google(crm_user_id=data.crm_user_id, admin=ctx.user, session=session,
                                             settings=get_settings()))
    ctx.record("crm.google_host_link", "crm.google_account", data.crm_user_id, None, {"crm_user_id": data.crm_user_id})
    return {"crm_user_id": data.crm_user_id, "url": out["url"], "valid_minutes": 10}


@tool("meetings.host_disconnect", title="Disconnect a host's Google account", scopes=LEADS_WRITE,
      risk=Risk.DESTRUCTIVE)
async def host_disconnect(ctx: ToolContext, data: HostDisconnectIn) -> dict[str, Any]:
    """Remove a host's Google access. Their scheduled meetings stay in the calendar but can no longer be moved or
    cancelled from here until they connect again. Two steps: dry run, then confirm."""
    target = f"google-host:{data.crm_user_id}"
    async with crm_db() as session:
        accounts = await call(_r().google_accounts(_=ctx.user, session=session, settings=get_settings()))
        host = next((item for item in accounts["hosts"] if item["crm_user_id"] == data.crm_user_id), None)
        if host is None or host["status"] == "not_connected":
            raise ToolError("not_found", "This host is not connected")
        revision = fingerprint(host["google_email"], host["connected_at"])
        if data.dry_run:
            ahead = await call(_r().list_meetings(
                start=datetime.now(UTC), end=None, host_user_id=data.crm_user_id, lead_id=None, entity=None,
                bitrix_id=None, meeting_status="scheduled", limit=500, _=ctx.user, session=session))
            return {"dry_run": True, "host": host, "upcoming_meetings": len(ahead),
                    "confirm_token": ctx.confirm_token(target, revision)}
        ctx.check_confirm(data.confirm_token, target, revision)
        await call(_r().disconnect_google(crm_user_id=data.crm_user_id, _=ctx.user, session=session,
                                          settings=get_settings()))
    ctx.record("crm.google_host_disconnected", "crm.google_account", data.crm_user_id,
               {"google_email": host["google_email"]}, None)
    return {"dry_run": False, "crm_user_id": data.crm_user_id, "connected": False}


def _register() -> None:
    from app.ai.mcp.prompts import PROMPTS
    from app.core.mcp import Prompt, PromptArgument

    if not any(item.name == "schedule-meeting" for item in PROMPTS):
        PROMPTS.append(Prompt(
            name="schedule-meeting",
            title="Schedule a Google Meet with a customer",
            description="Find the customer, offer free times of the host, and schedule after approval.",
            arguments=(PromptArgument("customer", "Name, company, email, phone or Bitrix id", True),
                       PromptArgument("when", "Wanted day or time (Riyadh)", False)),
            template=(
                "Schedule a Google Meet with the Sales Academy customer {customer}. Wanted time: {when}\n\n"
                "1. Find the record with leads_search and check meetings_list for a meeting it already has (move that one "
                "with meetings_reschedule instead of adding a second).\n"
                "2. meetings_hosts: the host is the record's rep when connected, else the fallback host. If nobody is "
                "connected, stop and offer a sign-in link (meetings_host_connect).\n"
                "3. meetings_availability for the day; propose free times in Riyadh time and let me choose.\n"
                "4. meetings_schedule with dry_run=true. Show me customer, time, host, title and guests. Confirm only "
                "after I say so: the customer is then told by email and WhatsApp."
            ),
            scopes=LEADS_WRITE,
            defaults={"when": "the next working day"},
        ))


_register()
