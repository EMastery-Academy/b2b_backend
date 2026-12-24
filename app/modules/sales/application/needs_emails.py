"""Emails sent when someone at a company sends a version of its needs-analysis form (application/needs_pages.py).

Same classic B2B layout as the form notifications (b2b_sales_email.html.j2): the team gets every
answer as a table; the respondent gets a short thank-you with the next step.
"""

from __future__ import annotations

from typing import Any

from app.core.config import Settings
from app.modules.sales.domain import needs_form


def _context(settings: Settings, **values: Any) -> dict[str, Any]:
    base = {
        "lines": [],
        "details": [],
        "steps": [],
        "steps_title": None,
        "action_url": None,
        "action_label": None,
        "signature": None,
        "logo_url": settings.notifications_logo_url,
        "base_url": settings.notifications_base_url,
        "website": settings.invoice_website,
        "support_email": settings.support_from_email,
    }
    base.update(values)
    return base


def team_email(settings: Settings, page: dict[str, Any], answers: dict[str, Any], doc: dict[str, Any], to: str, url: str,
               *, version: int = 1):
    from app.modules.messaging.domain.models import OutboundEmail
    from app.modules.messaging.infrastructure.templates import render_email

    who = answers.get("name") or answers.get("email") or "العميل"
    subject = f"تحليل الاحتياج من {page['company']}: {who} (نسخة {version})"
    details: list[tuple[str, str]] = []
    for block in needs_form.summary_sections(doc, answers):
        details.append((f"— {block['section']} {block['title']}", ""))
        details.extend(block["items"])
    lines = [
        f"أرسل {who} من «{page['company']}» النسخة {version} من نموذج تحليل الاحتياج.",
        "الإجابات بالأسفل كما أدخلها العميل. كل النسخ وكل من عبّأ النموذج في لوحة التحكم (صفحات الشركات ← الإجابات).",
    ]
    if answers.get("q5_5"):
        lines.append(f"الوقت المقترح لجلسة المناقشة: {answers['q5_5']}")
    html = render_email(
        "b2b_sales_email.html.j2",
        _context(settings, subject=subject, eyebrow="نموذج تحليل الاحتياج", heading=f"إجابات {page['company']}",
                 recipient_name="فريق المبيعات", lines=lines, details=details, action_url=url,
                 action_label="فتح التحليلات في لوحة التحكم"),
    )
    text = "\n".join([f"‏{line}" for line in lines] + ["", needs_form.summary_text(doc, answers)])
    return OutboundEmail(
        to=to,
        subject=subject,
        html=html,
        text=text,
        from_email=settings.crm_email_from or settings.notifications_from_email,
        from_name=settings.crm_email_from_name,
        reply_to=answers.get("email") or None,
        tags=[{"name": "category", "value": "needs_submitted_team"}, {"name": "source", "value": "mastery-backend"}],
    )


def customer_email(settings: Settings, page: dict[str, Any], answers: dict[str, Any], doc: dict[str, Any],
                   personal_url: str | None = None):
    from app.modules.messaging.domain.models import OutboundEmail
    from app.modules.messaging.infrastructure.templates import render_email

    copy = {**needs_form.default_copy(), **(((page.get("config") or {}).get("needs") or {}).get("copy") or {})}
    rep = (page.get("config") or {}).get("rep") or {}
    name = answers.get("name") or "عميلنا العزيز"
    subject = f"استلمنا نموذج تحليل الاحتياج — {page['company']}"
    lines = [
        f"شكراً لكم على تعبئة نموذج تحليل الاحتياج لـ«{page['company']}».",
        copy.get("thanks") or "",
    ]
    if answers.get("q5_5"):
        lines.append(f"الوقت الذي اقترحتموه لجلسة المناقشة: {answers['q5_5']}. سنؤكده معكم قريباً.")
    if personal_url:
        lines.append("يمكنكم فتح إجاباتكم من أي جهاز، وتعديلها وإرسال نسخة جديدة. هذا الرابط خاص بكم، فلا تشاركوه.")
    details = [(label, value) for label, value in (
        ("مسؤول حسابكم", rep.get("name")), ("البريد", rep.get("email")), ("الجوال", rep.get("phone")),
    ) if value]
    html = render_email(
        "b2b_sales_email.html.j2",
        _context(settings, subject=subject, eyebrow="ماستري أكاديمي", heading=copy.get("thanks_title") or "شكراً لوقتكم",
                 recipient_name=name, lines=[line for line in lines if line], details=details, action_url=personal_url,
                 action_label="فتح إجاباتي" if personal_url else None, signature=rep.get("name")),
    )
    return OutboundEmail(
        to=answers["email"],
        subject=subject,
        html=html,
        text="\n".join([f"‏{line}" for line in lines if line] + ([personal_url] if personal_url else [])),
        from_email=settings.crm_email_from or settings.notifications_from_email,
        from_name=settings.crm_email_from_name,
        reply_to=rep.get("email") or None,
        tags=[{"name": "category", "value": "needs_submitted_customer"}, {"name": "source", "value": "mastery-backend"}],
    )


__all__ = ["customer_email", "team_email"]
