"""Which modules send which keyed emails, for the email studio library.

Messaging renders and stores the studio documents but may not import sales or marketing
(``tests/unit/test_module_boundaries.py``). Each sending module registers an ``EmailSource``
from the composition root (``app/api/v1/router.py``): where it sends each key, the extra keys it
knows (``mkt_*``), its nurture keys and, for marketing, the copy its emails use today.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

CopyRows = Callable[[AsyncSession], Awaitable[list[dict[str, Any]]]]


@dataclass(frozen=True)
class EmailSource:
    name: str
    used_by: Callable[[], dict[str, list[str]]] = dict
    keys: Callable[[], list[str]] = list
    nurture_keys: frozenset[str] = field(default_factory=frozenset)
    # Marketing copy rows: {template_key, subject, ready, heading, lines_json, button_label, button_url}.
    copy_rows: CopyRows | None = None


_SOURCES: dict[str, EmailSource] = {}


def register(source: EmailSource) -> None:
    _SOURCES[source.name] = source


def sources() -> list[EmailSource]:
    return list(_SOURCES.values())


def used_by() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for source in sources():
        for key, labels in source.used_by().items():
            out.setdefault(key, []).extend(labels)
    return {k: list(dict.fromkeys(v)) for k, v in out.items()}


def extra_keys() -> list[str]:
    return [key for source in sources() for key in source.keys()]


def nurture_keys() -> frozenset[str]:
    return frozenset().union(*(source.nurture_keys for source in sources()))


async def copy_rows(session: AsyncSession) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for source in sources():
        if source.copy_rows is not None:
            rows += await source.copy_rows(session)
    return rows
