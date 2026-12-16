"""Sales-journey emails: one builder per message key.

Sales Academy messages (the automation matrix) are built from blocks and render
``b2b_sales_academy_email.html.j2``; the older journey extras render ``b2b_sales_email.html.j2``.
Every email carries a hand-built plain-text body. Marketing emails (nurture, webinar, the
hesitant-customer sequences) also carry an unsubscribe link and the List-Unsubscribe headers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from app.core.config import Settings
from app.modules.messaging.domain.models import OutboundEmail
from app.modules.messaging.infrastructure.templates import render_email

TEMPLATE = "b2b_sales_email.html.j2"


@dataclass
class SalesEmailContext:
    """What a message may mention. Missing values are simply left out."""

    recipient_name: str
    company: str | None = None
    rep_name: str | None = None
    rep_email: str | None = None
    rep_phone: str | None = None
    employees_band: str | None = None
    sales_employees: int | None = None
    country: str | None = None
    phone: str | None = None
    email: str | None = None
    meeting_at: str | None = None  # already formatted in Riyadh time
    meeting_date: str | None = None  # 2026-12-10 (Riyadh)
    meeting_time: str | None = None  # 11:00 (Riyadh)
    meeting_link: str | None = None  # Google Meet join link
    calendar_url: str | None = None  # Google Calendar "add event" link
    partner_logo_url: str | None = None  # won email: the customer's logo next to ours
    proposal_url: str | None = None
    # Where "send us a suitable time" goes: a mailto: to the rep (journeys, ``reply_mailto``) or our
    # own landing form (marketing emails to people who never registered). Staff book the meeting.
    reply_url: str | None = None
    links: dict[str, str] = field(default_factory=dict)  # CRM_CONTENT_LINKS
    crm_url: str | None = None
    source: str | None = None
    utm_campaign: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)
    videos: dict[str, str] = field(default_factory=dict)  # CRM_VIDEO_LINKS slot -> YouTube URL
    unsubscribe_url: str | None = None  # marketing emails only
    # Marketing automation emails: wraps studio-document links in the click-tracking redirect.
    link_wrap: Callable[[str], str] | None = None


@dataclass(frozen=True)
class Message:
    subject: str
    heading: str | None
    lines: list[str]
    details: list[tuple[str, str]] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    action_url: str | None = None
    action_label: str | None = None
    eyebrow: str | None = "أكاديمية المبيعات · Sales Academy"
    internal: bool = False
    steps_title: str | None = None
    salutation: str | None = None  # replaces "مرحبًا {name}،"
    buttons: list[tuple[str, str]] = field(default_factory=list)  # secondary (label, url)
    closing_lines: list[str] = field(default_factory=list)
    signature: str | None = None  # replaces the default rep signature
    # Block layout (Sales Academy design): when ``blocks`` is set the academy template renders
    # them and the classic fields above are ignored.
    blocks: list[dict[str, Any]] = field(default_factory=list)
    subheading: str | None = None
    hero: dict[str, Any] | None = None
    # Studio documents (infrastructure/email_documents.py): explicit preheader and theme.
    preheader: str | None = None
    theme: dict[str, Any] = field(default_factory=dict)


REPLY_LABEL = "أرسل الوقت المناسب لك"
REPLY_BUTTON = "أرسلوا الوقت المناسب لكم"


def reply_mailto(address: str | None, subject: str = "الوقت المناسب للجلسة التعريفية") -> str | None:
    """``mailto:`` with the subject filled in; None without an address."""
    address = (address or "").strip()
    if "@" not in address:
        return None
    return f"mailto:{quote(address, safe='@+.')}?subject={quote(subject)}"


def _rep(ctx: SalesEmailContext) -> str:
    return ctx.rep_name or "مستشار المبيعات"


def _signature(ctx: SalesEmailContext) -> str:
    parts = [_rep(ctx), "فريق ماستري أكاديمي للأعمال"]
    return " · ".join(parts)


def _rep_details(ctx: SalesEmailContext) -> list[tuple[str, str]]:
    rows = [("مستشارك", _rep(ctx))]
    if ctx.rep_email:
        rows.append(("البريد", ctx.rep_email))
    if ctx.rep_phone:
        rows.append(("الهاتف", ctx.rep_phone))
    return rows




def _lead_followup(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="هل ما زلت مهتمًا بتطوير فريق مبيعاتك؟",
        heading="نود أن نحدد موعد الجلسة التعريفية",
        lines=[
            f"حاولنا التواصل معك بخصوص طلب {ctx.company or 'شركتكم'} ولم نتمكن من الوصول إليك.",
            "ردّ على هذه الرسالة باليوم والوقت المناسبين لك، ونرتب الجلسة ونرسل لك تفاصيلها.",
        ],
        details=_rep_details(ctx),
        action_url=ctx.reply_url,
        action_label=REPLY_LABEL,
    )




def _meeting_reminder(ctx: SalesEmailContext) -> Message:
    when = ctx.extra.get("when", "قريبًا")
    return Message(
        subject=f"تذكير: جلستك مع أكاديمية المبيعات {when}",
        heading="تذكير بموعد الجلسة",
        lines=[f"نذكّرك بموعد جلستك {when}."],
        details=[("الموعد (توقيت الرياض)", ctx.meeting_at or "—"), *_rep_details(ctx)],
    )








def _lead_call_attempt(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="حاولنا الوصول إليك — أكاديمية المبيعات",
        heading="حاولنا الاتصال بك",
        lines=[
            f"اتصل بك {_rep(ctx)} بخصوص طلب {ctx.company or 'شركتكم'} ولم نتمكن من الوصول إليك.",
            "ردّ على هذه الرسالة بالوقت المناسب لك، وسنتصل بك في موعدك تمامًا.",
        ],
        details=_rep_details(ctx),
        action_url=ctx.reply_url,
        action_label=REPLY_LABEL,
    )


def _meeting_warmup(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="استعد لجلستك مع أكاديمية المبيعات",
        heading="لتكون الجلسة مفيدة لفريقك",
        lines=[
            "قبل الجلسة، هذه نقاط سريعة تساعدنا على تقديم توصيات دقيقة لفريقكم.",
            "فكّر فيها مع فريقك قبل الموعد، وأحضر أمثلة من صفقات حقيقية إن أمكن.",
        ],
        details=[("الموعد (توقيت الرياض)", ctx.meeting_at or "—"), *_rep_details(ctx)],
        steps=[
            "ما أكبر تحدٍّ يواجه فريق المبيعات اليوم؟",
            "كم صفقة تخسرون شهريًا في مرحلة المتابعة؟",
            "من يحضر الجلسة من أصحاب القرار؟",
        ],
        steps_title="فكّر في هذه الأسئلة",
        action_url=ctx.links.get("case_study"),
        action_label="اقرأ قصة نجاح",
    )


def _meeting_reschedule(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="لنحدد موعدًا جديدًا — أكاديمية المبيعات",
        heading="فاتنا الموعد، لا مشكلة",
        lines=[
            "لم نتمكن من عقد الجلسة في موعدها.",
            "ردّ على هذه الرسالة بوقت جديد يناسبك، ونرسل لك تفاصيل الموعد.",
        ],
        details=_rep_details(ctx),
        action_url=ctx.reply_url,
        action_label=REPLY_LABEL,
    )


def _meeting_held(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="شكرًا على وقتك — ملخص الجلسة",
        heading="شكرًا على الجلسة",
        lines=[
            f"سعدنا بالحديث عن فريق المبيعات في {ctx.company or 'شركتكم'}.",
            "نعمل الآن على عرض مخصص يناسب أهدافكم، وسيصلك خلال أيام العمل القادمة.",
        ],
        steps=[
            "تحديد المسارات التدريبية المناسبة لفريقكم.",
            "إعداد العرض الفني والمالي.",
            "مراجعة العرض معكم والإجابة عن أي استفسار.",
        ],
        steps_title="ما الخطوات التالية",
        details=_rep_details(ctx),
    )


def _objection_content(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="أسئلة تتكرر قبل قرار تدريب فريق المبيعات",
        heading="إجابات لأكثر الأسئلة شيوعًا",
        lines=[
            "قبل اتخاذ القرار، هذه إجابات مختصرة لما يسألنا عنه أغلب مديري المبيعات.",
        ],
        steps=[
            "الوقت: التدريب مرن ويُجدول حول ساعات عمل الفريق.",
            "التكلفة: نقيس العائد بزيادة الصفقات المغلقة، لا بعدد ساعات التدريب.",
            "التطبيق: كل جلسة تنتهي بتطبيق عملي على صفقات حقيقية لفريقك.",
        ],
        steps_title="أهم النقاط",
        details=_rep_details(ctx),
        action_url=ctx.links.get("case_study"),
        action_label="اقرأ قصة نجاح",
    )


def _hesitant_articles(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="مقالات مختارة لمديري المبيعات",
        heading="محتوى يساعدك على القرار",
        lines=[
            "جمعنا لك مقالات قصيرة عن بناء فريق مبيعات يحقق أهدافه بثبات.",
            "خذ وقتك، ونحن هنا متى أردت المتابعة.",
        ],
        details=_rep_details(ctx),
        action_url=ctx.links.get("articles"),
        action_label="اقرأ المقالات",
    )


def _hesitant_free_product(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="هدية لفريق مبيعاتك",
        heading="جرّب قبل أن تقرر",
        lines=[
            "أتحنا لفريقك محتوى مجانيًا من أكاديمية المبيعات ليجربوا المنهجية بأنفسهم.",
        ],
        details=_rep_details(ctx),
        action_url=ctx.links.get("free_product"),
        action_label="احصل على المحتوى المجاني",
    )


def _hesitant_case_study(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="كيف رفعت شركة مشابهة نتائج فريق مبيعاتها",
        heading="قصة نجاح من عملائنا",
        lines=[
            "اطّلع على تجربة إحدى الشركات التي درّبت فريق مبيعاتها معنا: التحديات، وما تغيّر بعد البرنامج.",
        ],
        details=_rep_details(ctx),
        action_url=ctx.links.get("case_study"),
        action_label="اقرأ القصة",
    )


def _hesitant_offer(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="عرض لفترة محدودة — أكاديمية المبيعات",
        heading="عرض خاص لفريقك",
        lines=[
            f"جهّزنا لـ {ctx.company or 'شركتكم'} عرضًا خاصًا لفترة محدودة.",
            "ردّ على هذه الرسالة لترتيب مكالمة قصيرة مع مستشارك قبل انتهاء العرض.",
        ],
        details=_rep_details(ctx),
        action_url=ctx.links.get("offer") or ctx.reply_url,
        action_label="اعرف تفاصيل العرض",
    )


def _review_request(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="كيف كانت تجربتكم مع أكاديمية المبيعات؟",
        heading="رأيكم يهمنا",
        lines=[
            f"مرّت عدة أسابيع على انطلاق فريق {ctx.company or 'شركتكم'} في البرنامج.",
            "نسعد بتقييمكم للتجربة، وإن كانت مفيدة فرشّحونا لشركة تعرفونها.",
        ],
        details=_rep_details(ctx),
        action_url=ctx.links.get("review"),
        action_label="شاركنا رأيك",
    )


def _lost_recontact(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="هل تغيّرت أولويات فريق المبيعات؟",
        heading="نعود إليك من جديد",
        lines=[
            f"تحدثنا قبل فترة عن تدريب فريق المبيعات في {ctx.company or 'شركتكم'}.",
            "إن كان الوقت مناسبًا الآن، يسعدنا ترتيب جلسة قصيرة لمراجعة احتياجاتكم.",
        ],
        details=_rep_details(ctx),
        action_url=ctx.reply_url,
        action_label=REPLY_LABEL,
    )


def _internal_details(ctx: SalesEmailContext) -> list[tuple[str, str]]:
    rows = [
        ("Company", ctx.company or "—"),
        ("Contact", ctx.extra.get("contact_name") or "—"),
        ("Email", ctx.email or "—"),
        ("Phone", ctx.phone or "—"),
        ("Employees", ctx.employees_band or "—"),
        ("Sales team", "—" if ctx.sales_employees is None else str(ctx.sales_employees)),
        ("Country", ctx.country or "—"),
        ("Source", ctx.source or "—"),
    ]
    if ctx.utm_campaign:
        rows.append(("Campaign", ctx.utm_campaign))
    rows.extend((str(k), str(v)) for k, v in ctx.extra.get("segment_rows") or [])
    return rows


def _first_contact_line(ctx: SalesEmailContext) -> str:
    hours = ctx.extra.get("first_contact_hours")
    if hours == 1:
        return "🔥 عميل ساخن وصاحب قرار (S01). تواصل معه خلال ساعة عمل."
    if hours == 16:
        return "عميل دافئ (S03). تواصل معه خلال يومي عمل."
    if hours == 24:
        return "عميل مستكشف (S04). تواصل معه خلال 3 أيام عمل."
    return "تم إسناد العميل إليك. تواصل معه خلال ساعتي عمل."


def _internal_new_lead(ctx: SalesEmailContext) -> Message:
    return Message(
        subject=f"عميل محتمل جديد: {ctx.company or '—'}",
        heading="عميل محتمل جديد من أكاديمية المبيعات",
        lines=[_first_contact_line(ctx)],
        details=_internal_details(ctx),
        action_url=ctx.crm_url,
        action_label="فتح في Bitrix24",
        eyebrow="تنبيه داخلي · Internal",
        internal=True,
    )


def _internal_escalation(ctx: SalesEmailContext) -> Message:
    return Message(
        subject=f"تصعيد: لم يتم التواصل مع {ctx.company or '—'}",
        heading="عميل محتمل بدون تواصل منذ 4 أيام عمل",
        lines=[f"العميل مسند إلى {_rep(ctx)} ولم تتغير حالته منذ الاستلام."],
        details=_internal_details(ctx),
        action_url=ctx.crm_url,
        action_label="فتح في Bitrix24",
        eyebrow="تصعيد · Escalation",
        internal=True,
    )


# =========================================================================== Sales Academy matrix
# Design: b2b_sales_academy "Mastery_Bitrix_Emails.pdf" (block layout, light + dark).
# Copy: b2b_sales_academy/automation_scripts.docx.md (Saudi register, one brand name).
# Rendered by b2b_sales_academy_email.html.j2.

BRAND = "ماستري أكاديمي للأعمال"
TEAM = f"فريق {BRAND}"
REGARDS = "مع التقدير،"
ACADEMY = "أكاديمية المبيعات"

_AR_DAYS = ("الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد")
_AR_MONTHS = (
    "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
    "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر",
)


def arabic_date(value: datetime) -> str:
    """``الخميس 10 ديسمبر 2026`` (value already in the display time zone)."""
    return f"{_AR_DAYS[value.weekday()]} {value.day} {_AR_MONTHS[value.month - 1]} {value.year}"


def arabic_time(value: datetime) -> str:
    """``11:00 ص`` / ``3:30 م``."""
    hour = value.hour % 12 or 12
    return f"{hour}:{value.minute:02d} {'ص' if value.hour < 12 else 'م'}"


def _company(ctx: SalesEmailContext) -> str:
    return ctx.company or "شركتكم"


def _expert(ctx: SalesEmailContext) -> str:
    return ctx.rep_name or "خبير المبيعات"


def _hi(ctx: SalesEmailContext) -> dict[str, Any]:
    return {"type": "salutation", "name": ctx.recipient_name}


def _text(*lines: str | None, tone: str = "body") -> dict[str, Any]:
    return {"type": "text", "lines": [line for line in lines if line], "tone": tone}


def _button(label: str, url: str | None, style: str = "coral") -> dict[str, Any]:
    return {"type": "button", "label": label, "url": url, "style": style}


def _sign(*lines: str) -> dict[str, Any]:
    return {"type": "signature", "lines": list(lines or (REGARDS, TEAM))}


def _video(ctx: SalesEmailContext, slot: str, label: str = "شاهدوا الفيديو") -> dict[str, Any] | None:
    """YouTube thumbnail + play badge linking to the video of ``slot`` (CRM_VIDEO_LINKS)."""
    url = (ctx.videos or {}).get(slot)
    video_id = youtube_id(url)
    if not url or not video_id:
        return None
    return {"type": "video", "url": url, "label": label,
            "thumb": f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg"}


def youtube_id(url: str | None) -> str | None:
    if not url:
        return None
    match = re.search(r"(?:youtube\.com/(?:watch\?(?:.*&)?v=|embed/|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})", url)
    return match.group(1) if match else None


def _blocks(*items: dict[str, Any] | None) -> list[dict[str, Any]]:
    return [item for item in items if item]


def _when(ctx: SalesEmailContext) -> str:
    return " ".join(part for part in (ctx.meeting_date, f"الساعة {ctx.meeting_time}" if ctx.meeting_time else None) if part)


# ------------------------------------------------------------------ track 1: the responsive customer


def _lead_welcome(ctx: SalesEmailContext) -> Message:  # row 1
    return Message(
        subject="وصلنا طلبكم، حيّاكم الله",
        eyebrow=ACADEMY,
        heading="وصلنا طلبكم",
        lines=[],
        blocks=_blocks(
            {"type": "progress", "active": 1,
             "steps": ["استلمنا طلبكم", "تواصل خبير المبيعات خلال ٢٤ ساعة عمل", "جلسة تعريفية ٣٠ دقيقة"]},
            _hi(ctx),
            _text(
                f"حيّاكم الله في أكاديمية المبيعات من {BRAND}، ويسعدنا اهتمامكم.",
                "وصلنا طلبكم، وراح يتواصل معكم أحد خبراء المبيعات عندنا خلال ٢٤ ساعة عمل. الجلسة التعريفية "
                "٣٠ دقيقة، نسمع فيها عن وضع فريقكم ونرشّح لكم الأنسب.",
                "وإذا حبيتوا توفّرون الوقت، ردّوا علينا باليوم والوقت اللي يناسبكم، ونرتب الجلسة ونرسل لكم تفاصيلها.",
            ),
            _button(REPLY_BUTTON, ctx.reply_url),
            _sign(),
        ),
    )


def _meeting_card(ctx: SalesEmailContext, *, with_expert: bool) -> dict[str, Any]:
    return {
        "type": "meeting_card",
        "chip": "جلسة تعريفية · Google Meet",
        "date": ctx.meeting_date or ctx.meeting_at or "—",
        "time": ctx.meeting_time or "",
        "duration": "٣٠ دقيقة",
        "expert": _expert(ctx) if with_expert else None,
        "join_url": ctx.meeting_link,
    }


def _meeting_confirmed(ctx: SalesEmailContext) -> Message:  # row 3
    links = [(label, url) for label, url in (("إضافة للتقويم", ctx.calendar_url), ("طلب تغيير الموعد", ctx.reply_url)) if url]
    return Message(
        subject="تم تأكيد موعدكم معنا" + (f" | {ctx.meeting_date}" if ctx.meeting_date else ""),
        eyebrow=ACADEMY,
        heading="تم تأكيد موعدكم",
        subheading=f"مع {_expert(ctx)}",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text(f"أبشروا، تم تأكيد جلستكم مع {_expert(ctx)}. هذي تفاصيل الموعد:", tone="muted"),
            _meeting_card(ctx, with_expert=True),
            {"type": "links", "items": links} if links else None,
            {"type": "numbered", "title": "وش بنتكلم فيه؟", "items": [
                "وضع فريق المبيعات عندكم وأبرز التحديات",
                "الأهداف اللي تبون توصلون لها",
                "المسار التدريبي الأنسب لكم",
            ]},
            _text(f"ولو تكرمتوا، عرّفونا قبل الجلسة بعدد فريق المبيعات وطبيعة نشاط {_company(ctx)}، "
                  "عشان نستفيد من الوقت أكثر.", tone="muted"),
            _sign("نشوفكم على خير،", TEAM),
        ),
    )


def _meeting_reminder_24h(ctx: SalesEmailContext) -> Message:  # row 5
    return Message(
        subject="نشوفكم بكرة إن شاء الله | جلستكم مع أكاديمية المبيعات",
        eyebrow="تذكير",
        heading="نشوفكم بكرة إن شاء الله",
        lines=[],
        blocks=_blocks(
            _meeting_card(ctx, with_expert=False),
            _hi(ctx),
            _text(f"تذكير بسيط بجلستنا بكرة {_when(ctx)} على Google Meet.".replace("  ", " "),
                  "ولو عندكم أرقام تقريبية عن حجم الفريق ونتائج المبيعات الحالية، تفيدنا نكون أدق معكم. "
                  "وإن ما توفّرت، ما فيه مشكلة.", tone="muted"),
            {"type": "links", "items": [("طلب تغيير الموعد", ctx.reply_url)]} if ctx.reply_url else None,
            _sign("نتطلع للقاكم،", TEAM),
        ),
    )


def _meeting_cancelled(ctx: SalesEmailContext) -> Message:  # staff cancelled the meeting
    return Message(
        subject="تم إلغاء موعد جلستكم مع أكاديمية المبيعات",
        eyebrow="تحديث الموعد",
        heading="تم إلغاء موعد الجلسة",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text(f"نعتذر منكم، تم إلغاء جلستنا اللي كانت {_when(ctx)}.".replace("  ", " "),
                  "وإذا حبيتوا نرتب موعد ثاني، ردّوا علينا باليوم والوقت اللي يناسبكم ونرسل لكم التفاصيل."),
            _button(REPLY_BUTTON, ctx.reply_url),
            _sign("مع التقدير،", TEAM),
        ),
    )


def _attended_thanks(ctx: SalesEmailContext) -> Message:  # row 8
    return Message(
        subject="شكراً لوقتكم، وهذي الخطوة الجاية",
        eyebrow=ACADEMY,
        heading="شكراً لوقتكم",
        subheading="وهذي الخطوة الجاية",
        lines=[],
        blocks=_blocks(
            {"type": "rule"},
            _hi(ctx),
            _text(
                f"يعطيكم العافية على الوقت اللي خصصتوه لنا اليوم، واستمتعنا بالحديث عن احتياج {_company(ctx)}.",
                f"الخطوة الجاية إن {_expert(ctx)} يجهّز لكم عرضاً مخصصاً على قد احتياجكم، ويوصلكم خلال يوم عمل.",
            ),
            {"type": "timeline", "now_label": "اليوم", "now_text": "جلستنا معكم ✓",
             "next_label": "خلال يوم عمل", "next_text": f"عرض مخصص لـ{_company(ctx)}", "next_note": f"يجهّزه {_expert(ctx)}"},
            _text("وإن خطر لكم شيء تبون نضيفه عشان يطلع العرض أدق، بس ردّوا على هذا الإيميل.", tone="muted"),
            _text("وفي الأثناء، لقينا لكم فيديو قصير يلخّص نقطة تهمّكم من كلامنا:") if _video(ctx, "attended") else None,
            _video(ctx, "attended"),
            _sign(),
        ),
    )


def _proposal_sent(ctx: SalesEmailContext) -> Message:  # row 14
    return Message(
        subject=f"عرضكم المخصص من أكاديمية المبيعات | {_company(ctx)}",
        eyebrow=None,
        heading="عرضكم المخصص",
        subheading=_company(ctx),
        lines=[],
        blocks=_blocks(
            {"type": "meta", "items": [("العرض", "عرض مخصص"), ("مُعدّ لـ", _company(ctx)), ("من", ACADEMY)]},
            _hi(ctx),
            _text(f"بناءً على جلستنا وفهمنا لاحتياج {_company(ctx)}، جهّزنا لكم العرض المخصص"
                  + ("، وهذا ملخصه:" if ctx.extra.get("offer_quote") else "، وفيه:")),
            _offer_chart(ctx.extra.get("offer_quote"))
            or {"type": "numbered", "items": [
                "تشخيص احتياج فريق المبيعات", "المسارات التدريبية المقترحة",
                "الجدول الزمني للتنفيذ", "الاستثمار المطلوب",
            ]},
            _text("وفي صفحة العرض تقدرون تغيّرون عدد المستخدمين ومدة الاشتراك وتشوفون السعر مباشرة.", tone="muted")
            if ctx.extra.get("offer_quote") else None,
            _button("استعراض العرض", ctx.proposal_url, style="black"),
            _text("وإذا ودّكم نراجعه معكم في جلسة قصيرة ونجاوب على أي سؤال، نحدد لكم الوقت اللي يناسبكم.", tone="muted"),
            _sign(REGARDS, _expert(ctx), BRAND),
        ),
    )


def _sar(value: float | int) -> str:
    return f"{value:,.0f} ريال" if float(value) == int(value) else f"{value:,.2f} ريال"


def _offer_chart(q: dict[str, Any] | None) -> dict[str, Any] | None:
    """The company's own quote (offer page) as an HTML bar chart."""
    if not q or not q.get("gross"):
        return None
    gross = float(q["gross"])
    years = int(q.get("years") or 1)
    return {
        "type": "bar_chart",
        "title": f"عرضكم: {q['users']} مستخدم · {'سنة' if years == 1 else ('سنتان' if years == 2 else f'{years} سنوات')}",
        "subtitle": f"خصم {q['pct']:g}٪ على قيمة الاشتراك",
        "items": [
            {"label": "قيمة الاشتراك قبل الخصم", "display": _sar(gross), "pct": 100, "tone": "ink"},
            {"label": "الخصم", "display": "− " + _sar(q["discount"]), "pct": float(q["discount"]) / gross * 100, "tone": "accent"},
            {"label": "ضريبة القيمة المضافة", "display": _sar(q["vat"]), "pct": float(q["vat"]) / gross * 100, "tone": "soft"},
            {"label": "الإجمالي", "display": _sar(q["total_display"]), "pct": float(q["total"]) / gross * 100, "tone": "accent"},
        ],
        "note": f"تكلفة المستخدم الواحد شهريًا: {_sar(q['per_user_month'])} قبل الضريبة.",
    }


