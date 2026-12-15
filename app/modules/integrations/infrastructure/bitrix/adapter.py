"""``CrmPort`` over the Bitrix24 REST API.

Uses the classic ``crm.lead.*`` / ``crm.deal.*`` methods: their field names (STATUS_ID,
STAGE_ID, EMAIL[], UF_CRM_*) match the outbound-webhook payloads and the form mapping.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Any

from app.core.config import Settings, get_settings
from app.modules.integrations.domain.conventions import BACKEND_TAG, first_value  # noqa: F401 - re-exported
from app.modules.integrations.infrastructure.bitrix.client import (
    BitrixClient,
    BitrixError,
    BitrixNotConfigured,
    FailoverBitrixClient,
)

LEAD_SELECT = ["*", "UF_*", "EMAIL", "PHONE"]
DEAL_SELECT = ["*", "UF_*"]


class BitrixCrmAdapter:
    def __init__(self, client: BitrixClient) -> None:
        self._client = client

    async def find_lead_by_origin(self, origin_id: str, originator: str = "mastery-backend") -> int | None:
        rows = await self._client.call(
            "crm.lead.list",
            {"filter": {"ORIGINATOR_ID": originator, "ORIGIN_ID": origin_id}, "select": ["ID"]},
        )
        return int(rows[0]["ID"]) if rows else None

    async def add_lead(self, fields: dict[str, Any]) -> int:
        return int(await self._client.call("crm.lead.add", {"fields": fields, "params": {"REGISTER_SONET_EVENT": "Y"}}))

    async def get_lead(self, lead_id: int) -> dict[str, Any] | None:
        return await self._get("crm.lead.get", lead_id)

    async def update_lead(self, lead_id: int, fields: dict[str, Any]) -> None:
        await self._client.call("crm.lead.update", {"id": lead_id, "fields": fields})

    async def get_deal(self, deal_id: int) -> dict[str, Any] | None:
        return await self._get("crm.deal.get", deal_id)

    async def update_deal(self, deal_id: int, fields: dict[str, Any]) -> None:
        await self._client.call("crm.deal.update", {"id": deal_id, "fields": fields})

    async def deals_for_lead(self, lead_id: int) -> list[dict[str, Any]]:
        return await self._client.call(
            "crm.deal.list",
            {"filter": {"LEAD_ID": lead_id}, "select": ["ID", "STAGE_ID", "CATEGORY_ID"], "order": {"ID": "DESC"}},
        ) or []

    async def get_contact(self, contact_id: int) -> dict[str, Any] | None:
        return await self._get("crm.contact.get", contact_id)

    async def list_deals(self, *, category_id: int | None, stages: list[str], limit: int = 50) -> list[dict[str, Any]]:
        """Newest-modified deals in these stages (one page, at most 50), with the contact's name
        merged in (NAME / LAST_NAME / COMPANY_TITLE as on a lead)."""
        flt: dict[str, Any] = {"STAGE_ID": stages}
        if category_id is not None:
            flt["CATEGORY_ID"] = category_id
        rows = await self._client.call(
            "crm.deal.list",
            {
                "filter": flt,
                "select": ["ID", "TITLE", "STAGE_ID", "CATEGORY_ID", "OPPORTUNITY", "CURRENCY_ID", "ASSIGNED_BY_ID",
                           "CONTACT_ID", "COMPANY_ID", "LEAD_ID", "DATE_CREATE", "DATE_MODIFY"],
                "order": {"DATE_MODIFY": "DESC"},
            },
        ) or []
        rows = list(rows)[: max(1, min(limit, 50))]
        def ids(key: str) -> list[int]:
            out = set()
            for r in rows:
                raw = str(r.get(key) or "").strip()
                if raw.isdigit() and int(raw) > 0:
                    out.add(int(raw))
            return sorted(out)

        contact_ids, company_ids = ids("CONTACT_ID"), ids("COMPANY_ID")
        contacts: dict[str, dict[str, Any]] = {}
        companies: dict[str, str] = {}
        if contact_ids:
            for c in await self._client.call(
                "crm.contact.list", {"filter": {"ID": contact_ids}, "select": ["ID", "NAME", "LAST_NAME", "EMAIL", "PHONE"]}
            ) or []:
                contacts[str(c.get("ID"))] = c
        if company_ids:
            for c in await self._client.call("crm.company.list", {"filter": {"ID": company_ids}, "select": ["ID", "TITLE"]}) or []:
                companies[str(c.get("ID"))] = str(c.get("TITLE") or "")
        out = []
        for r in rows:
            c = contacts.get(str(r.get("CONTACT_ID") or ""), {})
            out.append({
                **r,
                "NAME": c.get("NAME"),
                "LAST_NAME": c.get("LAST_NAME"),
                "EMAIL": c.get("EMAIL"),
                "PHONE": c.get("PHONE"),
                "COMPANY_TITLE": companies.get(str(r.get("COMPANY_ID") or "")) or None,
            })
        return out

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        rows = await self._client.call("user.get", {"ID": user_id})
        return rows[0] if rows else None

    async def find_duplicates(self, *, emails: list[str], phones: list[str]) -> dict[str, list[int]]:
        found: dict[str, list[int]] = {}
        for kind, values in (("EMAIL", emails), ("PHONE", phones)):
            values = [value for value in values if value]
            if not values:
                continue
            result = await self._client.call("crm.duplicate.findbycomm", {"type": kind, "values": values})
            if isinstance(result, dict):
                for entity, ids in result.items():
                    bucket = found.setdefault(entity.upper(), [])
                    bucket.extend(int(item) for item in ids if int(item) not in bucket)
        return found

    async def add_task(
        self, *, title: str, description: str, responsible_id: int, deadline_iso: str, bindings: list[str]
    ) -> int:
        result = await self._client.call(
            "tasks.task.add",
            {
                "fields": {
                    "TITLE": title,
                    "DESCRIPTION": description,
                    "RESPONSIBLE_ID": responsible_id,
                    "DEADLINE": deadline_iso,
                    "UF_CRM_TASK": bindings,
                    "TAGS": [BACKEND_TAG],
                }
            },
        )
        task = (result or {}).get("task") or {}
        return int(task.get("id") or 0)

    async def find_activity_by_origin(self, origin_id: str) -> int | None:
        rows = await self._client.call(
            "crm.activity.list",
            {"filter": {"ORIGINATOR_ID": "mastery-backend", "ORIGIN_ID": origin_id}, "select": ["ID"]},
        )
        return int(rows[0]["ID"]) if rows else None

    async def send_email_activity(
        self,
        *,
        owner_type_id: int,
        owner_id: int,
        communication: dict[str, Any],
        responsible_id: int,
        message_from: str,
        subject: str,
        html: str,
        origin_id: str,
    ) -> int:
        """Send an email from a user's Bitrix mailbox and record it on the CRM timeline.

        Bitrix sends as a side effect of creating a completed outgoing email activity
        (TYPE_ID 4, DIRECTION 2, COMPLETED Y). Never retried: a timeout after Bitrix created
        the activity would send the email twice — callers look it up by ``origin_id`` instead.
        """
        return int(
            await self._client.call(
                "crm.activity.add",
                {
                    "fields": {
                        "OWNER_TYPE_ID": owner_type_id,
                        "OWNER_ID": owner_id,
                        "TYPE_ID": 4,
                        "DIRECTION": 2,
                        "COMPLETED": "Y",
                        "SUBJECT": subject,
                        "DESCRIPTION": html,
                        "DESCRIPTION_TYPE": 3,
                        "RESPONSIBLE_ID": responsible_id,
                        "COMMUNICATIONS": [communication],
                        "SETTINGS": {"MESSAGE_FROM": message_from},
                        "ORIGINATOR_ID": "mastery-backend",
                        "ORIGIN_ID": origin_id,
                    }
                },
                retry=False,
            )
        )

    async def add_comment(self, *, entity_type: str, entity_id: int, text: str) -> int:
        return int(
            await self._client.call(
                "crm.timeline.comment.add",
                {"fields": {"ENTITY_ID": entity_id, "ENTITY_TYPE": entity_type, "COMMENT": f"{text}\n\n— {BACKEND_TAG}"}},
            )
        )

    async def start_process(self, *, template_id: int, document_id: list[str]) -> str:
        return str(
            await self._client.call(
                "bizproc.workflow.start", {"TEMPLATE_ID": template_id, "DOCUMENT_ID": document_id, "PARAMETERS": {}}
            )
        )

    async def list_process_templates(self) -> list[dict[str, Any]]:
        """CRM business-process templates (leads and deals).

        Bitrix only returns templates to portal administrators; a non-admin webhook gets an
        empty list, not an error.
        """
        return await self._client.list_all(
            "bizproc.workflow.template.list",
            {
                "select": ["ID", "NAME", "ENTITY", "DOCUMENT_TYPE", "AUTO_EXECUTE"],
                "filter": {"MODULE_ID": "crm", "ENTITY": ["CCrmDocumentLead", "CCrmDocumentDeal"]},
                "order": {"ID": "ASC"},
            },
        )

    def endpoint_status(self) -> list[dict[str, Any]]:
        status = getattr(self._client, "status", None)
        return status() if callable(status) else [{"endpoint": "webhook", "available": True}]

    async def profile(self) -> dict[str, Any]:
        return await self._client.call("profile") or {}

    async def is_admin(self) -> bool:
        return bool((await self.profile()).get("ADMIN"))

    async def list_statuses(self, entity_id: str) -> list[dict[str, Any]]:
        return await self._client.call(
            "crm.status.list", {"filter": {"ENTITY_ID": entity_id}, "order": {"SORT": "ASC"}}
        ) or []

    async def add_status(self, fields: dict[str, Any]) -> int:
        """crm.status.add (needs an administrator webhook). Not retried: it is not idempotent."""
        return int(await self._client.call("crm.status.add", {"fields": fields}, retry=False))

    async def list_userfields(self, entity: str) -> list[dict[str, Any]]:
        return await self._client.call(f"crm.{entity}.userfield.list", {"filter": {}}) or []

    async def add_userfield(self, entity: str, fields: dict[str, Any]) -> int:
        """crm.lead|deal.userfield.add (admin webhook). Not retried: not idempotent."""
        return int(await self._client.call(f"crm.{entity}.userfield.add", {"fields": fields}, retry=False))

    async def list_deal_categories(self) -> list[dict[str, Any]]:
        result = await self._client.call("crm.category.list", {"entityTypeId": 2})
        return (result or {}).get("categories") or []

    # ------------------------------------------------------------------ admin (CrmAdmin)

    async def _status_row(self, entity_id: str, status_id: str) -> dict[str, Any]:
        for row in await self.list_statuses(entity_id):
            if str(row.get("STATUS_ID")) == status_id:
                return row
        raise BitrixError("crm.status.list", "NOT_FOUND", f"{status_id} is not in {entity_id}")

    async def update_status(self, entity_id: str, status_id: str, fields: dict[str, Any]) -> None:
        row = await self._status_row(entity_id, status_id)
        await self._client.call("crm.status.update", {"id": int(row["ID"]), "fields": fields})

    async def delete_status(self, entity_id: str, status_id: str) -> None:
        """Not retried: a second delete after a timeout would answer NOT_FOUND anyway."""
        row = await self._status_row(entity_id, status_id)
        await self._client.call("crm.status.delete", {"id": int(row["ID"]), "params": {"FORCED": "N"}}, retry=False)

    async def any_in_status(self, entity: str, status_id: str, category_id: int | None = None) -> bool:
        if entity == "lead":
            flt: dict[str, Any] = {"STATUS_ID": status_id}
        else:
            flt = {"STAGE_ID": status_id}
            if category_id is not None:
                flt["CATEGORY_ID"] = category_id
        rows = await self._client.call(f"crm.{entity}.list", {"filter": flt, "select": ["ID"]})
        return bool(rows)

    async def entity_fields(self, entity: str) -> dict[str, Any]:
        return await self._client.call(f"crm.{entity}.fields", {}) or {}

    async def update_contact(self, contact_id: int, fields: dict[str, Any]) -> None:
        await self._client.call("crm.contact.update", {"id": contact_id, "fields": fields})

    async def add_contact(self, fields: dict[str, Any]) -> int:
        """Not retried: it is not idempotent."""
        return int(await self._client.call("crm.contact.add", {"fields": fields}, retry=False))

    async def add_deal(self, fields: dict[str, Any]) -> int:
        """Not retried: it is not idempotent (callers look for the lead's deal first)."""
        return int(await self._client.call("crm.deal.add", {"fields": fields, "params": {"REGISTER_SONET_EVENT": "Y"}},
                                           retry=False))

    async def move_deal_category(self, deal_id: int, category_id: int, stage_id: str) -> None:
        """crm.deal.update cannot change CATEGORY_ID; the universal crm.item.update can."""
        await self._client.call(
            "crm.item.update",
            {"entityTypeId": 2, "id": deal_id, "fields": {"categoryId": category_id, "stageId": stage_id}},
        )

    async def add_deal_category(self, name: str, sort: int) -> int:
        result = await self._client.call(
            "crm.category.add", {"entityTypeId": 2, "fields": {"name": name, "sort": sort}}, retry=False)
        return int(((result or {}).get("category") or {}).get("id"))

    async def update_deal_category(self, category_id: int, fields: dict[str, Any]) -> None:
        await self._client.call("crm.category.update", {"entityTypeId": 2, "id": category_id, "fields": fields})

    async def scopes(self) -> dict[str, list[str] | str]:
        """Scopes per endpoint (``webhook``, ``fallback``): a list, or the error code it answered."""
        endpoints = getattr(self._client, "_endpoints", None) or [("webhook", self._client)]
        out: dict[str, list[str] | str] = {}
        for name, client in endpoints:
            try:
                out[name] = sorted(str(item) for item in (await client.call("scope", {}) or []))
            except BitrixError as exc:
                out[name] = exc.code
        return out

    async def modified_since(self, entity: str, since_iso: str | None) -> list[dict[str, Any]]:
        if entity == "lead":
            method, select = "crm.lead.list", ["ID", "STATUS_ID", "DATE_MODIFY", "SOURCE_DESCRIPTION", "ORIGINATOR_ID"]
        else:
            method, select = "crm.deal.list", ["ID", "STAGE_ID", "DATE_MODIFY", "CATEGORY_ID", "LEAD_ID"]
        flt: dict[str, Any] = {}
        if since_iso:
            flt[">DATE_MODIFY"] = since_iso
        return await self._client.list_all(
            method,
            {"filter": flt, "select": select, "order": {"DATE_MODIFY": "ASC"}},
        )

    async def _get(self, method: str, entity_id: int) -> dict[str, Any] | None:
        try:
            return await self._client.call(method, {"id": entity_id})
        except BitrixError as exc:
            if exc.code in {"NOT_FOUND", "ERROR_NOT_FOUND"} or "Not found" in str(exc):
                return None
            raise


@lru_cache
def _client_for(webhook_url: str, timeout: float, rate: float) -> BitrixClient:
    return BitrixClient(webhook_url, timeout=timeout, requests_per_second=rate)


@lru_cache
def _failover_for(urls: tuple[str, ...], timeout: float, rate: float, cooldown: float) -> FailoverBitrixClient:
    names = ("webhook", "fallback", "fallback2")
    return FailoverBitrixClient(
        [(names[min(i, 2)], _client_for(url, timeout, rate)) for i, url in enumerate(urls)], cooldown=cooldown
    )


def bitrix_endpoints(settings: Settings) -> tuple[str, ...]:
    urls = [settings.bitrix24_webhook_url, getattr(settings, "bitrix24_fallback_webhook_url", None)]
    return tuple(dict.fromkeys(url.strip() for url in urls if url and url.strip()))


def bitrix_simulated(settings: Settings) -> bool:
    return (settings.crm_bitrix_mode or "live").strip().lower() == "simulate"


def bitrix_ready(settings: Settings) -> bool:
    """Bitrix (real, via any endpoint, or simulated) can be called."""
    return bitrix_simulated(settings) or bool(bitrix_endpoints(settings))


def get_crm_adapter(settings: Settings | None = None) -> BitrixCrmAdapter:
    """One rate-limited client per process and endpoint; the webhook first, then the fallback
    proxy (``FailoverBitrixClient``). ``CRM_BITRIX_MODE=simulate`` returns the in-DB simulator
    instead (never in production)."""
    resolved = settings or get_settings()
    if bitrix_simulated(resolved):
        if resolved.environment.lower() in {"production", "prod"}:
            raise BitrixNotConfigured("CRM_BITRIX_MODE=simulate is not allowed in production")
        from app.modules.integrations.infrastructure.bitrix.simulator import SimulatedBitrixAdapter

        return SimulatedBitrixAdapter()  # type: ignore[return-value]
    urls = bitrix_endpoints(resolved)
    timeout, rate = resolved.bitrix24_timeout_seconds, resolved.bitrix24_requests_per_second
    if not urls:
        return BitrixCrmAdapter(BitrixClient(None))
    if len(urls) == 1:
        return BitrixCrmAdapter(_client_for(urls[0], timeout, rate))
    cooldown = getattr(resolved, "bitrix24_failover_cooldown_seconds", 300.0)
    return BitrixCrmAdapter(_failover_for(urls, timeout, rate, cooldown))  # type: ignore[arg-type]
