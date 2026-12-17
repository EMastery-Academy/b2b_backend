"""WhatsApp message catalog: journey message key -> approved SendPulse/Meta template.

WhatsApp only lets a business start a conversation with a template Meta approved, so
every journey message maps to one template plus the ordered values for its ``{{n}}``
placeholders. Templates already approved on the bot are reused; the rest carry an Arabic
draft that ``POST /admin/crm/whatsapp/templates/submit`` sends for approval (names
prefixed ``mb_``). Until a template is APPROVED its message is skipped, never improvised.

Pure domain code: no I/O. Values come from the activity (customer, rep, meeting, links).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.core.booking_links import BLOCKED_MESSAGE, BLOCKED_REASON, contains_booking_link

SENDPULSE_TAG = "mastery-backend"  # tags are additive; other bot flows ignore them
NURTURE_TAG = "mastery-nurture"

# Placeholder values the activity can provide.
#   first_name, rep_name, company, meeting_at, meeting_date (الخميس 10 ديسمبر 2026), meeting_when, meeting_link,
#   link:<content key> (CRM_CONTENT_LINKS: articles, free_product, case_study, offer, review),
#   meeting_time (HH:MM Riyadh), header_image_url (IMAGE header)
# Meta does not let an approved text change, so new wording gets a new template name (…_v2).
# Nothing links a booking page: customers reply with a time and staff schedule the meeting.


@dataclass(frozen=True)
class WhatsAppTemplate:
    key: str
    name: str
    category: str  # UTILITY | MARKETING
    body_params: tuple[str, ...]
    language: str = "ar"
    draft: str | None = None  # body text for a template we submit ourselves
    examples: tuple[str, ...] = field(default=())
    header_image: bool = False  # IMAGE header filled from values["header_image_url"]
    fallback: str | None = None  # catalog key used while this template is not approved yet
    header: str | None = None  # text header, no variables
    footer: str | None = None
    buttons: tuple[dict[str, str], ...] = ()  # {"type": "QUICK_REPLY", "text"} | {"type": "URL", "text", "url"}


def _t(key: str, name: str, category: str, params: tuple[str, ...], **kw: Any) -> WhatsAppTemplate:
    return WhatsAppTemplate(key=key, name=name, category=category, body_params=params, **kw)


_EXAMPLES = {
    "first_name": "أحمد",
    "company": "شركة النخبة",
    "rep_name": "سارة",
    "meeting_date": "الخميس 10 ديسمبر 2026",
    "meeting_link": "https://meet.google.com/abc-defg-hij",
    "meeting_time": "11:00",
}
# One example per variable, for previews and for templates written by staff.
SAMPLE_VALUES = {**_EXAMPLES, "meeting_at": "2026-12-10 11:00", "meeting_when": "غدًا", "link": "https://emasteryacademy.com"}


def _sa(key: str, category: str, params: tuple[str, ...], draft: str, **kw: Any) -> WhatsAppTemplate:
    """A Sales Academy draft: template name = key unless ``name`` says otherwise, examples from ``_EXAMPLES``."""
    return WhatsAppTemplate(
        key=key, name=kw.pop("name", key), category=category, body_params=params, draft=draft,
        examples=tuple(_EXAMPLES[name] for name in params), **kw,
    )


CATALOG: dict[str, WhatsAppTemplate] = {
    t.key: t
    for t in (
        # ---------------------------------------------------- existing approved templates
        _t("proposal_followup", "followup", "MARKETING", ("first_name", "rep_name")),
        _t("meeting_confirmed", "appointmentconfirm", "MARKETING", ("meeting_at", "rep_name", "meeting_link")),
        _t("meeting_moved_basic", "appointmentdelayed", "UTILITY", ("meeting_at", "rep_name", "meeting_link")),
        # ---------------------------------------------------- drafts (submitted by the admin endpoint)
        _sa("lead_followup", "MARKETING", ("first_name", "rep_name"),
            "مرحبًا {{1}}،\nمعك {{2}} من أكاديمية ماستري. وصلنا طلبكم في أكاديمية المبيعات ولم نتمكن بعد من "
            "ترتيب الجلسة التعريفية.\nردّوا علينا باليوم والوقت المناسبين لكم ونرسل لكم تفاصيل الموعد.",
            name="mb_lead_followup_v2"),
        # The rep's call was not answered (No Answer 1/2/3, domain/no_answer.py). Wording from the
        # sales team; it starts and ends with text, as Meta requires.
        _sa(
            "sa_no_answer",
            "UTILITY",
            ("first_name",),
            "*فريق اكاديمية المبيعات*\n\nمرحبا {{1}} ، حاولنا نتواصل معك بمكالمة بس ما قدرنا نوصلك\n"
            "متى يكون الوقت المناسب نتصل فيك و نحدد موعد لمناقشة التفاصيل؟",
        ),
        _sa("lead_call_attempt", "UTILITY", ("first_name", "rep_name"),
            "مرحبًا {{1}}،\nحاولنا الاتصال بكم اليوم بخصوص طلبكم في أكاديمية المبيعات ولم نتمكن من الوصول إليكم.\n"
            "ردّوا على هذه الرسالة بالوقت المناسب لكم وسنعاود الاتصال. مع تحيات {{2}}، فريق ماستري",
            name="mb_call_attempt_v2"),
        _sa("meeting_postponed", "UTILITY", ("first_name",),
            "مرحبًا {{1}}،\nتم تأجيل موعد جلستكم التعريفية مع أكاديمية ماستري.\n"
            "ردّوا علينا باليوم والوقت المناسبين لكم ونرسل لكم تفاصيل الموعد الجديد.",
            name="mb_meeting_postponed_v2"),
        _t(
            "meeting_warmup",
            "mb_meeting_warmup",
            "MARKETING",
            ("first_name", "meeting_at", "link:articles"),
            draft=(
                "مرحبًا {{1}}،\nاستعدادًا لجلستكم مع أكاديمية ماستري ({{2}})، جهزنا لكم محتوى قصيرًا "
                "عن تطوير فرق المبيعات:\n{{3}}\nنراكم قريبًا."
            ),
            examples=("أحمد", "2026-12-10 11:00", "https://emasteryacademy.com/blog"),
        ),
        _t(
            "meeting_reminder",
            "mb_meeting_reminder",
            "UTILITY",
            ("first_name", "meeting_when", "meeting_at", "rep_name"),
            draft=(
                "مرحبًا {{1}}،\nتذكير بموعد جلستكم مع أكاديمية ماستري {{2}} في {{3}} بتوقيت الرياض.\n"
                "المستشار: {{4}}\nنتطلع للقائكم."
            ),
            examples=("أحمد", "غدًا", "2026-12-10 11:00", "سارة"),
        ),
        _t(
            "meeting_held",
            "mb_meeting_held",
            "MARKETING",
            ("first_name", "rep_name"),
            draft=(
                "مرحبًا {{1}}،\nشكرًا لوقتكم في جلسة اليوم. أرسلنا إلى بريدكم ملخص النقاش والخطوات القادمة.\n"
                "لأي استفسار يمكنكم الرد على هذه الرسالة، معكم {{2}} من أكاديمية ماستري."
            ),
            examples=("أحمد", "سارة"),
        ),
        _t(
            "objection_content",
            "mb_objection_content",
            "MARKETING",
            ("first_name", "link:case_study"),
            draft=(
                "مرحبًا {{1}}،\nجمعنا لكم إجابات أكثر الأسئلة التي تطرحها الشركات قبل البدء، "
                "مع قصة نجاح لفريق مبيعات مشابه:\n{{2}}\nيسعدنا الإجابة عن أي سؤال آخر."
            ),
            examples=("أحمد", "https://emasteryacademy.com/case-study"),
        ),
        _t(
            "proposal_sent",
            "mb_proposal_sent",
            "UTILITY",
            ("first_name", "company", "rep_name"),
            draft=(
                "مرحبًا {{1}}،\nأرسلنا إلى بريدكم العرض الفني والمالي لبرنامج تطوير فريق المبيعات في {{2}}.\n"
                "يسعدنا مناقشته معكم والإجابة عن أي استفسار. مع تحيات {{3}}، أكاديمية ماستري."
            ),
            examples=("أحمد", "شركة النخبة", "سارة"),
        ),
        _t(
            "hesitant_articles",
            "mb_hesitant_articles",
            "MARKETING",
            ("first_name", "link:articles"),
            draft=(
                "مرحبًا {{1}}،\nنعرف أن قرار تطوير الفريق يحتاج وقتًا. اخترنا لكم مقالات قصيرة تساعدكم في التقييم:\n"
                "{{2}}\nفريق أكاديمية ماستري"
            ),
            examples=("أحمد", "https://emasteryacademy.com/blog"),
        ),
        _t(
            "hesitant_free_product",
            "mb_hesitant_free_product",
            "MARKETING",
            ("first_name", "link:free_product"),
            draft=(
                "مرحبًا {{1}}،\nهدية من أكاديمية ماستري: محتوى مجاني يمكن لفريقكم البدء به اليوم:\n{{2}}\n"
                "نتمنى أن يفيدكم."
            ),
            examples=("أحمد", "https://emasteryacademy.com/free"),
        ),
        _t(
            "hesitant_case_study",
            "mb_hesitant_case_study",
            "MARKETING",
            ("first_name", "link:case_study"),
            draft=(
                "مرحبًا {{1}}،\nهذه قصة شركة رفعت نتائج فريق مبيعاتها مع أكاديمية ماستري:\n{{2}}\n"
                "يسعدنا مناقشة ما يناسب فريقكم."
            ),
            examples=("أحمد", "https://emasteryacademy.com/case-study"),
        ),
        _t(
            "hesitant_offer",
            "mb_hesitant_offer",
            "MARKETING",
            ("first_name", "link:offer", "rep_name"),
            draft=(
                "مرحبًا {{1}}،\nلدينا عرض خاص لفترة محدودة على برامج تطوير فرق المبيعات:\n{{2}}\n"
                "للاستفسار ردّوا على هذه الرسالة أو تواصلوا مع {{3}} مباشرة."
            ),
            examples=("أحمد", "https://emasteryacademy.com/offer", "سارة"),
        ),
        _t(
            "deal_won",
            "mb_deal_won",
            "UTILITY",
            ("first_name", "company", "rep_name"),
            draft=(
                "مرحبًا {{1}}،\nأهلًا بكم في أكاديمية ماستري! يسعدنا انضمام فريق {{2}} إلينا.\n"
                "أرسلنا إلى بريدكم خطوات البدء، وسيتواصل معكم {{3}} لترتيب الانطلاق."
            ),
            examples=("أحمد", "شركة النخبة", "سارة"),
        ),
        _t(
            "review_request",
            "mb_review_request",
            "MARKETING",
            ("first_name", "link:review"),
            draft=(
                "مرحبًا {{1}}،\nمضت ثلاثة أسابيع على انطلاق فريقكم مع أكاديمية ماستري. يهمنا رأيكم، "
                "ويسعدنا تقييمكم من هنا:\n{{2}}\nشكرًا لثقتكم."
            ),
            examples=("أحمد", "https://emasteryacademy.com/review"),
        ),
        _sa("lost_recontact", "MARKETING", ("first_name", "rep_name"),
            "مرحبًا {{1}}،\nمعك {{2}} من أكاديمية ماستري. تواصلنا قبل فترة بخصوص تطوير فريق المبيعات لديكم، "
            "وأحببنا أن نطمئن على خططكم الحالية.\nإن كان الوقت مناسبًا الآن، ردّوا علينا بالموعد المناسب لجلسة قصيرة.",
            name="mb_lost_recontact_v2"),
        # ---------------------------------------------------- Sales Academy matrix (automation_scripts.docx.md)
        # Wording from the script (Saudi register). Meta rejects a body that starts or ends with a
        # variable, hence the opening «هلا {{1}}» and a short closing line after a link.
        # Track 1: confirmations and reminders are UTILITY; track-2 chasers are MARKETING.
        _sa("sa_welcome", "UTILITY", ("first_name",),
            "هلا {{1}}، حيّاكم الله 👋 وصلنا طلبكم في أكاديمية المبيعات من ماستري أكاديمي للأعمال، وراح يتواصل "
            "معكم خبير المبيعات قريب.\nوإذا حبيتوا نرتب الجلسة التعريفية (٣٠ دقيقة) بسرعة، ردّوا علينا باليوم "
            "والوقت اللي يناسبكم.",
            name="sa_welcome_v2"),
        _sa("sa_booked_card", "UTILITY", ("first_name", "rep_name", "meeting_date", "meeting_time", "meeting_link"),
            "هلا {{1}}، تم تأكيد جلستكم مع أكاديمية المبيعات ✅\nالخبير: {{2}}\nالتاريخ: {{3}}\n"
            "الوقت: {{4}} بتوقيت السعودية\nرابط الدخول (Google Meet): {{5}}\n"
            "وإذا احتجتوا تغيّرون الموعد، بس ردّوا على هالرسالة.",
            name="sa_booked_card_v2", fallback="meeting_confirmed"),
        _sa("meeting_moved", "UTILITY", ("first_name", "rep_name", "meeting_date", "meeting_time", "meeting_link"),
            "هلا {{1}}، تم تغيير موعد جلستكم مع أكاديمية المبيعات.\nالخبير: {{2}}\nالتاريخ الجديد: {{3}}\n"
            "الوقت: {{4}} بتوقيت السعودية\nرابط الدخول (Google Meet): {{5}}\n"
            "وإذا ما ناسبكم الوقت، ردّوا على هالرسالة.",
            name="sa_meeting_moved_v2", fallback="meeting_moved_basic"),
        _sa("sa_meeting_cancelled", "UTILITY", ("first_name", "meeting_date", "meeting_time"),
            "هلا {{1}}، تم إلغاء جلستكم مع أكاديمية المبيعات يوم {{2}} الساعة {{3}} بتوقيت السعودية.\n"
            "وإذا حبيتوا نرتب موعد ثاني، ردّوا علينا بالوقت اللي يناسبكم."),
        _sa("sa_reminder_3h", "UTILITY", ("first_name", "meeting_time", "meeting_link"),
            "هلا {{1}}، تذكير بجلستنا اليوم الساعة {{2}} بتوقيت السعودية.\nهذا رابط الدخول: {{3}}\nنشوفكم على خير."),
        _sa("sa_reminder_15m", "UTILITY", ("first_name", "meeting_link"),
            "هلا {{1}}، جلستنا تبدأ بعد ١٥ دقيقة، وننتظركم هنا: {{2}}\nنشوفكم بعد شوي."),
        _sa("sa_attended_thanks", "UTILITY", ("first_name", "company"),
            "يعطيكم العافية {{1}} على جلسة اليوم 🌿 راح يوصلكم العرض المخصص لـ{{2}} خلال يوم عمل، "
            "وإن احتجتوا أي شيء نحن حاضرين.",
            name="sa_attended_thanks_v2"),
        _sa("sa_quote_1h", "UTILITY", ("first_name", "company"),
            "هلا {{1}}، أرسلنا لكم عرض {{2}} على الإيميل. إن ما وصلكم أو حبيتوا نشرحه معكم، قولوا لنا وأبشروا."),
        _sa("sa_won", "UTILITY", ("first_name",),
            "أهلاً بكم {{1}} في عائلة أكاديمية المبيعات 🤝 شكراً لثقتكم، وراح يتواصل معكم منسق البرنامج قريب "
            "عشان نرتب الخطوات الجاية."),
        # Track 2 · A) registered, no booking
        _sa("sa_nobooking_4h", "MARKETING", ("first_name",),
            "هلا {{1}}، شفنا إنكم سجلتوا في أكاديمية المبيعات وحبينا نسهّل عليكم الخطوة الجاية 🌿\n"
            "اكتبوا لنا هنا اليوم والوقت اللي يناسبكم للجلسة التعريفية (٣٠ دقيقة)، ونرسل لكم تفاصيل الموعد.",
            name="sa_nobooking_4h_v2"),
        _sa("sa_nobooking_d3", "MARKETING", ("first_name",),
            "هلا {{1}}، يسعد أوقاتكم. لو عندكم أي سؤال قبل الجلسة التعريفية، اكتبوه هنا ونرد عليكم 🙏\n"
            "وإذا جاهزين، أرسلوا لنا الوقت اللي يناسبكم.",
            name="sa_nobooking_d3_v2"),
        _sa("sa_nobooking_d7", "MARKETING", ("first_name",),
            "هلا {{1}}، نتابع معكم بشكل خفيف 😊 الجلسة التعريفية ما زالت متاحة لكم. متى ما كان الوقت مناسب، "
            "ردّوا علينا باليوم والساعة ونرتبها لكم.",
            name="sa_nobooking_d7_v2"),
        # Track 2 · B) no-show
        _sa("sa_noshow_30m", "UTILITY", ("first_name",),
            "هلا {{1}}، يمكن شغلتكم الأمور وما قدرتم تنضمون. ولا يهمكم، نقدر نرتب لكم وقت ثاني بكل سهولة. "
            "ردّوا علينا بالوقت اللي يناسبكم.",
            name="sa_noshow_30m_v2"),
        _sa("sa_noshow_rebook", "MARKETING", ("first_name",),
            "السلام عليكم {{1}}، موعد الجلسة مع أكاديمية المبيعات لا يزال متاح لإعادة الجدولة. "
            "ردّوا علينا باليوم والوقت اللي يناسبكم ونرسل لكم التفاصيل.",
            name="sa_noshow_rebook_v2"),
        # Track 2 · C) attended, then quiet
        _sa("sa_attended_quiet_d3", "MARKETING", ("first_name", "company"),
            "هلا {{1}}، نشكركم مرة ثانية على الجلسة 🌿 إذا في أي معلومة إضافية تحبون نضيفها عشان يطلع العرض "
            "مضبوط على احتياج {{2}}، اكتبوها هنا وبناخذها بالحسبان."),
        _sa("sa_attended_quiet_d8", "MARKETING", ("first_name",),
            "هلا {{1}}، نتابع معكم بشكل خفيف. إذا الوقت غير مناسب الحين، قولوا لنا متى نرجع لكم "
            "ونتواصل في الوقت اللي تحددونه 🙏"),
        # Track 2 · D) quote, then quiet
        _sa("sa_quote_followup", "MARKETING", ("first_name", "company"),
            "هلا {{1}}، نتمنى وصلكم عرض {{2}} على الإيميل. إذا عندكم أي استفسار أو تبون نشرح لكم نقطة معيّنة، "
            "نحن حاضرين 🌿",
            fallback="proposal_followup"),
        _sa("sa_quote_final", "MARKETING", ("first_name",),
            "هلا {{1}}، متابعة أخيرة بخصوص العرض. نحن بخدمتكم متى ما كنتم جاهزين للخطوة الجاية، وإذا تغيّرت "
            "الأولويات قولوا لنا ونرتب الأمور بما يناسبكم."),
    )
}

# Journey keys that resolve to another catalog entry.
ALIASES = {
    "meeting_reschedule": "meeting_postponed",
    # Their old templates (welcomee, appointmentmissed) carry a button to the retired booking page.
    "lead_welcome": "sa_welcome",
    "meeting_missed": "sa_noshow_30m",
}


def parse_overrides(raw: str | None) -> dict[str, dict[str, str]]:
    """CRM_WHATSAPP_TEMPLATES: {"lead_welcome": {"name": "welcome_v2", "language": "ar"}}."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): {str(kk): str(vv) for kk, vv in v.items()} for k, v in data.items() if isinstance(v, dict)}


