"""Helpers for tools that reuse a REST handler as their service call (REST and MCP stay identical).

Several admin areas keep their logic in the route function (whatsapp, forms, company pages, site
config, catalog, settings). Those functions are plain coroutines once FastAPI's ``Depends`` defaults are
passed explicitly, so a tool calls them with the same session/settings/admin the route would get and
maps ``HTTPException`` to the tool error shape.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable
from typing import Any, TypeVar

from fastapi import HTTPException
from pydantic import BaseModel

from app.ai.toolkit.base import ToolError

T = TypeVar("T")

_CODES = {400: "invalid_input", 403: "forbidden", 404: "not_found", 409: "conflict", 413: "invalid_input",
          422: "validation_failed", 502: "unavailable", 503: "unavailable"}


def _issues(detail: Any) -> list[dict[str, Any]] | None:
    if isinstance(detail, dict):
        errors = detail.get("errors")
        if isinstance(errors, list):
            return [e if isinstance(e, dict) else {"message": str(e)} for e in errors]
        if isinstance(errors, dict):
            return [{"path": f"/{key}", "message": str(value), "level": "error"} for key, value in errors.items()]
    return None


def _message(detail: Any) -> str:
    if isinstance(detail, dict):
        return str(detail.get("message") or detail.get("detail") or detail)
    return str(detail)


def tool_error(exc: HTTPException) -> ToolError:
    code = _CODES.get(exc.status_code, "invalid_input" if exc.status_code < 500 else "unavailable")
    error = ToolError(code, _message(exc.detail), issues=_issues(exc.detail), retryable=exc.status_code >= 502)
    if code == "conflict" and isinstance(exc.detail, dict) and exc.detail.get("current_revision") is not None:
        error.current_revision = int(exc.detail["current_revision"])
    return error


async def call(awaitable: Awaitable[T]) -> T:
    try:
        return await awaitable
    except HTTPException as exc:
        raise tool_error(exc) from exc


def dump(value: Any) -> Any:
    """Pydantic models (and lists of them) → plain data."""
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [dump(item) for item in value]
    return value


def fingerprint(*parts: object) -> int:
    """A short stable int binding a confirm token to a record's current state (id + status + target)."""
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode()).digest()
    return int.from_bytes(digest[:4], "big")


__all__ = ["call", "dump", "fingerprint", "tool_error"]
