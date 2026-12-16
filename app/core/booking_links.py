"""The retired self-booking page (Bitrix form on ``*.bitrix24.site``).

Staff schedule every meeting now, so no customer message may link that page. Editors refuse it
(email studio, marketing copy, WhatsApp templates, flows) and the senders check the final message
once more, because older stored copy or a template approved earlier may still carry it.
"""

from __future__ import annotations

import json
import re
from typing import Any

BLOCKED_REASON = "booking_link_blocked"
BLOCKED_MESSAGE = "links to the Bitrix booking page are not allowed: staff schedule the meeting"
_BOOKING = re.compile(r"bitrix24\.site|b24form", re.IGNORECASE)


def contains_booking_link(value: Any) -> bool:
    """True when a text, or anything JSON-like holding texts, mentions the booking page."""
    if value is None:
        return False
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return bool(_BOOKING.search(text))
