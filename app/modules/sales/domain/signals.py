"""Rep tasks for marketing's sales signals (``marketing.sales_signal`` events).

Keys are the contract with marketing/domain/events.SALES_SIGNAL_KEYS; a test keeps them in step.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SalesSignal:
    key: str
    title: str  # Bitrix task title ({company} filled in)
    description: str
    due_hours: int


SALES_SIGNALS: dict[str, SalesSignal] = {
    s.key: s
    for s in (
        SalesSignal(
            "high_intent",
            "عميل مهتم جدًا الآن: {company}",
            "ActiveCampaign رصد اهتمامًا عاليًا (زيارات متكررة لصفحة الأسعار أو المسارات، أو نقرات على العرض). اتصل به اليوم.",
            4,
        ),
        SalesSignal(
            "reengaged",
            "عاد للتفاعل: {company}",
            "عميل خاسر أو خامل عاد يتفاعل مع رسائل التسويق أو الموقع. تواصل معه لمعرفة إن تغيرت أولوياته.",
            24,
        ),
        SalesSignal(
            "pricing_return",
            "العميل يزور الباقات الآن: {company}",
            "عميل أرسل النموذج ولم يحجز جلسته بعد، وعاد الآن لصفحة الباقات (A06 / S14). اتصل به واسأله أي باقة تناسب فريقه.",
            2,
        ),
        SalesSignal(
            "onboarding_handover",
            "عميل جديد للتهيئة: {company}",
            "تم كسب الصفقة (A08). سلّم العميل لفريق نجاح العملاء: موعد الانطلاق، المسؤول عن الفريق، وخطة أول ٣٠ يومًا.",
            24,
        ),
        SalesSignal(
            "proposal_inactive",
            "العرض بلا تفاعل: {company}",
            "لم يفتح العميل رسائل متابعة العرض منذ أيام. جرّب الاتصال أو قناة أخرى قبل أن تبرد الصفقة.",
            24,
        ),
    )
}