def _deal_won(ctx: SalesEmailContext) -> Message:  # row 18
    return Message(
        subject="أهلاً بكم شركاء معنا في أكاديمية المبيعات",
        eyebrow=_company(ctx),
        heading="أهلاً بكم شركاء",
        subheading="في أكاديمية المبيعات",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text(f"يسعدنا انضمام {_company(ctx)} لأكاديمية المبيعات، ونشكركم على ثقتكم الغالية."),
            {"type": "dark_steps", "title": "وش الخطوات الجاية؟", "items": [
                ("منسق البرنامج يتواصل معكم خلال ٤٨ ساعة لتأكيد التفاصيل التشغيلية", "icon-step-1"),
                ("نحدد معكم الجدول الزمني وقائمة المشاركين", "icon-step-2"),
                ("نبدأ التنفيذ حسب الخطة المتفق عليها", "icon-step-3"),
            ]},
            _sign("مرحباً بكم في العائلة،", TEAM),
        ),
    )


# ------------------------------------------------------------------ track 2: the hesitant customer


def _nobooking_d1(ctx: SalesEmailContext) -> Message:  # A · day 1
    return Message(
        subject="جلستكم التعريفية بانتظاركم",
        eyebrow=ACADEMY,
        heading="جلستكم التعريفية بانتظاركم",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text("نعرف إن الأيام مزدحمة وإن الوقت ثمين. عشان كذا خلّينا الجلسة قصيرة: ٣٠ دقيقة نسمع فيها عن "
                  "فريق المبيعات عندكم ونقترح اللي يناسبه، وبدون أي التزام.",
                  "ردّوا علينا بالوقت الأنسب لكم، ونحن نتكيّف معكم."),
            _button(REPLY_BUTTON, ctx.reply_url),
            _sign(TEAM),
        ),
    )