def parse_links(raw: str | None) -> dict[str, str]:
    """CRM_CONTENT_LINKS: {"articles": "https://...", ...}; non-http values are dropped."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if str(v).startswith(("http://", "https://"))}


class TemplateNotUsable(ValueError):
    """The message cannot be sent with this template right now (reason in the message)."""


_PLACEHOLDER = re.compile(r"\{\{(\d+)\}\}")


# Values a custom template's {{n}} may take (what the send activity fills in).
CUSTOM_PARAMS = ("first_name", "rep_name", "company", "meeting_at", "meeting_date", "meeting_when", "meeting_link",
                 "meeting_time")
CUSTOM_KEY = re.compile(r"^[a-z][a-z0-9_]{2,39}$")
CUSTOM_CATEGORIES = ("UTILITY", "MARKETING")
MAX_HEADER = 60  # header and footer
MAX_BUTTON_TEXT = 25
MAX_BUTTONS = 10
MAX_LINK_BUTTONS = 2
_LINK = re.compile(r"^https://[^\s{}]{3,1900}$")


def check_custom(key: str, spec: dict[str, Any]) -> list[str]:
    """Problems with one custom template (empty = fine). Meta's rules: positional {{1}}…{{n}}, the
    body neither starts nor ends with a variable, at most 1024 characters."""
    problems: list[str] = []
    if not CUSTOM_KEY.match(key):
        problems.append("key: 3–40 characters, lowercase letters, digits and _ , starting with a letter")
    if key in CATALOG or key in ALIASES:
        problems.append(f"{key} is a built-in message; pick another key")
    if spec.get("category") not in CUSTOM_CATEGORIES:
        problems.append("category is UTILITY or MARKETING")
    return problems + check_body(str(spec.get("body") or ""), list(spec.get("params") or [])) + check_extras(spec)


def check_extras(spec: dict[str, Any]) -> list[str]:
    """Problems with the optional header, footer and buttons. None of them may hold a variable: a send
    fills the body only."""
    problems: list[str] = []
    for part in ("header", "footer"):
        value = spec.get(part)
        if not value:
            continue
        if not isinstance(value, str) or len(value) > MAX_HEADER or "\n" in value:
            problems.append(f"{part}: one line, up to {MAX_HEADER} characters")
        elif "{" in value:
            problems.append(f"{part}: variables are allowed in the body only")
    buttons = spec.get("buttons") or []
    if not isinstance(buttons, list) or not all(isinstance(b, dict) for b in buttons):
        return [*problems, "buttons: a list of buttons"]
    if len(buttons) > MAX_BUTTONS:
        problems.append(f"buttons: up to {MAX_BUTTONS}")
    links = [b for b in buttons if b.get("type") == "URL"]
    if len(links) > MAX_LINK_BUTTONS:
        problems.append(f"buttons: up to {MAX_LINK_BUTTONS} links")
    # Meta wants the same kind side by side: all the replies, then all the links (or the reverse).
    kinds = [b.get("type") for b in buttons]
    if sum(1 for a, b in zip(kinds, kinds[1:], strict=False) if a != b) > 1:
        problems.append("buttons: keep the replies together and the links together")
    texts = [str(b.get("text") or "").strip() for b in buttons]
    if any(not text or len(text) > MAX_BUTTON_TEXT or "{" in text for text in texts):
        problems.append(f"button text: 1–{MAX_BUTTON_TEXT} characters, no variables")
    if len(set(texts)) != len(texts):
        problems.append("button text: each button needs its own text")
    if any(kind not in ("QUICK_REPLY", "URL") for kind in kinds):
        problems.append("button type is QUICK_REPLY or URL")
    if any(not _LINK.match(str(b.get("url") or "")) for b in links):
        problems.append("button link: a full https:// address with no variables")
    if contains_booking_link([spec.get("header"), spec.get("footer"), buttons]):
        problems.append(f"body: {BLOCKED_MESSAGE}")
    return problems


def check_body(body: str, params: list[Any]) -> list[str]:
    """Problems with a template text and what fills its placeholders, whoever wrote it."""
    problems: list[str] = []
    if not body.strip() or len(body) > 1024:
        problems.append("body: 1–1024 characters")
    if contains_booking_link(body):
        problems.append(f"body: {BLOCKED_MESSAGE}")
    for name in params:
        if name not in CUSTOM_PARAMS and not (isinstance(name, str) and name.startswith("link:")):
            problems.append(f"param {name!r} is not one of {', '.join(CUSTOM_PARAMS)} or link:<content key>")
    numbers = sorted({int(n) for n in _PLACEHOLDER.findall(body)})
    if numbers != list(range(1, len(numbers) + 1)):
        problems.append("placeholders are numbered {{1}}, {{2}} … with no gaps")
    if len(numbers) != len(params):
        problems.append(f"the body has {len(numbers)} placeholders but {len(params)} params")
    stripped = body.strip()
    if _PLACEHOLDER.match(stripped) or re.search(r"\{\{\d+\}\}$", stripped):
        problems.append("Meta rejects a body that starts or ends with a variable")
    return problems


def parse_custom(raw: str | None) -> dict[str, WhatsAppTemplate]:
    """CRM_WHATSAPP_CUSTOM_TEMPLATES: {"key": {"category", "body", "params": [...], "header", "footer",
    "buttons"}} -> catalog entries (template name = key). Invalid entries are dropped."""
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, WhatsAppTemplate] = {}
    for key, spec in data.items():
        if not isinstance(spec, dict) or check_custom(str(key), spec):
            continue
        params = tuple(str(p) for p in spec.get("params") or [])
        out[str(key)] = WhatsAppTemplate(
            key=str(key), name=str(key), category=str(spec["category"]), body_params=params,
            draft=str(spec["body"]), header=spec.get("header") or None, footer=spec.get("footer") or None,
            buttons=tuple(clean_button(b) for b in spec.get("buttons") or []),
            # Same samples as the preview: Meta's reviewers read them.
            examples=tuple(SAMPLE_VALUES.get(p, SAMPLE_VALUES["link"]) for p in params),
        )
    return out


def clean_button(button: dict[str, Any]) -> dict[str, str]:
    names = ("type", "text", "url") if button.get("type") == "URL" else ("type", "text")
    return {name: str(button.get(name) or "").strip() for name in names}


def resolve(key: str, overrides: dict[str, dict[str, str]] | None = None,
            custom: dict[str, WhatsAppTemplate] | None = None) -> WhatsAppTemplate | None:
    """Catalog entry for a journey message (built-in, else a custom template); CRM_WHATSAPP_TEMPLATES
    may rename the template."""
    entry = CATALOG.get(ALIASES.get(key, key)) or (custom or {}).get(key)
    if entry is None:
        return None
    override = (overrides or {}).get(key) or (overrides or {}).get(entry.key)
    if override:
        from dataclasses import replace

        entry = replace(
            entry, name=override.get("name") or entry.name, language=override.get("language") or entry.language
        )
    return entry


def placeholder_count(text: str | None) -> int:
    numbers = {int(n) for n in _PLACEHOLDER.findall(text or "")}
    return max(numbers) if numbers else 0


def clean_param(value: Any, *, limit: int = 900) -> str:
    """WhatsApp rejects parameters with new lines, tabs or more than 4 spaces in a row."""
    text = re.sub(r"[\r\n\t]+", " ", str(value or ""))
    text = re.sub(r" {2,}", " ", text).strip()
    return text[:limit]


def _component(template: dict[str, Any], kind: str) -> dict[str, Any] | None:
    return next((c for c in template.get("components") or [] if str(c.get("type", "")).upper() == kind), None)


def dynamic_url_button(template: dict[str, Any]) -> tuple[int, str] | None:
    """(index, url prefix) of the first URL button whose link ends with {{1}}."""
    buttons = (_component(template, "BUTTONS") or {}).get("buttons") or []
    for index, button in enumerate(buttons):
        url = str(button.get("url") or "")
        if str(button.get("type", "")).upper() == "URL" and "{{1}}" in url:
            return index, url.split("{{1}}", 1)[0]
    return None


def check_template(entry: WhatsAppTemplate, live: dict[str, Any] | None) -> None:
    """Approved on the bot, with the placeholders we fill; raises ``TemplateNotUsable`` otherwise."""
    if live is None:
        raise TemplateNotUsable(f"template_missing:{entry.name}")
    status = str(live.get("status") or "").upper()
    if status != "APPROVED":
        raise TemplateNotUsable(f"template_{status.lower() or 'unknown'}:{entry.name}")
    if contains_booking_link(live.get("components")):
        raise TemplateNotUsable(f"{BLOCKED_REASON}:{entry.name}")
    body = _component(live, "BODY") or {}
    expected = placeholder_count(body.get("text"))
    if expected != len(entry.body_params):
        raise TemplateNotUsable(f"template_params_mismatch:{entry.name}:{expected}!={len(entry.body_params)}")
    if dynamic_url_button(live) is not None:
        raise TemplateNotUsable(f"template_dynamic_button_unsupported:{entry.name}")


def build_components(
    entry: WhatsAppTemplate, live: dict[str, Any] | None, values: dict[str, str | None]
) -> list[dict[str, Any]]:
    """Template ``components`` for a send; raises ``TemplateNotUsable`` with the reason."""
    check_template(entry, live)
    assert live is not None
    header = _component(live, "HEADER")
    header_format = str((header or {}).get("format", "TEXT")).upper()
    components: list[dict[str, Any]] = []
    if header and header_format == "IMAGE":
        image = str(values.get("header_image_url") or "")
        if not entry.header_image:
            raise TemplateNotUsable(f"template_media_header_unsupported:{entry.name}")
        if not image.startswith("https://"):
            raise TemplateNotUsable("missing_value:header_image_url")
        components.append({"type": "header", "parameters": [{"type": "image", "image": {"link": image}}]})
    elif header and header_format != "TEXT":
        raise TemplateNotUsable(f"template_media_header_unsupported:{entry.name}")

    if entry.body_params:
        parameters = []
        for name in entry.body_params:
            value = clean_param(values.get(name))
            if not value:
                raise TemplateNotUsable(f"missing_value:{name}")
            parameters.append({"type": "text", "text": value})
        components.append({"type": "body", "parameters": parameters})

    if contains_booking_link(components):
        raise TemplateNotUsable(f"{BLOCKED_REASON}:{entry.name}")
    return components


def draft_payload(entry: WhatsAppTemplate) -> dict[str, Any]:
    """Body of ``POST /whatsapp/templates`` for a catalog draft."""
    if not entry.draft:
        raise ValueError(f"{entry.key} has no draft (it uses the existing template {entry.name})")
    if entry.header_image:
        # An IMAGE header needs a Meta media handle as its example: create it in the SendPulse UI.
        raise ValueError(f"{entry.key}: image-header template, create it in SendPulse (WhatsApp → Templates)")
    count = placeholder_count(entry.draft)
    if count != len(entry.body_params) or len(entry.examples) != count:
        raise ValueError(f"{entry.key}: draft placeholders, params and examples disagree")
    body: dict[str, Any] = {"type": "BODY", "text": entry.draft}
    if count:
        body["example"] = {"body_text": [list(entry.examples)]}
    components = [body]
    if entry.header:
        components.insert(0, {"type": "HEADER", "format": "TEXT", "text": entry.header})
    if entry.footer:
        components.append({"type": "FOOTER", "text": entry.footer})
    if entry.buttons:
        components.append({"type": "BUTTONS", "buttons": [dict(button) for button in entry.buttons]})
    return {
        "name": entry.name,
        "language": entry.language,
        "category": entry.category,
        "parameter_format": "positional",
        "components": components,
    }
