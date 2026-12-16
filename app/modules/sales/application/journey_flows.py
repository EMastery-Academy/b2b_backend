"""Edit the sales journeys (``/admin/crm/journeys`` and the AI tools) and read the one that runs.

A journey staff never touched runs its built-in graph (version 0). Publishing pins a new version for
customers who enter the journey afterwards; runs in progress keep their own copy. Switching a journey
off stops new runs at once and the running ones before their next message.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Protocol

from app.core.config import Settings
from app.modules.messaging.infrastructure.b2b_emails import MESSAGES
from app.modules.sales.domain import journey_flows as jf
from app.modules.sales.domain.automation_matrix import MARKETING_EMAIL_KEYS
from app.modules.sales.domain.whatsapp_catalog import CATALOG, parse_custom, parse_overrides, resolve
from app.modules.sales.infrastructure.journey_repository import JourneyConflict
from app.platform import flow_graph

logger = logging.getLogger("app.crm.journeys")
# Emails with their own sender or their own moment.
_NOT_FOR_JOURNEYS = frozenset({"webinar_invite", "meeting_cancelled", "meeting_reminder", "meeting_reschedule"})


class JourneyError(Exception):
    def __init__(self, code: str, message: str, *, issues: list[dict] | None = None, current: int | None = None) -> None:
        super().__init__(message)
        self.code = code  # not_found | invalid | conflict
        self.issues = issues or []
        self.current = current


class Store(Protocol):
    async def rows(self) -> dict[str, dict[str, Any]]: ...
    async def get(self, key: str) -> dict[str, Any] | None: ...
    async def save_draft(self, key: str, graph: dict[str, Any], *, base_revision: int, by: str | None) -> int: ...
    async def publish(self, key: str, graph: dict[str, Any], *, base_revision: int, by: str | None,
                      note: str | None) -> int: ...
    async def reset(self, key: str, *, base_revision: int, by: str | None) -> int: ...
    async def set_enabled(self, key: str, enabled: bool, *, by: str | None) -> None: ...
    async def versions(self, key: str) -> list[dict[str, Any]]: ...
    async def version(self, key: str, version: int) -> dict[str, Any] | None: ...
    async def run_counts(self) -> dict[str, dict[str, int]]: ...
    async def runs(self, key: str, *, limit: int = 50) -> list[dict[str, Any]]: ...


def built_in(key: str, settings: Settings) -> dict[str, Any]:
    return jf.default_graph(
        key, no_answer_after=timedelta(hours=float(settings.crm_no_answer_advance_hours)),
        nurture_after=timedelta(days=float(settings.crm_no_answer_nurture_days)))


def email_choices(published: list[str] | None = None) -> list[dict[str, Any]]:
    """Emails a journey can send: the Sales Academy emails, and published marketing copy (it carries the
    unsubscribe link). Internal alerts are not for customers."""
    sales = [k for k in MESSAGES if not k.startswith("internal_") and k not in _NOT_FOR_JOURNEYS]
    marketing = [k for k in published or [] if k.startswith("mkt_")]
    return [{"key": k, "marketing": k in MARKETING_EMAIL_KEYS or k.startswith("mkt_")}
            for k in sorted({*sales, *marketing})]


def whatsapp_choices(settings: Settings) -> list[dict[str, Any]]:
    custom, overrides = parse_custom(settings.crm_whatsapp_custom_templates), parse_overrides(settings.crm_whatsapp_templates)
    out = []
    for key in [*CATALOG, *custom]:
        entry = resolve(key, overrides, custom)
        if entry is not None:
            out.append({"key": key, "params": list(entry.body_params), "text": entry.draft})
    return out


async def published_email_keys() -> list[str]:
    from app.modules.messaging.infrastructure.database import messaging_session
    from app.modules.messaging.infrastructure.email_document_repository import EmailDocumentRepository

    async with messaging_session() as session:
        return [str(row["template_key"]) for row in await EmailDocumentRepository(session).list()
                if row.get("published_version")]


class JourneyDesk:
    def __init__(self, store: Store, settings: Settings, *, published_emails: list[str] | None = None) -> None:
        self._store = store
        self._settings = settings
        self._emails = email_choices(published_emails)
        self._whatsapp = whatsapp_choices(settings)

    # ------------------------------------------------------------------ reading

    def _known(self, key: str) -> None:
        if key not in jf.JOURNEYS:
            raise JourneyError("not_found", f"no journey '{key}'")

    def issues(self, key: str, graph: Any) -> list[dict]:
        return jf.validate(key, graph, emails=[e["key"] for e in self._emails],
                           whatsapp={w["key"]: tuple(w["params"]) for w in self._whatsapp})

    def catalog(self) -> dict[str, Any]:
        return {**jf.catalog(), "emails": self._emails, "whatsapp": self._whatsapp}

    def _summary(self, key: str, row: dict[str, Any] | None, counts: dict[str, int] | None) -> dict[str, Any]:
        row = row or {}
        live = row.get("published") or built_in(key, self._settings)
        return {
            **jf.describe(key),
            "enabled": row.get("enabled", True),
            "customized": row.get("published") is not None,
            "published_version": row.get("published_version") if row.get("published") else None,
            "published_at": row.get("published_at"),
            "published_by": row.get("published_by"),
            "draft_revision": int(row.get("draft_revision") or 0),
            "has_changes": row.get("draft") is not None and row["draft"] != live,
            "messages": sum(1 for n in live["nodes"] if n.get("type") in ("send_email", "whatsapp")),
            "runs_total": (counts or {}).get("runs_total", 0),
            "runs_active": (counts or {}).get("runs_active", 0),
        }

    async def list(self) -> list[dict[str, Any]]:
        rows, counts = await self._store.rows(), await self._store.run_counts()
        return [self._summary(key, rows.get(key), counts.get(key)) for key in jf.JOURNEYS]

    async def get(self, key: str) -> dict[str, Any]:
        self._known(key)
        row, counts = await self._store.get(key), await self._store.run_counts()
        live = (row or {}).get("published") or built_in(key, self._settings)
        draft = (row or {}).get("draft") or live
        return {**self._summary(key, row, counts.get(key)), "draft": draft, "published": live, "issues": self.issues(key, draft)}

    async def versions(self, key: str) -> list[dict[str, Any]]:
        self._known(key)
        return await self._store.versions(key)

    async def version(self, key: str, version: int) -> dict[str, Any]:
        self._known(key)
        graph = built_in(key, self._settings) if version == 0 else await self._store.version(key, version)
        if graph is None:
            raise JourneyError("not_found", "unknown version")
        return graph

    async def runs(self, key: str, *, limit: int = 50) -> list[dict[str, Any]]:
        self._known(key)
        return await self._store.runs(key, limit=limit)

    async def simulate(self, key: str, graph: Any = None, **sample: Any) -> dict[str, Any]:
        self._known(key)
        return jf.simulate(key, graph if graph is not None else (await self.get(key))["draft"], **sample)

    # ------------------------------------------------------------------ editing

    async def save(self, key: str, graph: dict[str, Any], *, base_revision: int, by: str | None) -> dict[str, Any]:
        self._known(key)
        try:
            revision = await self._store.save_draft(key, graph, base_revision=base_revision, by=by)
        except JourneyConflict as exc:
            raise _conflict(exc) from None
        return {"draft_revision": revision, "issues": self.issues(key, graph)}

    async def publish(self, key: str, *, base_revision: int, by: str | None, note: str | None = None) -> int:
        detail = await self.get(key)
        problems = flow_graph.errors(detail["issues"])
        if problems:
            raise JourneyError("invalid", "fix the journey before publishing", issues=problems)
        try:
            version = await self._store.publish(key, detail["draft"], base_revision=base_revision, by=by, note=note)
        except JourneyConflict as exc:
            raise _conflict(exc) from None
        logger.info("crm_journey_published", extra={"journey": key, "version": version, "by": by})
        return version

    async def restore(self, key: str, version: int, *, base_revision: int, by: str | None) -> dict[str, Any]:
        """Copy an older version (0 = built in) into the draft; publishing it is a separate step."""
        return await self.save(key, await self.version(key, version), base_revision=base_revision, by=by)

    async def reset(self, key: str, *, base_revision: int, by: str | None) -> dict[str, Any]:
        self._known(key)
        try:
            await self._store.reset(key, base_revision=base_revision, by=by)
        except JourneyConflict as exc:
            raise _conflict(exc) from None
        logger.info("crm_journey_reset", extra={"journey": key, "by": by})
        return await self.get(key)

    async def set_enabled(self, key: str, enabled: bool, *, by: str | None) -> None:
        self._known(key)
        await self._store.set_enabled(key, enabled, by=by)
        logger.info("crm_journey_switched", extra={"journey": key, "enabled": enabled, "by": by})


def _conflict(exc: JourneyConflict) -> JourneyError:
    return JourneyError("conflict", "the journey changed meanwhile", current=exc.current)


async def live_journey(key: str, settings: Settings) -> dict[str, Any]:
    """What runs for a customer entering the journey now: ``{"enabled", "version", "graph"}``.

    A graph that cannot be read (database trouble is raised and retried; a missing table or a broken
    document is not) falls back to the built-in one: customers must not lose their confirmation."""
    from sqlalchemy.exc import ProgrammingError

    from app.modules.sales.infrastructure.database import crm_session
    from app.modules.sales.infrastructure.journey_repository import JourneyRepository

    try:
        async with crm_session() as session:
            row = await JourneyRepository(session).get(key)
    except ProgrammingError:  # migration 20270223 not applied yet
        logger.warning("crm_journeys_table_missing")
        row = None
    if row is None:
        return {"enabled": True, "version": 0, "graph": built_in(key, settings)}
    graph, version = row.get("published"), int(row.get("published_version") or 0)
    if graph is None or flow_graph.errors(jf.validate(key, graph)):
        if graph is not None:
            logger.error("crm_journey_invalid_fallback", extra={"journey": key, "version": version})
        graph, version = built_in(key, settings), 0
    return {"enabled": bool(row["enabled"]), "version": version, "graph": graph}


__all__ = ["JourneyDesk", "JourneyError", "built_in", "email_choices", "live_journey", "published_email_keys",
           "whatsapp_choices"]
