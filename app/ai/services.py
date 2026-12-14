"""Services the AI tools use, built lazily on the tool call's DB session.

Tools are thin adapters: each accessor returns the same application service the matching REST route
uses, so REST and MCP stay at parity.
"""

from __future__ import annotations

from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings


class AiServices:
    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self._cache: dict[str, Any] = {}

    def _once(self, key: str, build: Any) -> Any:
        if key not in self._cache:
            self._cache[key] = build()
        return self._cache[key]


__all__ = ["AiServices"]
