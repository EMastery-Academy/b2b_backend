"""What other modules may import from marketing (pure functions, no I/O).

Sales uses the lead's segment for routing (senior reps, first-contact deadlines, the brief on the
CRM timeline), builds tracked / unsubscribe links into its journey emails and checks who owns the
marketing emails. Everything else between the two modules goes through outbox events:
``sales.milestone`` / ``sales.form_submitted`` in, ``marketing.sales_signal`` /
``marketing.unsubscribed`` out. ``tests/unit/test_module_boundaries.py`` enforces it.
"""

from __future__ import annotations

from app.modules.marketing.domain.events import MARKETING_EMAILS, marketing_owned_by_activecampaign
from app.modules.marketing.domain.segmentation import LeadSegment, clean_behavior, lead_segment, with_utm
from app.modules.marketing.domain.unsubscribe import click_url, unsubscribe_url

__all__ = [
    "MARKETING_EMAILS",
    "LeadSegment",
    "clean_behavior",
    "click_url",
    "lead_segment",
    "marketing_owned_by_activecampaign",
    "unsubscribe_url",
    "with_utm",
]
