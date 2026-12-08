"""Operations view of the outbox: inspect deliveries, retry dead letters."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import get_async_session
from app.modules.identity import AdminUser, get_audit_service, require_permissions
from app.modules.identity.application.services import AuditService
from app.modules.identity.domain.scopes import INTEGRATIONS_ADMIN, INTEGRATIONS_READ

router = APIRouter(prefix="/admin/platform", tags=["Admin: platform"])


@router.get("/outbox")
async def list_outbox(
    status_filter: Literal["pending", "done", "dead"] | None = Query(default=None, alias="status"),
    event_name: str | None = Query(default=None, max_length=120),
    limit: int = Query(default=100, ge=1, le=500),
    _a: AdminUser = Depends(require_permissions(INTEGRATIONS_READ, INTEGRATIONS_ADMIN)),
    session: AsyncSession = Depends(get_async_session),
) -> list[dict]:
    clauses, params = [], {"limit": limit}
    if status_filter:
        clauses.append("status = :status")
        params["status"] = status_filter
    if event_name:
        clauses.append("event_name = :event_name")
        params["event_name"] = event_name
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = await session.execute(
        text(
            f"""
            SELECT TOP (:limit) outbox_id, event_name, event_key, subscriber, status, attempts,
                   occurred_at, available_at, processed_at, last_error
            FROM platform.outbox {where} ORDER BY outbox_id DESC
            """
        ),
        params,
    )
    return [dict(row) for row in rows.mappings().all()]


@router.post("/outbox/{outbox_id}/retry", status_code=status.HTTP_204_NO_CONTENT)
async def retry_outbox(
    outbox_id: int,
    admin: AdminUser = Depends(require_permissions(INTEGRATIONS_ADMIN)),
    session: AsyncSession = Depends(get_async_session),
    audit: AuditService = Depends(get_audit_service),
) -> None:
    result = await session.execute(
        text(
            """
            UPDATE platform.outbox
            SET status = 'pending', attempts = 0, available_at = SYSUTCDATETIME(), locked_until = NULL
            WHERE outbox_id = :id AND status IN ('dead', 'pending')
            """
        ),
        {"id": outbox_id},
    )
    await session.commit()
    if not result.rowcount:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No retryable delivery with this id")
    await audit.record(actor=admin, action="platform.outbox.retry", entity_type="outbox", entity_id=str(outbox_id))
