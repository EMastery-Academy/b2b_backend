"""Emails the team sends on purpose: one keyed email to one lead, or a campaign to a lead segment.

Both go through the same guarded step as the journeys (``workflows.activities.crm_step``), so the
existing rules apply unchanged: outside production only CRM_TEST_RECIPIENTS receive anything,
unsubscribed contacts are skipped, marketing emails carry the unsubscribe link (production refuses to
send one without it), and a step key never sends twice.

- ``send_to_lead``: a lead's email (Bitrix lead/deal context when the lead has one, so the rep, the
  meeting and the company page fill in), recorded in the lead's timeline (``crm-lead-<id>`` steps) and
  sent to ActiveCampaign as the ``b2b_email_sent`` event (best effort).
- ``plan_campaign`` / ``start_campaign``: the audience uses the same filters as ``GET /admin/crm/leads``
  (tag, segment S01–S17, segment tag, funnel, stage, source, status, country, dates…). The plan counts
  who would receive it and why the rest are left out; starting runs ``EmailCampaignWorkflow``
  (daily cap, batches with a pause, one guarded step per recipient = the run log).
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.config import Settings
from app.core.errors import ConflictError, NotFoundError, ValidationError
from app.modules.messaging.application.b2b_email import recipient_allowed
from app.modules.sales.domain.automation_matrix import MARKETING_EMAIL_KEYS, Tag
from app.modules.sales.domain.dashboard import FUNNEL_FILTERS, DayRange, segment_matches

AUDIENCE_CAP = 5000
# Set on a contact when its mailbox bounced (by the provider webhook or by hand); campaigns skip it.
BOUNCED_TAG = "SA-Bounced"
CAMPAIGN_PREFIX = "crm-campaign-"
MANUAL_WORKFLOW = "crm-manual-email"
SENT_EVENT = "b2b_email_sent"
_CAMPAIGN_ID = re.compile(r"^[a-z0-9][a-z0-9-]{2,60}$")

StepRunner = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def mask_email(email: str | None) -> str:
    if not email or "@" not in email:
        return ""
    local, _, domain = email.partition("@")
    return f"{local[:2]}***@{domain}"


def known_keys() -> list[str]:
    """Every customer email key the senders know (studio library), internal ones excluded."""
    from app.modules.messaging.application import email_catalog
    from app.modules.messaging.infrastructure import email_documents as studio

    keys = [*studio.studio_keys(), *email_catalog.extra_keys()]
    return [key for key in dict.fromkeys(keys) if key not in studio.INTERNAL_KEYS]


def campaign_keys() -> list[str]:
    """Keys a segment campaign may send: marketing emails (they carry the unsubscribe link)."""
    return sorted({*MARKETING_EMAIL_KEYS, *(key for key in known_keys() if key.startswith("mkt_"))})


@dataclass
class AudienceFilters:
    """The same filters as ``GET /admin/crm/leads``."""

    tag: str | None = None
    segment: str | None = None
    segment_tag: str | None = None
    funnel: str | None = None
    stage: str | None = None
    source: str | None = None
    status: str | None = None
    utm_source: str | None = None
    country_code: str | None = None
    assigned_user_id: int | None = None
    q: str | None = None
    created_from: date | None = None
    created_to: date | None = None
    exclude_tags: list[str] = field(default_factory=list)

    def validate(self) -> None:
        if self.funnel and self.funnel not in FUNNEL_FILTERS:
            raise ValidationError(f"funnel must be one of {', '.join(FUNNEL_FILTERS)}")
        if self.segment and not re.fullmatch(r"S[0-9]{2}", self.segment):
            raise ValidationError("segment is a code S01-S17")
        if not any((self.tag, self.segment, self.segment_tag, self.funnel, self.stage, self.source, self.status,
                    self.utm_source, self.country_code, self.assigned_user_id is not None, self.q,
                    self.created_from, self.created_to)):
            raise ValidationError("Pick at least one audience filter (a campaign never goes to every lead)")

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("created_from", "created_to"):
            if data[key] is not None:
                data[key] = data[key].isoformat()
        return data

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> AudienceFilters:
        values = dict(data)
        for key in ("created_from", "created_to"):
            if isinstance(values.get(key), str):
                values[key] = date.fromisoformat(values[key])
        return cls(**{k: v for k, v in values.items() if k in cls.__dataclass_fields__})


async def _tagged_emails(session: AsyncSession, tags: list[str]) -> dict[str, set[str]]:
    from sqlalchemy import bindparam

    result = await session.execute(
        text("SELECT DISTINCT LOWER(email) AS email, tag FROM crm.lead_tags WHERE tag IN :tags AND email IS NOT NULL")
        .bindparams(bindparam("tags", expanding=True)),
        {"tags": tags},
    )
    found: dict[str, set[str]] = {}
    for row in result.mappings().all():
        found.setdefault(str(row["email"]).strip(), set()).add(str(row["tag"]))
    return found


async def resolve_audience(session: AsyncSession, filters: AudienceFilters) -> list[dict[str, Any]]:
    """Leads matching the filters (newest first, capped), with their derived segments."""
    from app.modules.marketing.public import lead_segment
    from app.modules.sales.infrastructure.dashboard_queries import SalesDashboardQueries

    rows, _ = await SalesDashboardQueries(session).list_leads(
        limit=AUDIENCE_CAP, offset=0, funnel=filters.funnel, stage=filters.stage, q=filters.q,
        source=filters.source, status=filters.status, utm_source=filters.utm_source,
        country_code=filters.country_code, assigned_user_id=filters.assigned_user_id, tag=filters.tag,
        created_from=DayRange(filters.created_from, filters.created_from).start_utc if filters.created_from else None,
        created_to=DayRange(filters.created_to, filters.created_to).end_utc if filters.created_to else None,
    )
    leads = []
    for row in rows:
        if filters.segment or filters.segment_tag:
            seg = lead_segment(row)
            if not segment_matches(seg.segments, seg.tags(), segment=filters.segment, segment_tag=filters.segment_tag):
                continue
        leads.append(row)
    return leads


@dataclass
class CampaignPlan:
    matched: int
    recipients: list[dict[str, Any]]
    excluded: dict[str, int]
    daily_cap: int

    def summary(self, *, sample: int = 10) -> dict[str, Any]:
        sendable = len(self.recipients)
        return {
            "matched": self.matched,
            "sendable": sendable,
            "excluded": {k: v for k, v in self.excluded.items() if v},
            "sample": [mask_email(r["email"]) for r in self.recipients[:sample]],
            "daily_cap": self.daily_cap,
            "days_needed": max(1, math.ceil(sendable / self.daily_cap)) if sendable else 0,
            "deferred_by_daily_cap": max(0, sendable - self.daily_cap),
        }


class EmailOutreachService:
    def __init__(self, session: AsyncSession, settings: Settings, *, step_runner: StepRunner | None = None,
                 starter: Any = None, marketing: Any = None) -> None:
        self.session = session
        self.settings = settings
        self._step_runner = step_runner
        self._starter = starter
        self._marketing = marketing

    # ------------------------------------------------------------------ one lead

    async def _lead(self, lead_id: UUID) -> dict[str, Any]:
        from app.modules.sales.infrastructure.repositories import CrmRepository

        row = await CrmRepository(self.session).get_lead(lead_id)
        if row is None:
            raise NotFoundError("Lead not found")
        return row

    async def plan_lead_send(self, key: str, *, lead_id: UUID | None = None, email: str | None = None) -> dict[str, Any]:
        """Who would receive ``key`` and whether the send rules let it through (sends nothing)."""
        if key not in known_keys():
            raise ValidationError(f"Unknown email key {key!r}; list them with the email studio")
        if (lead_id is None) == (email is None):
            raise ValidationError("Give exactly one of lead_id or email")
        lead = await self._lead(lead_id) if lead_id is not None else None
        to = ((lead or {}).get("email") if lead else email) or ""
        to = to.strip().lower()
        blocked: list[str] = []
        if not to or "@" not in to:
            blocked.append("no_email")
        elif not recipient_allowed(self.settings, to):
            blocked.append("not_in_test_recipients")
        else:
            tagged = await _tagged_emails(self.session, [Tag.UNSUBSCRIBED.value, BOUNCED_TAG])
            if Tag.UNSUBSCRIBED.value in tagged.get(to, set()) and (key in MARKETING_EMAIL_KEYS or lead is None):
                blocked.append("unsubscribed")
            if BOUNCED_TAG in tagged.get(to, set()):
                blocked.append("bounced")
        entity, bitrix_id = None, None
        if lead:
            if lead.get("bitrix_deal_id"):
                entity, bitrix_id = "deal", int(lead["bitrix_deal_id"])
            elif lead.get("bitrix_lead_id"):
                entity, bitrix_id = "lead", int(lead["bitrix_lead_id"])
        return {
            "key": key, "to": mask_email(to), "lead_id": str(lead_id) if lead_id else None,
            "company": (lead or {}).get("company"), "crm_record": f"{entity}:{bitrix_id}" if entity else None,
            "marketing": key in MARKETING_EMAIL_KEYS, "blocked": blocked, "will_send": not blocked,
        }

    async def send_to_lead(self, key: str, *, lead_id: UUID | None = None, email: str | None = None,
                           ctx: dict[str, Any] | None = None, by: str = "admin") -> dict[str, Any]:
        plan = await self.plan_lead_send(key, lead_id=lead_id, email=email)
        if plan["blocked"]:
            return {**plan, "status": "skipped", "detail": ", ".join(plan["blocked"])}
        lead = await self._lead(lead_id) if lead_id is not None else None
        to = ((lead or {}).get("email") if lead else email or "").strip().lower()
        stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
        extra = {k: v for k, v in (ctx or {}).items() if isinstance(k, str)}
        if lead and plan["crm_record"]:
            entity, _, bitrix_id = plan["crm_record"].partition(":")
            cmd = {
                "workflow_id": f"crm-lead-{lead['lead_id']}", "step_key": f"manual:{key}:{stamp}", "action": "email",
                "entity": entity, "bitrix_id": int(bitrix_id), "lead_id": str(lead["lead_id"]),
                "params": {**extra, "template": key},
            }
        else:
            workflow_id = f"crm-lead-{lead['lead_id']}" if lead else MANUAL_WORKFLOW
            digest = hashlib.sha256(to.encode()).hexdigest()[:12]
            cmd = {
                "workflow_id": workflow_id, "step_key": f"manual:{key}:{digest}:{stamp}", "action": "campaign_email",
                "entity": "campaign", "bitrix_id": 0,
                "params": {"template": key, "email": to, "name": (lead or {}).get("full_name"),
                           "company": (lead or {}).get("company"), "extra": extra},
            }
        result = await self._run_step(cmd)
        event = None
        if result.get("status") == "succeeded":
            event = await self._track(to, key, by)
        return {**plan, "status": result.get("status"), "ref": result.get("ref"), "detail": result.get("detail"),
                "activecampaign_event": event, "timeline": cmd["workflow_id"]}

    async def _run_step(self, cmd: dict[str, Any]) -> dict[str, Any]:
        if self._step_runner is not None:
            return await self._step_runner(cmd)
        from app.modules.sales.workflows.activities import crm_step

        return await crm_step(cmd)

    async def _track(self, email: str, key: str, by: str) -> str | None:
        platform = self._marketing
        if platform is None:
            try:
                from app.modules.integrations.infrastructure.registry import get_marketing_platform

                platform = get_marketing_platform(self.settings)
            except Exception:  # noqa: BLE001 - best effort
                return None
        if platform is None:
            return None
        try:
            return SENT_EVENT if await platform.track_event(email, SENT_EVENT, f"{key} by {by}"[:200]) else None
        except Exception:  # noqa: BLE001 - best effort
            return None

    # ------------------------------------------------------------------ segment campaigns

    async def plan_campaign(self, key: str, filters: AudienceFilters) -> CampaignPlan:
        if key not in campaign_keys():
            raise ValidationError(
                f"{key!r} is not a marketing email; campaigns send only emails that carry the unsubscribe link "
                f"({', '.join(campaign_keys()[:12])}…)")
        filters.validate()
        leads = await resolve_audience(self.session, filters)
        skip_tags = [Tag.UNSUBSCRIBED.value, BOUNCED_TAG, *filters.exclude_tags]
        tagged = await _tagged_emails(self.session, sorted(set(skip_tags)))
        excluded = {"no_email": 0, "duplicate_email": 0, "unsubscribed": 0, "bounced": 0, "excluded_tag": 0,
                    "not_in_test_recipients": 0}
        seen: set[str] = set()
        recipients: list[dict[str, Any]] = []
        for lead in leads:
            email = str(lead.get("email") or "").strip().lower()
            if "@" not in email:
                excluded["no_email"] += 1
                continue
            if email in seen:
                excluded["duplicate_email"] += 1
                continue
            seen.add(email)
            tags = tagged.get(email, set())
            if Tag.UNSUBSCRIBED.value in tags:
                excluded["unsubscribed"] += 1
                continue
            if BOUNCED_TAG in tags:
                excluded["bounced"] += 1
                continue
            if tags & set(filters.exclude_tags):
                excluded["excluded_tag"] += 1
                continue
            if not recipient_allowed(self.settings, email):
                excluded["not_in_test_recipients"] += 1
                continue
            recipients.append({"subject_key": f"lead:{lead['lead_id']}", "email": email,
                               "name": lead.get("full_name"), "company": lead.get("company")})
        return CampaignPlan(matched=len(leads), recipients=recipients, excluded=excluded,
                            daily_cap=self.settings.crm_campaign_daily_cap)

    async def start_campaign(self, campaign_id: str, key: str, filters: AudienceFilters,
                             ctx: dict[str, Any] | None = None, *, by: str = "admin") -> dict[str, Any]:
        if not self.settings.crm_email_campaigns_enabled:
            raise ConflictError("Email campaigns are switched off (CRM_EMAIL_CAMPAIGNS_ENABLED)")
        if not _CAMPAIGN_ID.fullmatch(campaign_id):
            raise ValidationError("campaign_id: 3-61 lowercase letters, digits and dashes")
        plan = await self.plan_campaign(key, filters)
        if not plan.recipients:
            raise ValidationError("Nobody in this audience can receive the email")
        spec = {
            "campaign_id": campaign_id, "template": key, "filters": filters.to_json(), "extra": dict(ctx or {}),
            "daily_cap": self.settings.crm_campaign_daily_cap, "batch_size": self.settings.crm_campaign_batch_size,
            "pause_seconds": self.settings.crm_campaign_batch_pause_seconds, "by": by,
        }
        starter = self._starter
        if starter is None:
            from app.modules.sales.infrastructure.temporal import LazyCrmStarter

            starter = LazyCrmStarter(self.settings)
        try:
            workflow_id = await starter.start_email_campaign(campaign_id, spec)
        except Exception as exc:  # noqa: BLE001 - WorkflowAlreadyStartedError or Temporal down
            raise ConflictError(f"Campaign not started: {exc}") from exc
        return {**plan.summary(), "campaign_id": campaign_id, "workflow_id": workflow_id, "started": True}

    async def campaign_runs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Every campaign (webinar included) with its per-recipient outcomes, newest first."""
        result = await self.session.execute(text(
            """
            SELECT TOP (:limit) workflow_id, MIN(created_at) AS started_at, MAX(executed_at) AS last_sent_at,
                   SUM(CASE WHEN status = N'succeeded' THEN 1 ELSE 0 END) AS sent,
                   SUM(CASE WHEN status = N'skipped' THEN 1 ELSE 0 END) AS skipped,
                   SUM(CASE WHEN status = N'failed' THEN 1 ELSE 0 END) AS failed,
                   SUM(CASE WHEN status = N'pending' THEN 1 ELSE 0 END) AS pending
            FROM crm.workflow_steps
            WHERE workflow_id LIKE N'crm-campaign-%' OR workflow_id LIKE N'crm-webinar-%'
            GROUP BY workflow_id ORDER BY MIN(created_at) DESC
            """), {"limit": min(max(limit, 1), 200)})
        return [dict(row) for row in result.mappings().all()]

    async def campaign_run(self, campaign_id: str, *, limit: int = 200) -> dict[str, Any]:
        workflow_id = campaign_id if campaign_id.startswith(("crm-campaign-", "crm-webinar-")) \
            else CAMPAIGN_PREFIX + campaign_id
        result = await self.session.execute(text(
            """
            SELECT TOP (:limit) step_key, status, provider_reference, detail, error, created_at, executed_at
            FROM crm.workflow_steps WHERE workflow_id = :id ORDER BY created_at DESC
            """), {"id": workflow_id, "limit": min(max(limit, 1), 1000)})
        steps = [dict(row) for row in result.mappings().all()]
        if not steps:
            raise NotFoundError("No campaign run with this id yet")
        counts: dict[str, int] = {}
        for step in steps:
            counts[step["status"]] = counts.get(step["status"], 0) + 1
        return {"workflow_id": workflow_id, "counts": counts, "recent": steps[:50]}


__all__ = [
    "AUDIENCE_CAP",
    "AudienceFilters",
    "BOUNCED_TAG",
    "CampaignPlan",
    "EmailOutreachService",
    "campaign_keys",
    "known_keys",
    "mask_email",
    "resolve_audience",
]
