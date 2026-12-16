"""See and steer a lead's automations: its journey, sequences, nurture series and deal journey.

Shared by the REST routes (``/admin/crm/leads/{id}/journey``) and the AI tools (parity).

- ``state``: every workflow the lead has (``crm.workflow_executions``) with its live Temporal
  status and, while it runs, its own ``state`` query (stage, next step, no-answer ladder …).
- ``stop``: send ``cancel`` to everything still running. Nothing else is sent to the customer;
  the CRM record is not touched. A rep's next change in the CRM wakes a new lead journey, which
  skips every step already done (the step log is per workflow id).
- ``wake``: the lead journey re-reads the CRM now (or starts if it never did).
"""

from __future__ import annotations

from typing import Any

from app.core.errors import NotFoundError
from app.modules.sales.infrastructure.temporal import lead_workflow_id
from app.modules.sales.workflows.nurture_workflow import nurture_workflow_id


async def journey_lead_key(repo: Any, row: dict[str, Any]) -> str:
    """The lead id exactly as its running journey spells it. Workflow ids are case-sensitive
    (crm-lead-82CB… and crm-lead-82cb… are two journeys) while SQL Server compares them without
    case: always reuse the recorded journey id, else the database's spelling of the lead id,
    never an id typed into a URL (a second journey would re-send the messages keyed by time)."""
    lead_id = str(row["lead_id"])
    for item in await repo.executions_for_lead(lead_id, row.get("bitrix_deal_id")):
        workflow_id = str(item.get("workflow_id") or "")
        if item.get("kind") == "lead" and workflow_id.lower().startswith("crm-lead-"):
            return workflow_id[len("crm-lead-"):]
    return lead_id


def _plain(row: dict[str, Any]) -> dict[str, Any]:
    return {key: (value.isoformat() if hasattr(value, "isoformat") else value) for key, value in row.items()}


class JourneyControl:
    def __init__(self, repo: Any, starter: Any) -> None:
        self._repo = repo
        self._starter = starter

    async def _lead(self, lead_id: Any) -> dict[str, Any]:
        row = await self._repo.get_lead(lead_id)
        if row is None:
            raise NotFoundError("Lead not found")
        return row

    async def _workflow_ids(self, row: dict[str, Any]) -> list[dict[str, Any]]:
        """Lead + deal journeys (``crm.workflow_executions``), the sequences they started (their
        ``start_sequence`` steps hold the sequence's workflow id) and the lead's nurture series."""
        lead_id = await journey_lead_key(self._repo, row)
        executions = await self._repo.executions_for_lead(lead_id, row.get("bitrix_deal_id"))
        main = lead_workflow_id(lead_id)
        if main not in {item["workflow_id"] for item in executions}:
            executions = [{"workflow_id": main, "kind": "lead", "status": None}, *executions]
        steps = await self._repo.list_steps([item["workflow_id"] for item in executions])
        extra = [
            {"workflow_id": str(step["provider_reference"]),
             "kind": "sequence" if step["action"] == "start_sequence" else "journey", "status": None}
            for step in steps
            if step["action"] in ("start_sequence", "start_journey")
            and str(step.get("provider_reference") or "").startswith(("crm-seq-", "crm-journey-"))
        ]
        extra.append({"workflow_id": nurture_workflow_id(lead_id), "kind": "nurture", "status": None})
        known = {item["workflow_id"] for item in executions}
        for item in extra:
            if item["workflow_id"] not in known:
                known.add(item["workflow_id"])
                executions.append(item)
        return executions

    async def state(self, lead_id: Any) -> dict[str, Any]:
        row = await self._lead(lead_id)
        out = []
        for item in await self._workflow_ids(row):
            live = await self._starter.describe_workflow(item["workflow_id"])
            out.append({"execution": _plain(item), "temporal": live})
        return {
            "lead_id": str(row["lead_id"]),
            "lead_status": row.get("status"),
            "stage": row.get("stage"),
            "bitrix_lead_id": row.get("bitrix_lead_id"),
            "bitrix_deal_id": row.get("bitrix_deal_id"),
            "workflows": out,
        }

    async def running(self, lead_id: Any) -> list[str]:
        row = await self._lead(lead_id)
        ids = []
        for item in await self._workflow_ids(row):
            live = await self._starter.describe_workflow(item["workflow_id"])
            if live is not None and live.get("status") == "running":
                ids.append(item["workflow_id"])
        return ids

    async def stop(self, lead_id: Any, workflow_ids: list[str] | None = None) -> dict[str, Any]:
        """Cancel ``workflow_ids`` (default: all running ones of the lead); ids of other leads are refused."""
        running = await self.running(lead_id)
        targets = running if workflow_ids is None else [wid for wid in workflow_ids if wid in running]
        refused = [wid for wid in (workflow_ids or []) if wid not in running]
        stopped = [wid for wid in targets if await self._starter.cancel_workflow(wid)]
        return {"lead_id": str(lead_id), "stopped": stopped, "not_running": refused}

    async def wake(self, lead_id: Any) -> dict[str, Any]:
        row = await self._lead(lead_id)
        if row.get("status") == "deleted":
            raise NotFoundError("The lead was deleted in the CRM: its journey is not restarted")
        key = await journey_lead_key(self._repo, row)
        await self._starter.signal_lead_journey(key)
        return {"workflow_id": lead_workflow_id(key)}


async def wake_after_move(repo: Any, starter: Any, entity: str, entity_id: str | int) -> str | None:
    """After a move made through the API: wake the journey now instead of waiting for the CRM's
    outbound webhook (which also arrives; a second wake is harmless). Returns the workflow id."""
    if entity == "deal":
        return await starter.signal_deal_journey(int(entity_id))
    row = await repo.get_lead_by_bitrix(int(entity_id))
    if row is None or row.get("status") == "deleted":
        return None
    key = await journey_lead_key(repo, row)
    await starter.signal_lead_journey(key)
    return lead_workflow_id(key)


__all__ = ["JourneyControl", "journey_lead_key", "wake_after_move"]