def _nobooking_video_d5(ctx: SalesEmailContext) -> Message:  # A · day 5
    video = _video(ctx, "nobooking")
    return Message(
        subject="دقيقتين تغيّر نظرتكم لفريق المبيعات",
        eyebrow=ACADEMY,
        heading="دقيقتين تغيّر نظرتكم لفريق المبيعات",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text("ما نبغى نطوّل عليكم، لقينا لكم فيديو قصير للأستاذ عمرو النجار يتكلم فيه عن دور سيكولوجية المبيعات "
                  "في فهم احتياجات العملاء وإغلاق الصفقات البيعية بنجاح، وبيعطيكم فكرة سريعة عن طريقة تفكيرنا "
                  "في تطوير فرق المبيعات.") if video else
            _text("ما نبغى نطوّل عليكم: في الجلسة التعريفية بتاخذون فكرة سريعة عن طريقة تفكيرنا في تطوير فرق المبيعات."),
            video,
            _text("وإذا حسّيتوا إن الموضوع يخص فريقكم، الجلسة التعريفية بانتظاركم. ردّوا علينا بالوقت اللي يناسبكم."),
            _button(REPLY_BUTTON, ctx.reply_url),
            _sign(TEAM),
        ),
    )


def _nobooking_close_d10(ctx: SalesEmailContext) -> Message:  # A · day 10
    return Message(
        subject="نترك لكم الباب مفتوح",
        eyebrow=ACADEMY,
        heading="نترك لكم الباب مفتوح",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text("ما وصلنا منكم رد، وأكيد عندكم أولويات أهم الحين، وما في أي إشكال.",
                  "بنخلّي الباب مفتوح، ومتى ما حبيتوا نبدأ الحديث عن فريق المبيعات، ردّوا على هذا الإيميل بالوقت اللي يناسبكم."),
            _button(REPLY_BUTTON, ctx.reply_url),
            _text("وفي الأثناء بنرسل لكم من وقت لوقت أفكار ونصائح مبيعات تفيدكم.", tone="muted"),
            _sign(TEAM),
        ),
    )


