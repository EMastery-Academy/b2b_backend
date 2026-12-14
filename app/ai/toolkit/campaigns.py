"""Email campaigns to a segment of leads (the same filters as the leads list), and their run logs.

``campaigns.send_to_segment`` is a bulk send, so it carries the finance capability and is always two
steps: the dry run counts who matches, who is excluded (unsubscribed, bounced, outside the test
recipients when not in production, duplicates) and how many days the daily cap needs; the confirmed call
starts the ``EmailCampaignWorkflow`` (batches, pauses, daily cap, one guarded step per recipient).
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any

from pydantic import Field

from app.ai.mcp.prompts import PROMPTS
from app.ai.toolkit import emails as _emails
from app.ai.toolkit.base import Input, Risk, ToolContext, tool
from app.core.mcp import Prompt, PromptArgument
from app.modules.identity.domain.scopes import CAMPAIGNS_SEND, SALES_READ, SALES_WRITE

RUNS_READ = (SALES_READ, SALES_WRITE, CAMPAIGNS_SEND)
SEND_MANY = (CAMPAIGNS_SEND,)


PROMPTS.append(Prompt(
    name="segment-email-campaign",
    title="Email a segment of leads",
    description="Pick an audience, check the email, dry-run the count and exclusions, then send on approval.",
    arguments=(
        PromptArgument("audience", "Who: a segment code (S01-S17), tag, funnel, stage, source or country", True),
        PromptArgument("email", "Email key to send (campaigns_keys lists them); ask if not given"),
    ),
    template=(
        "Plan an email campaign to the Sales Academy audience \"{audience}\" with email \"{email}\".\n"
        "1. Turn the audience into filters (read b2b://reference/segments and b2b://reference/tags if needed; "
        "leads_facets shows counts). Never run a campaign without a filter.\n"
        "2. campaigns_keys: the email must be one of them. emails_get / emails_preview it and show the "
        "subject, preheader and a short summary of the text. Offer emails_test to the user's own address.\n"
        "3. campaigns_audience_preview: report matched, sendable, each exclusion reason (unsubscribed, "
        "bounced, not_in_test_recipients outside production, duplicates), the daily cap and the days needed.\n"
        "4. Propose a campaign_id (lowercase, dashes, new) and run campaigns_send_to_segment with dry_run=true.\n"
        "5. Stop and ask the user to approve the exact numbers. Only after an explicit yes, call it again with "
        "dry_run=false and the confirm_token.\n"
        "6. Follow progress with campaigns_run and report sent / skipped / failed."
    ),
    scopes=RUNS_READ,
))


class AudienceIn(Input):
    """At least one filter is required: a campaign never goes to every lead."""

    tag: str | None = Field(default=None, max_length=40, description="Lead tag (e.g. SA-Hot)")
    segment: str | None = Field(default=None, pattern=r"^S[0-9]{2}$", description="Segment code S01-S17")
    segment_tag: str | None = Field(default=None, max_length=60)
    funnel: str | None = Field(default=None, max_length=20)
    stage: str | None = Field(default=None, max_length=40)
    source: str | None = Field(default=None, max_length=40)
    status: str | None = Field(default=None, max_length=20)
    utm_source: str | None = Field(default=None, max_length=200)
    country_code: str | None = Field(default=None, min_length=2, max_length=2)
    assigned_user_id: int | None = None
    q: str | None = Field(default=None, max_length=120)
    created_from: date | None = None
    created_to: date | None = None
    exclude_tags: list[str] = Field(default_factory=list, max_length=20)

    def filters(self) -> Any:
        from app.modules.sales.application.outreach import AudienceFilters

        filters = AudienceFilters(**self.model_dump())
        filters.validate()
        return filters


class NoInput(Input):
    pass


@tool("campaigns.keys", title="Emails a campaign can send", scopes=RUNS_READ)
async def keys(ctx: ToolContext, data: NoInput) -> dict[str, Any]:
    """Email keys allowed in a segment campaign (marketing emails: they carry the unsubscribe link)."""
    from app.modules.sales.application.outreach import campaign_keys

    return {"keys": campaign_keys()}


class PreviewIn(Input):
    template_key: str = Field(pattern=_emails.KEY_PATTERN)
    audience: AudienceIn


@tool("campaigns.audience_preview", title="Count a campaign audience", scopes=RUNS_READ)
async def audience_preview(ctx: ToolContext, data: PreviewIn) -> dict[str, Any]:
    """Who a campaign would reach, without sending: matched, sendable, exclusions by reason, 10 masked
    sample addresses, the daily cap and the days needed."""
    filters = data.audience.filters()
    async with _emails._crm_session() as session:
        plan = await _emails.guarded(_emails.outreach_service(session).plan_campaign(data.template_key, filters))
    return plan.summary()


class SendIn(Input):
    template_key: str = Field(pattern=_emails.KEY_PATTERN, description="One of campaigns.keys")
    audience: AudienceIn
    campaign_id: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{2,60}$",
                             description="A new id per campaign (e.g. hot-leads-dec-14); an id runs once")
    ctx: dict[str, Any] = Field(default_factory=dict, description="Extra template values")
    dry_run: bool = True
    confirm_token: str | None = None


@tool("campaigns.send_to_segment", title="Send an email campaign to a segment", scopes=SEND_MANY,
      risk=Risk.FINANCE, idempotent=False)
async def send_to_segment(ctx: ToolContext, data: SendIn) -> dict[str, Any]:
    """Email every sendable lead in an audience. Two steps: dry_run=true returns the counts, exclusions
    and a confirm_token; show them to the user, then call again with dry_run=false and the token. The
    token is bound to the audience and the number of recipients: if the audience changes, dry-run again.
    Sending runs in the background (daily cap, batches); follow it with campaigns.run."""
    filters = data.audience.filters()
    target = "|".join((data.campaign_id, data.template_key, json.dumps(filters.to_json(), sort_keys=True)))
    async with _emails._crm_session() as session:
        service = _emails.outreach_service(session)
        plan = await _emails.guarded(service.plan_campaign(data.template_key, filters))
        summary = plan.summary()
        revision = _emails.fingerprint(summary["sendable"], *sorted(r["email"] for r in plan.recipients))
        if data.dry_run:
            token = ctx.confirm_token(target, revision) if summary["sendable"] else None
            return {"dry_run": True, "campaign_id": data.campaign_id, "template_key": data.template_key, **summary,
                    "confirm_token": token}
        ctx.check_confirm(data.confirm_token, target, revision)
        result = await _emails.guarded(service.start_campaign(data.campaign_id, data.template_key, filters,
                                                              data.ctx, by=f"ai:{ctx.client}"))
    ctx.record("crm.email_campaign_started", "campaign", data.campaign_id, None,
               {"template_key": data.template_key, "filters": filters.to_json(), "sendable": summary["sendable"],
                "workflow_id": result.get("workflow_id")})
    return {"dry_run": False, **result}


class RunsIn(Input):
    limit: int = Field(default=20, ge=1, le=200)


@tool("campaigns.runs", title="Email campaign runs", scopes=RUNS_READ)
async def runs(ctx: ToolContext, data: RunsIn) -> dict[str, Any]:
    """Segment and webinar campaigns, newest first, with sent / skipped / failed / pending counts."""
    async with _emails._crm_session() as session:
        items = await _emails.outreach_service(session).campaign_runs(limit=data.limit)
    return {"items": items}


class RunIn(Input):
    campaign_id: str = Field(min_length=3, max_length=80, description="The campaign id or its workflow id")


@tool("campaigns.run", title="One email campaign run", scopes=RUNS_READ)
async def run(ctx: ToolContext, data: RunIn) -> dict[str, Any]:
    """One campaign's counts by status and its 50 most recent per-recipient steps."""
    async with _emails._crm_session() as session:
        return await _emails.outreach_service(session).campaign_run(data.campaign_id)
