"""Sales' entry in the email studio library: the journey emails each matrix row / sequence sends."""

from __future__ import annotations

from app.modules.messaging.application.email_catalog import EmailSource
from app.modules.sales.domain.automation_matrix import ALL_ROWS, MARKETING_EMAIL_KEYS


def _used_by() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in ALL_ROWS:
        if r.channel == "email" and r.message:
            out.setdefault(r.message, []).append(f"{r.phase} · row {r.row}")
    out["meeting_cancelled"] = ["meeting cancelled by staff"]
    return out


def email_source() -> EmailSource:
    return EmailSource(name="sales", used_by=_used_by, nurture_keys=frozenset(MARKETING_EMAIL_KEYS))