def _noshow_reschedule(ctx: SalesEmailContext) -> Message:  # B · +24h
    return Message(
        subject="ما قدرنا نلتقي، نحدد وقت جديد؟",
        eyebrow="فاتكم الموعد؟",
        heading="نحدد وقت جديد؟",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text("ما قدرنا نلتقي في موعد جلستنا، ونتفهم إن الجداول تتغير. يسعدنا نرتب لكم موعد ثاني. "
                  "ردّوا علينا بالوقت اللي يناسبكم ونرسل لكم التفاصيل."),
            _button(REPLY_BUTTON, ctx.reply_url),
            _sign(TEAM),
        ),
    )


def _noshow_video_w1(ctx: SalesEmailContext) -> Message:  # B · +1 week
    video = _video(ctx, "noshow")
    return Message(
        subject="نصيحة سريعة لفريق مبيعاتكم، ونظل بخدمتكم",
        eyebrow=ACADEMY,
        heading="نصيحة سريعة لفريق مبيعاتكم",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text("ما حبينا نمر عليكم بدون فايدة، فهذا فيديو قصير للدكتور جوزيف حناني عن تحفيز فرق البيع، "
                  "وهل يصنع الفارق في نجاح الصفقات البيعية.") if video else
            _text("ما حبينا نمر عليكم بدون فايدة: تحفيز فريق البيع من أكثر ما يصنع الفارق في نجاح الصفقات."),
            video,
            _text("ومتى ما حبيتوا نعيد ترتيب الجلسة، ردّوا علينا بالوقت اللي يناسبكم."),
            _button(REPLY_BUTTON, ctx.reply_url),
            _sign(TEAM),
        ),
    )


