"""The result email of an assessment. No button (customer emails carry plain links only)."""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.modules.sales.domain.assessments import BAND_LABELS


def result_email(settings: Settings, *, view: dict[str, Any], name: str, to: str, url: str):
    from app.modules.messaging.domain.models import OutboundEmail
    from app.modules.messaging.infrastructure.templates import render_email

    level = view["level"]
    subject = f"نتيجتك في {view['title']}: {view['score']} من 100"
    details = [("درجتك", f"{view['score']} / 100"), ("مستوى الفريق", level["name"]),
               *((axis["label"], f"{BAND_LABELS[axis['band']]} ({axis['percent']}%)") for axis in view["axes"])]
    weakest = [axis["label"] for axis in view["axes"] if axis["id"] in view["priorities"]]
    closing = [
        f"أولوية فريقك الآن: {' ثم '.join(weakest)}." if weakest else "",
        f"الحل المقترح: {level['solution']}" if level.get("solution") else "",
        f"تقريرك الكامل: {url}",
        "لحجز جلسة استشارية افتح التقرير، أو رد على هذا البريد.",
    ]
    closing = [line for line in closing if line]
    html = render_email(
        "b2b_sales_email.html.j2",
        {
            "subject": subject, "eyebrow": view["title"], "heading": level["title"], "recipient_name": name,
            "lines": [level["body"]], "details": details, "steps": level["steps"], "steps_title": "ابدأ بهذا",
            "closing_lines": closing, "action_url": None, "action_label": None, "signature": None,
            "logo_url": settings.notifications_logo_url, "base_url": settings.notifications_base_url,
            "website": settings.invoice_website, "support_email": settings.support_from_email,
        },
    )
    text = "\n".join([f"‏مرحبًا {name}،", f"‏{level['title']}", f"‏{level['body']}", "",
                      *(f"‏{label}: {value}" for label, value in details), "",
                      *(f"‏{i}. {step}" for i, step in enumerate(level["steps"], start=1)), "",
                      *(f"‏{line}" for line in closing)])
    return OutboundEmail(
        to=to, subject=subject, html=html, text=text,
        from_email=settings.crm_email_from or settings.notifications_from_email,
        from_name=settings.crm_email_from_name,
        reply_to=settings.crm_email_contact or None,
        tags=[{"name": "category", "value": "assessment_result"}, {"name": "source", "value": "mastery-backend"}],
    )


__all__ = ["result_email"]
