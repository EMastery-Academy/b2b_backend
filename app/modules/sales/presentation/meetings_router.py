"""Staff-scheduled Google Meet meetings, the hosts' Google connections, and Google's OAuth callback."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, date, datetime
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from fastapi.responses import RedirectResponse
from pydantic import AwareDatetime, BaseModel, Field, field_validator
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.booking_links import BLOCKED_MESSAGE, contains_booking_link
from app.core.config import Settings, get_settings
from app.core.email_address import clean_email
from app.core.errors import IntegrationUnavailableError, NotFoundError, ValidationError
from app.modules.identity import AdminUser, require_permissions
from app.modules.identity.domain.scopes import SALES_READ, SALES_WRITE
from app.modules.integrations.domain.errors import CalendarError, CrmError, CrmNotConfigured
from app.modules.integrations.infrastructure.registry import get_crm_provider, get_meeting_calendar, google_redirect_uri
from app.modules.sales.application.admin_crm import OutOfScopeError
from app.modules.sales.application.meetings import MeetingError, MeetingInput, MeetingService, view
from app.modules.sales.infrastructure.database import get_crm_session
from app.modules.sales.infrastructure.meeting_repository import MeetingRepository
from app.modules.sales.infrastructure.repositories import CrmRepository
from app.modules.sales.infrastructure.temporal import LazyCrmStarter

logger = logging.getLogger("app.crm.meetings")
router = APIRouter(tags=["Admin CRM meetings"])
_read = require_permissions(SALES_READ, SALES_WRITE)
_write = require_permissions(SALES_WRITE)

_STATUS = {"not_found": 404, "invalid": 422, "calendar_error": 502, "crm_error": 502}


class MeetingBody(BaseModel):
    start: AwareDatetime = Field(description="Start time with its offset, e.g. 2026-12-20T11:00:00+03:00")
    duration_minutes: int = Field(default=30, ge=10, le=240)
    host_user_id: int | None = Field(default=None, gt=0, description="CRM user; default the rep, else the fallback host")
    title: str | None = Field(default=None, max_length=200)
    agenda: str | None = Field(default=None, max_length=2000, description="Guests see it in the calendar event")
    guests: list[str] = Field(default_factory=list, max_length=20)
    force: bool = Field(default=False, description="Schedule although the host is busy")

    @field_validator("guests")
    @classmethod
    def _emails(cls, value: list[str]) -> list[str]:
        cleaned = [clean_email(item) for item in value]
        if None in cleaned:
            raise ValueError("every guest must be an email address")
        return list(dict.fromkeys(str(item) for item in cleaned))

    def to_input(self) -> MeetingInput:
        if contains_booking_link([self.title, self.agenda]):
            raise MeetingError("invalid", BLOCKED_MESSAGE)
        return MeetingInput(
            start=self.start.astimezone(UTC).replace(second=0, microsecond=0), duration_minutes=self.duration_minutes,
            host_user_id=self.host_user_id, title=(self.title or "").strip() or None,
            agenda=(self.agenda or "").strip() or None, force=self.force,
            guests=tuple(self.guests))


class ScheduleIn(MeetingBody):
    entity: Literal["lead", "deal"]
    bitrix_id: int = Field(gt=0)


class RescheduleIn(MeetingBody):
    revision: int = Field(ge=1, description="The revision you loaded")


class CancelIn(BaseModel):
    notify: bool = Field(default=True, description="Tell the customer by email and WhatsApp")


def service(session: AsyncSession, settings: Settings, *, calendar: bool = True) -> MeetingService:
    return MeetingService(
        MeetingRepository(session), CrmRepository(session), get_crm_provider(settings),
        get_meeting_calendar(settings) if calendar else None, LazyCrmStarter(settings), settings)


async def run(call):  # noqa: ANN001, ANN201
    """Await ``call()``; every expected failure becomes ``{code, message}`` with a fitting status."""
    try:
        return await call()
    except MeetingError as exc:
        raise HTTPException(_STATUS.get(exc.code, 409), {"code": exc.code, "message": str(exc)}) from None
    except NotFoundError as exc:
        raise HTTPException(404, {"code": "not_found", "message": str(exc)}) from None
    except OutOfScopeError as exc:
        raise HTTPException(403, {"code": "forbidden", "message": str(exc)}) from None
    except ValidationError as exc:
        raise HTTPException(422, {"code": "invalid", "message": str(exc)}) from None
    except (IntegrationUnavailableError, CrmNotConfigured) as exc:
        raise HTTPException(503, {"code": "unavailable", "message": str(exc)}) from None
    except CrmError as exc:
        raise HTTPException(502, {"code": "crm_error", "message": f"The CRM refused: {exc.code}"}) from None


# --------------------------------------------------------------------------- meetings


@router.get("/admin/crm/meetings")
async def list_meetings(
    start: AwareDatetime | None = Query(default=None),
    end: AwareDatetime | None = Query(default=None),
    host_user_id: int | None = Query(default=None),
    lead_id: UUID | None = Query(default=None),
    entity: Literal["lead", "deal"] | None = Query(default=None),
    bitrix_id: int | None = Query(default=None),
    meeting_status: Literal["scheduled", "done", "cancelled", "failed"] | None = Query(default=None, alias="status"),
    limit: int = Query(default=200, ge=1, le=500),
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
) -> list[dict]:
    rows = await MeetingRepository(session).list(
        start=start, end=end, host_user_id=host_user_id, lead_id=str(lead_id) if lead_id else None, entity=entity,
        bitrix_id=bitrix_id, status=meeting_status, limit=limit)
    return [view(row) for row in rows]


@router.get("/admin/crm/meetings/availability")
async def availability(
    host_user_id: int = Query(gt=0),
    day: date = Query(alias="date"),
    duration_minutes: int = Query(default=30, ge=10, le=240),
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """The day's slots in KSA working hours, free or busy in the host's Google Calendar."""
    return await run(lambda: service(session, settings).availability(host_user_id, day, duration_minutes))


@router.post("/admin/crm/meetings", status_code=status.HTTP_201_CREATED)
async def schedule_meeting(
    body: ScheduleIn,
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Creates the event with a Meet link, writes date + link to the CRM; the journey then sends the
    customer the details by email and WhatsApp. 409 ``host_busy`` unless ``force``."""
    return await run(lambda: service(session, settings).schedule(
        body.entity, body.bitrix_id, body.to_input(), source="dashboard", actor=getattr(admin, "email", None)))