def _attended_quiet_question_d5(ctx: SalesEmailContext) -> Message:  # C · day 5
    video = _video(ctx, "attended_quiet")
    return Message(
        subject="سؤال سريع يخلّي العرض أدق",
        eyebrow=ACADEMY,
        heading="سؤال سريع يخلّي العرض أدق",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text(f"من جلستنا طلع عندنا تصور مبدئي لاحتياج {_company(ctx)}، ونبغى نتأكد منه معكم قبل ما نكمل. "
                  "بس ردّوا علينا بكلمة على هذا السؤال:"),
            {"type": "numbered", "title": "وش أكثر شيء تحبون يتحسّن عند فريق المبيعات في الأشهر الجاية؟", "items": [
                "مهارات التأهيل والاكتشاف",
                "مهارات الإغلاق والتفاوض",
                "المتابعة وإدارة الفرص",
                "قياس الأداء",
            ]},
            _text("ولو حبيتوا تشوفون فكرة سريعة قبل ما تردون، هذا فيديو بيساعدكم:", tone="muted") if video else None,
            video,
            _sign(TEAM),
        ),
    )


def _attended_quiet_options_d12(ctx: SalesEmailContext) -> Message:  # C · day 12
    return Message(
        subject="وش نسوي الخطوة الجاية؟",
        eyebrow=ACADEMY,
        heading="وش نسوي الخطوة الجاية؟",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text("نحترم وقتكم وأولوياتكم، وعشان كذا نعرض عليكم خيارين بسيطين:"),
            {"type": "numbered", "title": None, "items": [
                "نكمل العرض ونرسله لكم متى ما كنتم جاهزين",
                "نحدد جلسة قصيرة ١٥ دقيقة نراجع فيها أي نقطة تهمكم",
            ]},
            _text("بس ردّوا بالرقم المناسب، وإن كان الوقت مو مناسب الحين، نرجع لكم في الوقت اللي تحددونه.", tone="muted"),
            _sign(TEAM),
        ),
    )


