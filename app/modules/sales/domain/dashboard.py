"""Sales-side stats shapes for the operations dashboard (funnel, messages, step feed).

Day ranges and series come from app/platform/reporting.py."""

from __future__ import annotations

from typing import Any

from app.platform.reporting import (  # noqa: F401 - re-exported for the routers
    DEFAULT_DAYS,
    MAX_DAYS,
    MAX_SERIES,
    OTHER,
    DayRange,
    RangeError,
    as_day,
    daily_series,
    day_range,
    delta,
    ksa_today,
    ratio,
)


FUNNEL_TAGS: tuple[str, ...] = (
    "SA-Registered",
    "SA-Booked",
    "SA-Attended",
    "SA-Quote",
    "SA-Won",
)
SIDE_TAGS: tuple[str, ...] = (
    "SA-NoBooking",
    "SA-NoShow",
    "SA-Nurture",
    "SA-Unsubscribed",
)

# Step actions that are customer messages (crm.workflow_steps.action).
MESSAGE_ACTIONS: tuple[str, ...] = ("email", "whatsapp")
STEP_STATUSES: tuple[str, ...] = ("succeeded", "failed", "skipped", "pending")

# Marketing contact tags are "<group>:<value>" (seg:hot, stage:sql, evt:demo_requested ...).
LEAD_GROUPS: dict[str, str] = {
    "source": "source",
    "utm_source": "ISNULL(NULLIF(utm_source, N''), N'(none)')",
    "country": "ISNULL(NULLIF(country_code, N''), N'(none)')",
    "stage": "ISNULL(stage, N'(none)')",
    "status": "status",
}


def funnel(counts: dict[str, int]) -> dict[str, Any]:
    """Tag counts → ordered funnel steps with conversion from the previous step and from the top."""
    steps = []
    top = counts.get(FUNNEL_TAGS[0], 0)
    prev: int | None = None
    for tag in FUNNEL_TAGS:
        n = counts.get(tag, 0)
        steps.append(
            {
                "tag": tag,
                "count": n,
                "from_previous": ratio(n, prev) if prev is not None else None,
                "from_top": ratio(n, top),
            }
        )
        prev = n
    return {
        "steps": steps,
        "exits": [{"tag": tag, "count": counts.get(tag, 0)} for tag in SIDE_TAGS],
    }


def message_totals(rows: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """``[{action, status, n}]`` → ``{action: {status: n, total: n}}`` for the message actions."""
    out: dict[str, dict[str, int]] = {
        action: {status: 0 for status in (*STEP_STATUSES, "total")}
        for action in MESSAGE_ACTIONS
    }
    for row in rows:
        action, status = row.get("action"), row.get("status")
        if action not in out:
            continue
        n = int(row.get("n") or 0)
        if status in out[action]:
            out[action][status] += n
        out[action]["total"] += n
    return out


def workflow_kind(workflow_id: str | None) -> str:
    """Which family a workflow id belongs to (ids are stable prefixes, see infrastructure/temporal.py)."""
    wid = workflow_id or ""
    if wid.startswith("crm-mkt-"):
        return "marketing"
    if wid.startswith("crm-seq-"):
        return "sequence"
    if wid.startswith("crm-nurture-"):
        return "nurture"
    if wid.startswith("crm-deal-"):
        return "deal"
    if wid.startswith("crm-lead-"):
        return "lead"
    if wid.startswith("crm-webinar"):
        return "campaign"
    return "other"
