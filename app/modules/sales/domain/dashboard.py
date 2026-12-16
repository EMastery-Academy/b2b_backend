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
    if wid.startswith("crm-journey-"):
        return "journey"
    if wid.startswith("crm-nurture-"):
        return "nurture"
    if wid.startswith("crm-deal-"):
        return "deal"
    if wid.startswith("crm-lead-"):
        return "lead"
    if wid.startswith("crm-webinar"):
        return "campaign"
    return "other"


# ---------------------------------------------------------------- funnel position (lead queries)
# Where a lead stands in the Sales Academy funnel, from its SA-* tags (lead or its deal): it has
# every tag in ``has`` and none in ``not_``. Positions are listed furthest first, so the first
# match is the lead's current position.
FUNNEL_POSITIONS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "won": (("SA-Won",), ()),
    "quoted": (("SA-Quote",), ("SA-Won",)),
    "attended": (("SA-Attended",), ("SA-Quote", "SA-Won")),
    "no_show": (("SA-NoShow",), ("SA-Attended", "SA-Quote", "SA-Won")),
    "booked": (("SA-Booked",), ("SA-Attended", "SA-NoShow", "SA-Quote", "SA-Won")),
    "registered": (("SA-Registered",), ("SA-Booked", "SA-Attended", "SA-NoShow", "SA-Quote", "SA-Won")),
}
# Side states that can hold alongside a position (filter only, not counted as a position).
FUNNEL_FLAGS: dict[str, str] = {"nurture": "SA-Nurture", "unsubscribed": "SA-Unsubscribed"}
FUNNEL_FILTERS: tuple[str, ...] = (*FUNNEL_POSITIONS, *FUNNEL_FLAGS)

# Tag families of the booking-answer segment that the lead list can filter and count.
SEGMENT_TAG_GROUPS: tuple[str, ...] = ("time", "plan", "role", "sector", "pain", "src", "geo", "stage", "committee", "email")


def funnel_position(tags: set[str] | frozenset[str]) -> str | None:
    """The furthest funnel position these SA-* tags reach (None: no SA tag yet)."""
    for position, (has, not_) in FUNNEL_POSITIONS.items():
        if all(tag in tags for tag in has) and not any(tag in tags for tag in not_):
            return position
    return None


def funnel_sql(funnel: str) -> tuple[str, dict[str, str]]:
    """A WHERE fragment (lead alias ``l``) for one ``FUNNEL_FILTERS`` value, with its bind params.
    Tags match the lead itself or the Bitrix deal converted from it."""
    if funnel in FUNNEL_FLAGS:
        has, not_ = (FUNNEL_FLAGS[funnel],), ()
    elif funnel in FUNNEL_POSITIONS:
        has, not_ = FUNNEL_POSITIONS[funnel]
    else:
        raise ValueError(f"unknown funnel filter: {funnel}")
    subject = "(t.lead_id = l.lead_id OR (l.bitrix_deal_id IS NOT NULL AND t.bitrix_deal_id = l.bitrix_deal_id))"
    params: dict[str, str] = {}
    parts: list[str] = []
    for i, tag in enumerate(has):
        params[f"fh{i}"] = tag
        parts.append(f"EXISTS (SELECT 1 FROM crm.lead_tags t WHERE {subject} AND t.tag = :fh{i})")
    if not_:
        names = []
        for i, tag in enumerate(not_):
            params[f"fn{i}"] = tag
            names.append(f":fn{i}")
        parts.append(f"NOT EXISTS (SELECT 1 FROM crm.lead_tags t WHERE {subject} AND t.tag IN ({', '.join(names)}))")
    return " AND ".join(parts), params


def segment_matches(segment_codes: list[str], segment_tags: list[str], *, segment: str | None, segment_tag: str | None) -> bool:
    """Python-side filter for the booking-answer segment (derived from payload_json, not stored)."""
    if segment and segment not in segment_codes:
        return False
    if segment_tag and segment_tag not in segment_tags:
        return False
    return True


def lead_facets(
    leads: list[dict[str, Any]], tags_by_lead: dict[str, set[str]]
) -> dict[str, dict[str, int]]:
    """Counts for the lead list's quick queries.

    ``leads`` carry ``lead_id``, ``status``, ``stage``, ``segments`` and ``segment_tags``;
    ``tags_by_lead`` maps a lead id to its SA-* tags (its deal's included)."""
    funnel: dict[str, int] = {key: 0 for key in FUNNEL_POSITIONS}
    funnel["none"] = 0
    flags: dict[str, int] = {key: 0 for key in FUNNEL_FLAGS}
    segments: dict[str, int] = {}
    tags: dict[str, int] = {}
    statuses: dict[str, int] = {}
    stages: dict[str, int] = {}
    for lead in leads:
        sa = tags_by_lead.get(str(lead["lead_id"]).upper(), set())
        position = funnel_position(sa)
        funnel[position or "none"] += 1
        for key, tag in FUNNEL_FLAGS.items():
            if tag in sa:
                flags[key] += 1
        for code in lead.get("segments") or []:
            segments[code] = segments.get(code, 0) + 1
        for tag in lead.get("segment_tags") or []:
            if tag.split(":", 1)[0] in SEGMENT_TAG_GROUPS:
                tags[tag] = tags.get(tag, 0) + 1
        statuses[str(lead.get("status") or "(none)")] = statuses.get(str(lead.get("status") or "(none)"), 0) + 1
        stages[str(lead.get("stage") or "(none)")] = stages.get(str(lead.get("stage") or "(none)"), 0) + 1
    return {
        "funnel": funnel,
        "flags": flags,
        "segments": dict(sorted(segments.items())),
        "tags": dict(sorted(tags.items(), key=lambda kv: (-kv[1], kv[0]))),
        "statuses": statuses,
        "stages": stages,
    }