def _proposal_followup(ctx: SalesEmailContext) -> Message:  # D · +5 days
    return Message(
        subject="نراجع العرض معكم في ١٥ دقيقة؟",
        eyebrow=f"متابعة عرض {_company(ctx)}",
        heading="مراجعة سريعة مدتها ١٥ دقيقة",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text(f"نتابع معكم بخصوص عرض {_company(ctx)}. ولو في بنود تحبون نعدّلها أو نوضّحها، نرتب لكم "
                  "مراجعة سريعة مدتها ١٥ دقيقة، بدون التزام. ردّوا علينا بالوقت اللي يناسبكم."),
            _button(REPLY_BUTTON, ctx.reply_url),
            _sign(TEAM),
        ),
    )


def _quote_quiet_close_d15(ctx: SalesEmailContext) -> Message:  # D · +15 days
    return Message(
        subject=f"نحفظ ملف {_company(ctx)} عندنا",
        eyebrow=ACADEMY,
        heading=f"نحفظ ملف {_company(ctx)} عندنا",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text(f"أكيد الوقت الحين مو مناسب، وما في أي إشكال. بنحفظ عرض {_company(ctx)} عندنا، ومتى ما حبيتوا "
                  "نكمل أو نعدّل عليه، ردّوا على هذا الإيميل ونرجع لكم فوراً."),
            _text("وبنشارككم من وقت لوقت أفكار تفيد فريق المبيعات عندكم.", tone="muted"),
            _sign(TEAM),
        ),
    )


# ------------------------------------------------------------------ nurturing (weekly) + webinar


def _nurture_1(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="وين تضيع الصفقات داخل فريق المبيعات؟",
        eyebrow="أكاديمية المبيعات · مقال",
        heading="وين تضيع الصفقات داخل فريق المبيعات؟",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text("في كثير من الشركات الصفقات ما تضيع عند الإغلاق، بل قبله: في التأهيل، والمتابعة، "
                  "والتعامل مع الاعتراضات."),
            {"type": "icon_list", "title": "٣ أسئلة تستحق وقفة:", "items": [
                ("هل عند الفريق طريقة موحدة لتأهيل العملاء المحتملين؟", "icon-check-1"),
                ("هل الفرص تُتابَع بانتظام وفق جدول واضح؟", "icon-check-2"),
                ("هل يتدرب البائعون على الرد على اعتراض السعر؟", "icon-check-3"),
            ]},
            _text("وإذا ودّكم نتكلم عن فريقكم في جلسة تعريفية مجانية، ردّوا علينا بالوقت اللي يناسبكم."),
            _button(REPLY_BUTTON, ctx.reply_url),
            _sign(TEAM),
        ),
    )


def _nurture_2(ctx: SalesEmailContext) -> Message:
    return Message(
        subject="كيف تقيسون أداء فريق مبيعاتكم؟",
        eyebrow=ACADEMY,
        heading="كيف تقيسون أداء فريق مبيعاتكم؟",
        lines=[],
        blocks=_blocks(
            {"type": "quote", "text": "الفريق اللي ما يُقاس أداؤه", "highlight": "ما يتطور."},
            _hi(ctx),
            _text("هذي ٣ مؤشرات أساسية ينبغي لكل مدير مبيعات يتابعها: معدل التحويل بين مراحل البيع، "
                  "متوسط مدة إغلاق الصفقة، وحجم الفرص المفتوحة مقابل الهدف.", tone="muted"),
            {"type": "bar_chart", "title": "لوحة مؤشرات فريق المبيعات", "subtitle": "قبل التدريب ← الهدف بعد ٩٠ يومًا",
             "items": [
                 {"label": "معدل التحويل من فرصة إلى صفقة: الآن", "display": "١٨٪", "pct": 18 / 30 * 100, "tone": "ink"},
                 {"label": "معدل التحويل: الهدف", "display": "٢٥٪", "pct": 25 / 30 * 100, "tone": "accent"},
                 {"label": "متوسط مدة إغلاق الصفقة: الآن", "display": "٤٥ يومًا", "pct": 100, "tone": "ink"},
                 {"label": "متوسط مدة الإغلاق: الهدف", "display": "٣٠ يومًا", "pct": 30 / 45 * 100, "tone": "accent"},
                 {"label": "الفرص المفتوحة مقابل الهدف: الآن", "display": "٦٢٪", "pct": 62, "tone": "ink"},
                 {"label": "الفرص المفتوحة: الهدف", "display": "١٠٠٪", "pct": 100, "tone": "accent"},
             ],
             "note": "أرقام توضيحية لشكل اللوحة، وفي الجلسة نحسبها معكم من بيانات فريقكم."},
            _text("وفي الجلسة التعريفية نساعدكم تحددون وين أكبر فجوة في أداء فريقكم. ردّوا علينا بالوقت اللي يناسبكم."),
            _button(REPLY_BUTTON, ctx.reply_url, style="black"),
            _sign(TEAM),
        ),
    )


def _nurture_3(ctx: SalesEmailContext) -> Message:
    """Week 3: CRM_NURTURE_EMAIL3 when set, else the video of the week (CRM_VIDEO_LINKS "nurture")."""
    content = ctx.extra.get("content") or {}
    if content:
        return Message(
            subject=str(content.get("subject")),
            eyebrow=str(content.get("eyebrow") or ACADEMY),
            heading=str(content.get("heading") or content.get("subject")),
            lines=[],
            blocks=_blocks(
                _hi(ctx),
                _text(*[str(line) for line in content.get("lines") or []]),
                _button(str(content.get("link_label") or "اعرف المزيد"), content.get("link") or ctx.reply_url),
                _sign(TEAM),
            ),
        )
    return Message(
        subject="دقيقتين مع د. ثابت حجازي",
        eyebrow="فيديو الأسبوع",
        heading="دقيقتين مع د. ثابت حجازي",
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text("اخترنا لكم هذا الأسبوع فيديو قصير عن المتابعة الفعّالة مع العميل، فيه فكرة تقدرون تطبقونها "
                  "مع فريقكم من اليوم."),
            _video(ctx, "nurture"),
            _text("وإذا حبيتوا نتكلم عن فريقكم، بابنا مفتوح. ردّوا علينا بالوقت اللي يناسبكم."),
            _button(REPLY_BUTTON, ctx.reply_url),
            _sign(TEAM),
        ),
    )


class _Blank(dict):
    def __missing__(self, key: str) -> str:
        return ""


def _fill(text: str, ctx: SalesEmailContext) -> str:
    """Copy placeholders: {name} {company} {invited_by} {meeting_at} {offer_url} {onboarding_url}; unknown ones become empty."""
    values = _Blank(
        name=ctx.recipient_name or "",
        company=_company(ctx),
        invited_by=str(ctx.extra.get("invited_by") or ""),
        meeting_at=ctx.meeting_at or str(ctx.extra.get("meeting_at_text") or ""),
        offer_url=str(ctx.extra.get("offer_url") or ""),
        onboarding_url=str(ctx.extra.get("onboarding_url") or ""),
    )
    try:
        return text.format_map(values)
    except (ValueError, IndexError):  # stray braces in the copy: send it as written
        return text


