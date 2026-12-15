"""Build custom flows without the visual builder: from a trigger (a tag, or a booking segment) and a
list of steps. Used by ``POST /admin/crm/flows/from-trigger`` and the AI tools.

``build_graph`` lays the steps out as one chain (trigger → steps → exit); ``FlowBuilder.from_trigger``
validates the graph against the emails and WhatsApp templates that may be used, simulates a sample
contact of that trigger, and only then saves it as a **draft** (publishing stays a separate step).

Segments (``domain/segmentation.py``) are not tags of their own: each one maps to the booking tags it
is computed from. S08–S10 and S14–S17 are tag combinations built in ActiveCampaign, and S12 (outside
Saudi Arabia) is an "or" of two tags; for those, build from a tag instead.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.errors import ValidationError
from app.modules.marketing.application.flows import sales_stages, sales_whatsapp_templates
from app.modules.marketing.domain import flows
from app.modules.marketing.infrastructure.flow_repository import FlowRepository
from app.modules.marketing.infrastructure.repositories import MarketingRepository

# Segment code -> (required tags, excluded tags, label). Entry happens with the booking (lead_created).
SEGMENT_TAGS: dict[str, tuple[tuple[str, ...], tuple[str, ...], str]] = {
    "S01": (("stage:mql",), (), "Hot and a decision maker"),
    "S02": (("time:month",), ("stage:mql",), "Hot, not a decision maker"),
    "S03": (("time:3months",), (), "Warm (within 3 months)"),
    "S04": (("time:exploring",), (), "Exploring"),
    "S05": (("plan:lead",), (), "Leadership plan (100+)"),
    "S06": (("plan:growth", "role:hr"), (), "Growth plan, HR"),
    "S07": (("plan:start",), (), "Start plan (10–49)"),
    "S11": (("committee:missing_dm",), (), "Decision maker missing"),
    "S13": (("email:personal",), (), "Personal email"),
}
NOT_BY_TAGS = {
    "S08": "built in ActiveCampaign from tags",
    "S09": "built in ActiveCampaign from tags",
    "S10": "invitees: use the dm_invited event or a tag trigger",
    "S12": "outside Saudi Arabia is geo:gcc or geo:other: build one flow per tag",
    "S14": "built in ActiveCampaign from tags",
    "S15": "built in ActiveCampaign from tags",
    "S16": "built in ActiveCampaign from tags",
    "S17": "built in ActiveCampaign from tags",
}
STEP_TYPES = ("send_email", "rep_task", "add_tag", "comment", "whatsapp", "wait", "crm_move", "crm_update")


class FlowBuildError(ValidationError):
    """The flow cannot be built or does not validate; ``issues`` says where."""

    def __init__(self, message: str, issues: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.issues = issues or []


@dataclass(frozen=True)
class Trigger:
    kind: str  # "tag" | "segment" | "stage"
    value: str  # the tag (group:value), the segment code (S01..) or the stage (lead:<id> / deal:<id>)

    def props(self) -> dict[str, Any]:
        if self.kind == "tag":
            return {"on": "tag_added", "value": self.value}
        if self.kind == "stage":
            if not flows.STAGE.match(self.value):
                raise FlowBuildError("stage looks like lead:<status id> or deal:<stage id>")
            return {"on": "stage", "value": self.value}
        if self.kind != "segment":
            raise FlowBuildError("trigger kind is tag, segment or stage")
        code = self.value.upper()
        if code in NOT_BY_TAGS:
            raise FlowBuildError(f"{code} cannot start a flow directly: {NOT_BY_TAGS[code]}")
        if code not in SEGMENT_TAGS:
            raise FlowBuildError(f"unknown segment {self.value!r}; use S01–S17")
        required, excluded, _ = SEGMENT_TAGS[code]
        return {"on": "event", "value": "lead_created", "require_tags": list(required),
                "exclude_tags": list(excluded), "require_lead": True}

    def sample_tags(self) -> list[str]:
        """Tags of a contact this trigger admits (for the simulation)."""
        if self.kind == "tag":
            return [self.value]
        if self.kind == "stage":
            return []
        return list(SEGMENT_TAGS.get(self.value.upper(), ((), (), ""))[0])

    def sample_events(self) -> list[dict[str, Any]]:
        return [{"on": "tag_added", "value": self.value, "after_hours": 0}] if self.kind == "tag" else []


def build_graph(
    trigger: Trigger,
    steps: list[dict[str, Any]],
    *,
    exit_tags: list[str] | None = None,
    exit_intent: int | None = None,
    reentry: str = "once",
) -> dict[str, Any]:
    """One chain: trigger → steps in order → exit. A step is ``{"type": ..., <its props>}``."""
    if not steps:
        raise FlowBuildError("add at least one step")
    if len(steps) > flows.MAX_NODES - 2:
        raise FlowBuildError(f"at most {flows.MAX_NODES - 2} steps")
    props = {
        **trigger.props(),
        "exit_tags": sorted(set(exit_tags if exit_tags is not None else flows.DEFAULT_EXIT_TAGS)),
        "reentry": reentry,
    }
    if exit_intent:
        props["exit_intent"] = exit_intent
    nodes: list[dict[str, Any]] = [{"id": "trigger", "type": "trigger", "props": props, "position": {"x": 0, "y": 0}}]
    edges: list[dict[str, Any]] = []
    previous = "trigger"
    for index, step in enumerate(steps, start=1):
        kind = step.get("type")
        if kind not in STEP_TYPES:
            raise FlowBuildError(f"step {index}: type must be one of {', '.join(STEP_TYPES)}")
        node_id = f"s{index}"
        nodes.append({"id": node_id, "type": kind, "props": {k: v for k, v in step.items() if k != "type"},
                      "position": {"x": 0, "y": index * 140}})
        edges.append({"id": f"e-{previous}-{node_id}", "source": previous, "target": node_id, "handle": "next"})
        previous = node_id
    nodes.append({"id": "end", "type": "exit", "props": {}, "position": {"x": 0, "y": (len(steps) + 1) * 140}})
    edges.append({"id": f"e-{previous}-end", "source": previous, "target": "end", "handle": "next"})
    return {"schema_version": flows.SCHEMA_VERSION, "nodes": nodes, "edges": edges}


async def studio_documents() -> list[dict[str, Any]]:
    """Email studio documents (messaging owns them, in its own session)."""
    from app.modules.messaging.infrastructure.database import messaging_session
    from app.modules.messaging.infrastructure.email_document_repository import EmailDocumentRepository

    async with messaging_session() as session:
        return await EmailDocumentRepository(session).list()


async def email_choices(
    session: AsyncSession, *, documents: list[dict[str, Any]] | None = None, repository: Any = None,
) -> list[dict[str, Any]]:
    """Emails a flow may send: published studio documents and ready marketing copy.

    ``documents`` / ``repository`` let a caller supply its own sources (the router passes its own)."""
    out: dict[str, dict[str, Any]] = {}
    for row in documents if documents is not None else await studio_documents():
        if row.get("published_version"):
            key = str(row["template_key"])
            out[key] = {"key": key, "source": "studio", "subject": None}
    for row in await (repository or MarketingRepository)(session).list_marketing_templates():
        key = str(row["template_key"])
        if row.get("ready") and key not in out:
            out[key] = {"key": key, "source": "copy", "subject": row.get("subject")}
    return sorted(out.values(), key=lambda c: c["key"])


async def graph_issues(
    session: AsyncSession, graph: dict[str, Any], *, emails: list[str] | None = None,
) -> list[dict[str, Any]]:
    if emails is None:
        emails = [choice["key"] for choice in await email_choices(session)]
    templates = sales_whatsapp_templates()
    whatsapp = [str(t["key"]) for t in templates] if templates is not None else None
    stage_rows = await sales_stages()
    stages = [str(row["key"]) for row in stage_rows] if stage_rows is not None else None
    return flows.validate(graph, emails=emails, whatsapp=whatsapp, stages=stages)


@dataclass(frozen=True)
class BuiltFlow:
    flow_id: str | None
    graph: dict[str, Any]
    issues: list[dict[str, Any]]
    simulation: dict[str, Any]


class FlowBuilder:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.repo = FlowRepository(session)

    async def from_trigger(
        self,
        *,
        name: str,
        trigger: Trigger,
        steps: list[dict[str, Any]],
        by: str,
        description: str | None = None,
        exit_tags: list[str] | None = None,
        exit_intent: int | None = None,
        reentry: str = "once",
        daily_cap: int = flows.DEFAULT_DAILY_CAP,
        save: bool = True,
    ) -> BuiltFlow:
        """Build, validate and simulate; save as a draft only when there are no errors (and ``save``)."""
        graph = build_graph(trigger, steps, exit_tags=exit_tags, exit_intent=exit_intent, reentry=reentry)
        issues = await graph_issues(self.session, graph)
        simulation = flows.simulate(graph, tags=trigger.sample_tags(), is_lead=True,
                                    events=trigger.sample_events(), email_key="sim-from-trigger")
        problems = flows.errors(issues)
        if problems:
            raise FlowBuildError("fix the steps before saving", problems)
        if not simulation.get("ok", True) or simulation.get("ended") in ("not_admitted", "step_limit"):
            raise FlowBuildError(
                f"a sample contact of this trigger does not get through the flow ({simulation.get('ended')}); "
                "check the exit tags and the trigger", simulation.get("issues") or [])
        flow_id = None
        if save:
            flow_id = secrets.token_hex(6)
            await self.repo.create(flow_id, name=name.strip(), description=description, graph=graph, by=by,
                                   daily_cap=daily_cap)
        return BuiltFlow(flow_id, graph, issues, simulation)


__all__ = ["NOT_BY_TAGS", "SEGMENT_TAGS", "STEP_TYPES", "BuiltFlow", "FlowBuildError", "FlowBuilder", "Trigger",
           "build_graph", "email_choices", "graph_issues", "studio_documents"]
