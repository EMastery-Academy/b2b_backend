"""Shared HTTP helpers for routers."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import TypeVar

from fastapi import HTTPException, status
from sqlalchemy.exc import DBAPIError

from app.core.errors import ConflictError, IntegrationUnavailableError, NotFoundError, ValidationError

T = TypeVar("T")


async def run_admin_call(call: Awaitable[T]) -> T:
    """Await a service call, mapping domain errors to HTTP errors."""
    try:
        return await call
    except NotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except IntegrationUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except DBAPIError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc.orig)) from exc