def _marketing_copy(ctx: SalesEmailContext) -> Message:
    """Marketing automation email (``mkt_*``): copy from crm.marketing_templates (ctx.extra["content"])."""
    content = ctx.extra.get("content") or {}
    subject = _fill(str(content.get("subject") or ""), ctx)
    button_url = content.get("button_url") or ctx.reply_url
    return Message(
        subject=subject,
        eyebrow=ACADEMY,
        heading=_fill(str(content.get("heading") or subject), ctx),
        lines=[],
        blocks=_blocks(
            _hi(ctx),
            _text(*[_fill(str(line), ctx) for line in content.get("lines") or []]),
            _button(_fill(str(content.get("button_label") or "اطلبوا جلسة تعريفية"), ctx), button_url) if button_url else None,
            _sign(TEAM),
        ),
    )


def _webinar_invite(ctx: SalesEmailContext) -> Message:
    webinar = ctx.extra.get("webinar") or {}
    title = str(webinar.get("title") or "ويبنار أكاديمية المبيعات")
    speaker = webinar.get("speaker_name")
    speaker_lines = [line for line in (f"مع {speaker}" if speaker else None, webinar.get("speaker_title")) if line]
    info = [(label, str(value)) for label, value in (
        ("التاريخ", webinar.get("date_label")),
        ("الوقت", f"{webinar['time_label']} بتوقيت السعودية" if webinar.get("time_label") else None),
        ("المنصة", webinar.get("platform")),
    ) if value]
    when = " ".join(part for part in (
        f"يوم {webinar['date_label']}" if webinar.get("date_label") else None,
        f"الساعة {webinar['time_label']} بتوقيت السعودية" if webinar.get("time_label") else None,
    ) if part)
    intro = f"يسعدنا ندعوكم لويبنار «{title}»" + (f" مع {speaker}" if speaker else "") + (f"، {when}." if when else ".")
    lines = [str(line) for line in webinar.get("lines") or [intro]]
    points = [str(p) for p in webinar.get("points") or [] if p]
    return Message(
        subject=f"دعوة خاصة: {title}",
        eyebrow=None,
        heading=None,
        lines=[],
        hero={"chip": "ويبنار · بث مباشر", "title": title, "lines": speaker_lines},
        blocks=_blocks(
            _hi(ctx),
            _text(*lines, tone="muted"),
            {"type": "info", "items": info} if info else None,
            {"type": "numbered", "title": "وش بتستفيدون منه:", "items": points} if points else None,
            _button(str(webinar.get("link_label") or "سجلوا مقعدكم"), webinar.get("link")),
            _text("المقاعد محدودة، ونتمنى نشوفكم معنا.", tone="muted"),
            _sign(TEAM),
        ),
    )


def blocks_text(message: "Message") -> list[str]:
    """Plain-text version of a block email."""
    out: list[str] = [line for line in (message.heading, message.subheading) if line]
    if message.hero:
        out = [message.hero["title"], *message.hero.get("lines", [])]
    for b in message.blocks:
        kind = b["type"]
        if kind == "salutation":
            out += ["", f"هلا {b['name']}،"]
        elif kind == "text":
            out += [*b["lines"]]
        elif kind == "progress":
            out += [f"{i}. {step}" for i, step in enumerate(b["steps"], 1)]
        elif kind == "meeting_card":
            out += ["", f"الموعد: {b['date']} {b['time']} (بتوقيت السعودية)", f"المدة: {b['duration']}"]
            if b.get("expert"):
                out.append(f"الخبير: {b['expert']}")
            if b.get("join_url"):
                out.append(f"الانضمام للاجتماع: {b['join_url']}")
        elif kind == "links":
            out += [f"{label}: {url}" for label, url in b["items"]]
        elif kind in ("numbered", "icon_list", "dark_steps"):
            if b.get("title"):
                out += ["", b["title"]]
            else:
                out += [""]
            items = [item if isinstance(item, str) else item[0] for item in b["items"]]
            out += [f"{i}. {item}" for i, item in enumerate(items, 1)]
        elif kind == "timeline":
            out += [f"{b['now_label']}: {b['now_text']}", f"{b['next_label']}: {b['next_text']}"]
        elif kind == "quote":
            out += [f"{b['text']} {b['highlight']}"]
        elif kind in ("meta", "info"):
            out += [f"{label}: {value}" for label, value in b["items"]]
        elif kind == "button" and b.get("url"):
            out += ["", f"{b['label']}: {b['url']}"]
        elif kind == "video":
            out += ["", f"{b['label']}: {b['url']}"]
        elif kind == "bar_chart":
            out += ["", *([b["title"]] if b.get("title") else []), *[f"• {i['label']}: {i['display']}" for i in b["items"]],
                    *([b["note"]] if b.get("note") else [])]
        elif kind == "image" and b.get("href"):
            out += ["", f"{b.get('alt') or 'الرابط'}: {b['href']}"]
        elif kind == "signature":
            out += ["", *b["lines"]]
    return out


MESSAGES: dict[str, Callable[[SalesEmailContext], Message]] = {
    "lead_welcome": _lead_welcome,
    "lead_followup": _lead_followup,
    "meeting_confirmed": _meeting_confirmed,
    "meeting_reminder": _meeting_reminder,
    "proposal_sent": _proposal_sent,
    "proposal_followup": _proposal_followup,
    "deal_won": _deal_won,
    "lead_call_attempt": _lead_call_attempt,
    "meeting_warmup": _meeting_warmup,
    "meeting_reschedule": _meeting_reschedule,
    "meeting_held": _meeting_held,
    "objection_content": _objection_content,
    "hesitant_articles": _hesitant_articles,
    "hesitant_free_product": _hesitant_free_product,
    "hesitant_case_study": _hesitant_case_study,
    "hesitant_offer": _hesitant_offer,
    "review_request": _review_request,
    "lost_recontact": _lost_recontact,
    "meeting_reminder_24h": _meeting_reminder_24h,
    "meeting_cancelled": _meeting_cancelled,
    "attended_thanks": _attended_thanks,
    "noshow_reschedule": _noshow_reschedule,
    "nurture_1": _nurture_1,
    "nurture_2": _nurture_2,
    "nurture_3": _nurture_3,
    "webinar_invite": _webinar_invite,
    "nobooking_d1": _nobooking_d1,
    "nobooking_video_d5": _nobooking_video_d5,
    "nobooking_close_d10": _nobooking_close_d10,
    "noshow_video_w1": _noshow_video_w1,
    "attended_quiet_question_d5": _attended_quiet_question_d5,
    "attended_quiet_options_d12": _attended_quiet_options_d12,
    "quote_quiet_close_d15": _quote_quiet_close_d15,
    "internal_new_lead": _internal_new_lead,
    "internal_escalation": _internal_escalation,
}


