"""Marketing-side stats shapes for the operations dashboard (contact tag groups).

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
)


TAG_GROUPS: tuple[str, ...] = ("seg", "stage", "evt", "src", "form", "beh", "flag")

def tag_groups(rows: list[dict[str, Any]], *, top: int = 12) -> list[dict[str, Any]]:
    """``[{tag, n}]`` → tags grouped by their ``group:`` prefix, biggest first within each group."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        tag = str(row.get("tag") or "")
        if not tag:
            continue
        group, sep, _ = tag.partition(":")
        name = group if sep and group in TAG_GROUPS else "other"
        groups.setdefault(name, []).append(
            {"tag": tag, "count": int(row.get("n") or 0)}
        )
    order = {name: i for i, name in enumerate((*TAG_GROUPS, "other"))}
    return [
        {
            "group": name,
            "tags": sorted(items, key=lambda item: (-item["count"], item["tag"]))[:top],
            "total": sum(i["count"] for i in items),
        }
        for name, items in sorted(groups.items(), key=lambda kv: order.get(kv[0], 99))
    ]