@router.patch("/admin/crm/meetings/{meeting_id}")
async def reschedule_meeting(
    meeting_id: str,
    body: RescheduleIn,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Replaces time, host, title, agenda and guests. A changed time or link is announced to the customer."""
    return await run(lambda: service(session, settings).reschedule(meeting_id, body.to_input(), revision=body.revision))


@router.post("/admin/crm/meetings/{meeting_id}/cancel")
async def cancel_meeting(
    meeting_id: str,
    body: CancelIn = Body(default=CancelIn()),
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    return await run(lambda: service(session, settings).cancel(meeting_id, notify=body.notify))


# --------------------------------------------------------------------------- Google hosts


@router.get("/admin/integrations/google/accounts")
async def google_accounts(
    _: AdminUser = Depends(_read),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict:
    """Every possible host (reps, the fallback host, connected users) and whether Google is ready."""
    problem = None
    try:
        get_meeting_calendar(settings)
        if not settings.google_token_key:
            problem = "GOOGLE_TOKEN_KEY is not set"
    except IntegrationUnavailableError as exc:
        problem = str(exc)
    meetings = MeetingRepository(session)
    accounts = {row["crm_user_id"]: row for row in await meetings.accounts()}
    ids = [int(part) for part in (settings.crm_assignee_user_ids or "").split(",") if part.strip().isdigit()]
    ids += [value for value in (settings.crm_meeting_fallback_host_id, settings.crm_manager_user_id) if value]
    ids += [int(part) for part in (settings.crm_senior_user_ids or "").split(",") if part.strip().isdigit()]
    ids = list(dict.fromkeys([*ids, *accounts, *await meetings.recent_assignees()]))

    async def crm_user(user_id: int):  # noqa: ANN202
        try:
            return await get_crm_provider(settings).get_user(str(user_id))
        except (CrmError, CrmNotConfigured, IntegrationUnavailableError):
            return None

    hosts = []
    for user_id, user in zip(ids, await asyncio.gather(*map(crm_user, ids)), strict=True):
        account = accounts.get(user_id) or {}
        connected_at: datetime | None = account.get("connected_at")
        hosts.append({
            "crm_user_id": user_id, "name": user.name if user else None, "email": user.email if user else None,
            "google_email": account.get("google_email"), "status": account.get("status") or "not_connected",
            "connected_at": connected_at.replace(tzinfo=UTC).isoformat() if connected_at else None,
            "fallback": user_id == settings.crm_meeting_fallback_host_id,
        })
    return {"ready": problem is None, "problem": problem, "redirect_uri": google_redirect_uri(settings), "hosts": hosts}


@router.post("/admin/integrations/google/connect")
async def connect_google(
    crm_user_id: int = Body(embed=True, gt=0),
    admin: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    """Google's sign-in page for this host (valid 10 minutes, single use). The host signs in themselves."""
    return {"url": await run(lambda: service(session, settings).connect_url(
        crm_user_id, admin=getattr(admin, "email", None)))}


@router.delete("/admin/integrations/google/accounts/{crm_user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_google(
    crm_user_id: int,
    _: AdminUser = Depends(_write),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> None:
    await run(lambda: service(session, settings).disconnect(crm_user_id))


@router.get("/integrations/google/oauth/callback", include_in_schema=False)
async def google_callback(
    state: str = Query(default="", max_length=200),
    code: str | None = Query(default=None, max_length=2000),
    error: str | None = Query(default=None, max_length=100),
    session: AsyncSession = Depends(get_crm_session),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    """Where Google sends the host back. No login here (the dashboard cookie is SameSite=Strict): the
    one-time ``state`` proves which admin request this answers. Always ends on the dashboard."""
    result = {"google": "connected"}
    try:
        flow = service(session, settings)
        if error or not code:
            await flow.cancel_connect(state)
            result = {"google": "error", "reason": "denied" if error == "access_denied" else "invalid"}
        else:
            result["host"] = str(await flow.finish_connect(state=state, code=code))
    except (MeetingError, CalendarError, IntegrationUnavailableError, CrmNotConfigured) as exc:
        logger.warning("crm_google_connect_failed", extra={"reason": str(exc)[:200]})
        result = {"google": "error", "reason": str(exc)[:160]}
    return RedirectResponse(
        f"{settings.dashboard_public_url.rstrip('/')}/integrations?{urlencode(result)}", status_code=303,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