_MAILTO_QUERY = re.compile(r"mailto:([^?\s]+)(?:\?\S*)?")


def _plain_text(lines: list[str]) -> str:
    """Right-to-left lines; a ``mailto:`` link reads as the address only."""
    return "\n".join(f"\u200f{_MAILTO_QUERY.sub(r'\1', line)}" if line else line for line in lines)


def build_sales_email(
    settings: Settings,
    key: str,
    *,
    to_email: str,
    ctx: SalesEmailContext,
    document: dict[str, Any] | None = None,
) -> OutboundEmail:
    """``document``: the key's published email-studio document; it replaces the code builder."""
    if document is not None:
        from app.modules.messaging.infrastructure.email_documents import document_message

        message = _with_utm(document_message(document, ctx), key)
        return _build_academy_email(settings, key, message, to_email=to_email, ctx=ctx)
    builder = MESSAGES.get(key) or (_marketing_copy if key.startswith("mkt_") else None)
    if builder is None:
        raise KeyError(key)
    message = builder(ctx)
    if message.blocks:
        message = _with_utm(message, key)
        return _build_academy_email(settings, key, message, to_email=to_email, ctx=ctx)
    support_email = settings.support_from_email
    signature = None if message.internal else (message.signature or _signature(ctx))
    html = render_email(
        TEMPLATE,
        {
            "subject": message.subject,
            "eyebrow": message.eyebrow,
            "heading": message.heading,
            "recipient_name": ctx.recipient_name,
            "lines": message.lines,
            "details": message.details,
            "steps": message.steps,
            "steps_title": message.steps_title,
            "salutation": message.salutation,
            "buttons": message.buttons,
            "closing_lines": message.closing_lines,
            "action_url": message.action_url,
            "action_label": message.action_label,
            "signature": signature,
            "logo_url": settings.notifications_logo_url,
            "base_url": settings.notifications_base_url,
            "website": settings.invoice_website,
            "support_email": support_email,
        },
    )
    text_lines = [message.salutation or f"مرحبًا {ctx.recipient_name}،", "", *message.lines, ""]
    text_lines += [f"{label}: {value}" for label, value in message.details]
    if message.steps:
        text_lines += ["", *[f"{i}. {step}" for i, step in enumerate(message.steps, 1)]]
    if message.action_url:
        text_lines += ["", f"{message.action_label}: {message.action_url}"]
    text_lines += [f"{label}: {url}" for label, url in message.buttons]
    if message.closing_lines:
        text_lines += ["", *message.closing_lines]
    if signature:
        text_lines += ["", signature]
    reply_to = settings.crm_email_reply_to or (None if message.internal else ctx.rep_email) or settings.notifications_reply_to
    return OutboundEmail(
        to=to_email,
        subject=message.subject,
        html=html,
        # U+200F (right-to-left mark) makes plain-text views align each Arabic line to the right.
        text=_plain_text(text_lines),
        from_email=settings.crm_email_from or settings.notifications_from_email,
        from_name=settings.crm_email_from_name,
        reply_to=reply_to,
        tags=[{"name": "category", "value": f"crm_{key}"}, {"name": "source", "value": "mastery-backend"}],
    )


ACADEMY_TEMPLATE = "b2b_sales_academy_email.html.j2"
DEFAULT_ASSETS_BASE = "https://business.sales.emasteryacademy.com/email"
# Links we do not tag: meeting rooms, calendars and videos keep their own URLs clean.
_NO_UTM_HOSTS = ("meet.google.com", "calendar.google.com", "youtube.com", "youtu.be", "zoom.us")


def add_utm(url: str | None, campaign: str) -> str | None:
    """``utm_source=crm&utm_medium=email&utm_campaign=<key>`` on our own links (existing utm_* kept)."""
    if not url or not url.startswith(("http://", "https://")):
        return url
    parts = urlsplit(url)
    host = parts.netloc.lower()
    if any(host == h or host.endswith("." + h) for h in _NO_UTM_HOSTS):
        return url
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if any(k.startswith("utm_") for k in query):
        return url
    query.update({"utm_source": "crm", "utm_medium": "email", "utm_campaign": campaign})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _with_utm(message: Message, key: str) -> Message:
    from dataclasses import replace

    blocks = []
    for b in message.blocks:
        if b["type"] == "button":
            b = {**b, "url": add_utm(b.get("url"), key)}
        elif b["type"] == "links":
            b = {**b, "items": [(label, add_utm(url, key)) for label, url in b["items"]]}
        blocks.append(b)
    return replace(message, blocks=blocks)


def _build_academy_email(
    settings: Settings, key: str, message: Message, *, to_email: str, ctx: SalesEmailContext
) -> OutboundEmail:
    assets = getattr(settings, "crm_email_assets_base_url", DEFAULT_ASSETS_BASE)
    first_text = next((b["lines"][0] for b in message.blocks if b["type"] == "text" and b["lines"]), "")
    theme = message.theme or {}
    html = render_email(
        ACADEMY_TEMPLATE,
        {
            "subject": message.subject,
            "preheader": (message.preheader or first_text)[:140],
            "accent": theme.get("accent"),
            "show_logo": theme.get("header", "logo") != "none",
            "eyebrow": message.eyebrow,
            "heading": message.heading,
            "subheading": message.subheading,
            "hero": message.hero,
            "blocks": message.blocks,
            "assets_base": (assets or "").rstrip("/"),
            "partner_logo_url": ctx.partner_logo_url,
            "company": ctx.company,
            "brand": BRAND,
            "contact_email": getattr(settings, "crm_email_contact", None),
            "unsubscribe_url": ctx.unsubscribe_url,
        },
    )
    text_lines = blocks_text(message)
    text_lines += ["", "—", BRAND]
    headers: dict[str, str] = {}
    if ctx.unsubscribe_url:
        text_lines += [f"إلغاء الاشتراك في هذه الرسائل: {ctx.unsubscribe_url}"]
        # RFC 8058 one-click unsubscribe (Gmail / Yahoo bulk-sender rules).
        headers = {
            "List-Unsubscribe": f"<{ctx.unsubscribe_url}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        }
    reply_to = settings.crm_email_reply_to or ctx.rep_email or settings.notifications_reply_to
    return OutboundEmail(
        headers=headers,
        to=to_email,
        subject=message.subject,
        html=html,
        text=_plain_text(text_lines),
        from_email=settings.crm_email_from or settings.notifications_from_email,
        from_name=settings.crm_email_from_name,
        reply_to=reply_to,
        tags=[{"name": "category", "value": f"crm_{key}"}, {"name": "source", "value": "mastery-backend"}],
    )
