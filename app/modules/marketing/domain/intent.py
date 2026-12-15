"""First-party B2B intent score (replaces ActiveCampaign site tracking + the "B2B Intent" score).

Points come from b2b_sales_academy/activecampaign-automations.md §5 (SALES-01). Each signal counts
at most once per contact per KSA day (crm.marketing_signals is unique on it), and the score is the
sum of the last ``WINDOW`` (points expire after 30 days, like the AC score).

    ≥ ALERT_AT (50)  rep task "high_intent" (at most once per ``ALERT_COOLDOWN``)
    ≥ 60             the warm / exploring nurture has reached its goal (domain/marketing_automations)

Pure and deterministic.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import timedelta

WINDOW = timedelta(days=30)
ALERT_AT = 50
ALERT_COOLDOWN = timedelta(days=30)

# signal -> points
POINTS: dict[str, int] = {
    "visited_pricing": 10,
    "visited_paths": 5,
    "visited_how": 5,
    "visited_ai": 5,
    "video_watched": 10,
    "story_video_watched": 10,
    "faq_qiwa": 10,
    "email_click": 15,
    "demo_requested": 20,
    "mql": 20,
    "offer_viewed": 15,  # opened the personalized price offer page (sales.company_page_viewed)
    "needs_submitted": 25,  # sent the needs-analysis form of their company page (same event)
}
PRICING_CLICK = 15  # beh:pricing_click_* (a package button)


def points_for(signal: str) -> int:
    if signal.startswith("pricing_click_"):
        return PRICING_CLICK
    return POINTS.get(signal, 0)


def scored(signals: Iterable[str]) -> list[tuple[str, int]]:
    """The signals that carry points, deduplicated, with their points."""
    out: list[tuple[str, int]] = []
    for signal in dict.fromkeys(s for s in signals if s):
        points = points_for(signal)
        if points:
            out.append((signal, points))
    return out


def email_key(email: str) -> str:
    """Stable, non-reversible key of a contact (sha256 of the lower-cased email)."""
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()
