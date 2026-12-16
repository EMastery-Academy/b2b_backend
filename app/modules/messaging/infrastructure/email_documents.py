"""Email studio documents ⇄ the code builders in ``emails.py``.

* ``document_message`` renders a (published) studio document into the same ``Message`` the code
  builders return, so studio previews, test sends and journey sends share one template.
* ``seed_document`` turns today's code builder for a key into a draft document: the builder runs
  with a context whose every field is its own merge tag (``company="{company}"``), so the draft
  reproduces the email as it is sent now.

Internal (rep/manager) notifications stay code-only: they carry per-lead data rows.
"""

from __future__ import annotations

from typing import Any

from app.modules.messaging.domain import email_documents as docs
from app.modules.messaging.infrastructure import b2b_emails as em
from app.modules.messaging.infrastructure.b2b_emails import Message, SalesEmailContext

INTERNAL_KEYS = frozenset({"internal_new_lead", "internal_escalation"})


def studio_keys() -> list[str]:
    """Code-built emails the studio can edit (customer-facing only)."""
    return [key for key in em.MESSAGES if key not in INTERNAL_KEYS]


def kind_of(key: str, nurture_keys: frozenset[str] | set[str] = frozenset()) -> str:
    """``nurture_keys``: sales' marketing-style journey emails (``application/email_catalog.py``)."""
    if key.startswith("mkt_"):
        return "marketing"
    if key in INTERNAL_KEYS:
        return "internal"
    return "nurture" if key in nurture_keys else "journey"


# --------------------------------------------------------------------------- context → merge values


def context_values(ctx: SalesEmailContext) -> dict[str, Any]:
    extra = ctx.extra or {}
    # Every extra value: scalars fill text, structured ones (offer_quote, webinar) drive when/unless.
    extras = {k: v for k, v in extra.items() if not callable(v)}
    webinar = extra.get("webinar") if isinstance(extra.get("webinar"), dict) else {}
    return {
        "name": ctx.recipient_name,
        "company": ctx.company,
        "contact_name": extra.get("contact_name"),
        "rep_name": ctx.rep_name,
        "rep_email": ctx.rep_email,
        "rep_phone": ctx.rep_phone,
        "meeting_at": ctx.meeting_at or extra.get("meeting_at_text"),
        "meeting_date": ctx.meeting_date,
        "meeting_time": ctx.meeting_time,
        "meeting_when": em._when(ctx) or None,
        "meeting_link": ctx.meeting_link,
        "calendar_url": ctx.calendar_url,
        "reply_url": ctx.reply_url,
        # Documents published before the booking page was retired: their button becomes the reply.
        "booking_url": ctx.reply_url,
        "proposal_url": ctx.proposal_url,
        "offer_url": extra.get("offer_url"),
        "onboarding_url": extra.get("onboarding_url"),
        "invited_by": extra.get("invited_by"),
        "employees_band": ctx.employees_band,
        "sales_employees": None if ctx.sales_employees is None else str(ctx.sales_employees),
        "country": ctx.country,
        "phone": ctx.phone,
        "email": ctx.email,
        "crm_url": ctx.crm_url,
        "source": ctx.source,
        "utm_campaign": ctx.utm_campaign,
        "unsubscribe_url": ctx.unsubscribe_url,
        "links": dict(ctx.links or {}),
        "extra": extras,
        "webinar": webinar,
    }


# --------------------------------------------------------------------------- document → Message


def document_message(doc: dict[str, Any], ctx: SalesEmailContext) -> Message:
    values = context_values(ctx)
    meta = docs.resolve_meta(doc, values)
    blocks: list[dict[str, Any]] = []
    for b in docs.resolve_blocks(doc, values):
        if b["type"] == "video":
            url = b.get("url") or (ctx.videos or {}).get(b.get("slot") or "")
            video_id = em.youtube_id(url)
            if not url or not video_id:
                continue
            b = {"type": "video", "url": url, "label": b.get("label") or "شاهدوا الفيديو",
                 "thumb": f"https://img.youtube.com/vi/{video_id}/maxresdefault.jpg"}
        elif b["type"] == "offer_chart":
            chart = em._offer_chart(ctx.extra.get("offer_quote") if ctx.extra else None)
            if not chart:
                continue
            b = chart
        if ctx.link_wrap and b["type"] == "button" and b.get("url"):
            b = {**b, "url": ctx.link_wrap(b["url"])}
        elif ctx.link_wrap and b["type"] == "links":
            b = {**b, "items": [(label, ctx.link_wrap(url)) for label, url in b["items"]]}
        blocks.append(b)
    return Message(
        subject=meta.get("subject") or "",
        eyebrow=meta.get("eyebrow"),
        heading=meta.get("heading"),
        subheading=meta.get("subheading"),
        hero=meta.get("hero"),
        lines=[],
        blocks=blocks,
        preheader=meta.get("preheader"),
        theme=dict(doc.get("theme") or {}),
    )


# --------------------------------------------------------------------------- code builder → document

_VIDEO_IDS: dict[str, str] = {}


class _Tags(dict):
    """``links``/``extra`` in the seed context: any key reads back as its own merge tag."""

    def __init__(self, prefix: str, fixed: dict[str, Any] | None = None) -> None:
        super().__init__(fixed or {})
        self._prefix = prefix

    def get(self, key: Any, default: Any = None) -> Any:  # noqa: D401 - dict API
        if dict.__contains__(self, key):
            return dict.__getitem__(self, key)
        return "{" + f"{self._prefix}.{key}" + "}"

    def __missing__(self, key: Any) -> Any:
        return self.get(key)


class _Videos(dict):
    """Every video slot answers with a fake YouTube id we map back to ``{"slot": ...}``."""

    def __init__(self) -> None:
        super().__init__({"_": "_"})  # truthy: builders read ``ctx.videos or {}``

    def get(self, key: Any, default: Any = None) -> Any:
        fake = f"S{len(_VIDEO_IDS):010d}"[:11]
        for known, slot in _VIDEO_IDS.items():
            if slot == key:
                fake = known
                break
        _VIDEO_IDS[fake] = str(key)
        return f"https://youtu.be/{fake}"


# The company's own quote: a marker the seed turns back into {"type": "offer_chart"}.
_OFFER_MARK = {"gross": 100, "users": "__offer__", "years": 1, "pct": 10, "discount": 10, "vat": 15,
               "total": 105, "total_display": 105, "per_user_month": 1}

_WEBINAR = {
    "title": "{webinar.title}", "speaker_name": "{webinar.speaker_name}", "speaker_title": "{webinar.speaker_title}",
    "date_label": "{webinar.date_label}", "time_label": "{webinar.time_label}", "platform": "{webinar.platform}",
    "link": "{webinar.link}", "link_label": "{webinar.link_label}", "lines": ["{webinar.lines}"],
    "points": ["{webinar.points}"],
}


def _seed_context() -> SalesEmailContext:
    return SalesEmailContext(
        recipient_name="{name}",
        company="{company}",
        rep_name="{rep_name}",
        rep_email="{rep_email}",
        rep_phone="{rep_phone}",
        employees_band="{employees_band}",
        sales_employees="{sales_employees}",  # type: ignore[arg-type] - rendered as text only
        country="{country}",
        phone="{phone}",
        email="{email}",
        meeting_at="{meeting_at}",
        meeting_date="{meeting_date}",
        meeting_time="{meeting_time}",
        meeting_link="{meeting_link}",
        calendar_url="{calendar_url}",
        proposal_url="{proposal_url}",
        reply_url="{reply_url}",
        links=_Tags("links"),
        crm_url="{crm_url}",
        source="{source}",
        utm_campaign="{utm_campaign}",
        extra=_Tags("extra", {"offer_quote": _OFFER_MARK, "content": None, "webinar": _WEBINAR,
                              "segment_rows": [], "first_contact_hours": None}),
        videos=_Videos(),
    )


def _plain(value: Any) -> Any:
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


def _seed_block(b: dict[str, Any]) -> dict[str, Any]:
    b = _plain(b)
    if b["type"] == "video":
        fake = em.youtube_id(b.get("url"))
        slot = _VIDEO_IDS.get(fake or "")
        return {"type": "video", "slot": slot, "label": b.get("label")} if slot else {"type": "video", "url": b["url"], "label": b.get("label")}
    if b["type"] == "bar_chart" and "__offer__" in str(b.get("title")):
        return {"type": "offer_chart"}
    if b["type"] == "salutation":
        return {"type": "salutation"} if b.get("name") == "{name}" else {"type": "salutation", "name": b.get("name")}
    return b


def _classic_blocks(message: Message) -> list[dict[str, Any]]:
    """An older-layout message as Sales Academy blocks (publishing moves it to the new design)."""
    out: list[dict[str, Any]] = []
    out.append({"type": "text", "lines": [message.salutation], "tone": "body"} if message.salutation else {"type": "salutation"})
    if message.lines:
        out.append({"type": "text", "lines": list(message.lines), "tone": "body"})
    if message.details:
        out.append({"type": "info", "items": [list(pair) for pair in message.details[:4]]})
    if message.steps:
        out.append({"type": "numbered", "title": message.steps_title, "items": list(message.steps)})
    if message.action_url:
        out.append({"type": "button", "label": message.action_label or em.REPLY_LABEL, "url": message.action_url})
    if message.buttons:
        out.append({"type": "links", "items": [list(pair) for pair in message.buttons]})
    if message.closing_lines:
        out.append({"type": "text", "lines": list(message.closing_lines), "tone": "muted"})
    out.append({"type": "signature", "lines": [message.signature] if message.signature else [em.REGARDS, "{rep_name}", em.TEAM]})
    return out


def _fix_proposal_sent(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Code shows the quote chart when the deal has one, else a list of what the offer covers."""
    out: list[dict[str, Any]] = []
    for b in blocks:
        if b["type"] == "text" and any("ملخصه" in line for line in b["lines"]):
            out.append({**b, "when": "extra.offer_quote", "lines": [b["lines"][0]]})
            out.append({**b, "unless": "extra.offer_quote", "lines": [b["lines"][0].replace("، وهذا ملخصه:", "، وفيه:")]})
        elif b["type"] == "offer_chart":
            out.append(b)
            out.append({"type": "numbered", "unless": "extra.offer_quote", "items": [
                "تشخيص احتياج فريق المبيعات", "المسارات التدريبية المقترحة", "الجدول الزمني للتنفيذ", "الاستثمار المطلوب",
            ]})
        elif b["type"] == "text" and any("صفحة العرض" in line for line in b["lines"]):
            out.append({**b, "when": "extra.offer_quote"})
        else:
            out.append(b)
    return out


def _fix_webinar(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for b in blocks:
        if b["type"] == "text" and b["lines"] == ["{webinar.lines}"]:
            out.append({**b, "when": "webinar.lines"})
            out.append({**b, "unless": "webinar.lines", "lines": [
                "يسعدنا ندعوكم لويبنار «{webinar.title}» مع {webinar.speaker_name}، يوم {webinar.date_label} الساعة "
                "{webinar.time_label} بتوقيت السعودية.",
            ]})
        elif b["type"] == "numbered" and b["items"] == ["{webinar.points}"]:
            out.append({**b, "when": "webinar.points"})
        else:
            out.append(b)
    return out


_SEED_FIXES = {"proposal_sent": _fix_proposal_sent, "webinar_invite": _fix_webinar}


def seed_document(key: str) -> dict[str, Any] | None:
    """The code builder for ``key`` as a validated draft document (None for keys the studio skips)."""
    builder = em.MESSAGES.get(key)
    if builder is None or key in INTERNAL_KEYS:
        return None
    message = builder(_seed_context())
    if message.blocks:
        blocks = [_seed_block(b) for b in message.blocks]
    else:
        blocks = _classic_blocks(message)
    blocks = _SEED_FIXES.get(key, lambda x: x)(blocks)
    meta: dict[str, Any] = {"subject": message.subject}
    for field in ("eyebrow", "heading", "subheading"):
        value = getattr(message, field)
        if value:
            meta[field] = value
    if message.hero:
        meta["hero"] = _plain(message.hero)
    return docs.validate_document({"schema_version": docs.SCHEMA_VERSION, "meta": meta, "theme": {}, "blocks": blocks})


def marketing_seed(row: dict[str, Any] | None, key: str) -> dict[str, Any]:
    """A ``mkt_*`` key as a draft: its crm.marketing_templates copy, else an empty brief."""
    row = row or {}
    lines = [str(line) for line in row.get("lines") or []] or ["اكتبوا نص الرسالة هنا."]
    button_url = str(row.get("button_url") or "{reply_url}")
    return docs.validate_document({
        "schema_version": docs.SCHEMA_VERSION,
        "meta": {"subject": row.get("subject") or key, "eyebrow": em.ACADEMY, "heading": row.get("heading") or row.get("subject") or key},
        "theme": {},
        "blocks": [
            {"type": "salutation"},
            {"type": "text", "lines": lines},
            {"type": "button", "label": row.get("button_label") or "اطلبوا جلسة تعريفية",
             "url": button_url if button_url.startswith(("https://", "{")) else "{reply_url}"},
            {"type": "signature", "lines": [em.TEAM]},
        ],
    })


def preview_context(sample: str = "lead") -> SalesEmailContext:
    """Sample values for studio previews and test sends (never a real customer)."""
    v = {k: meta["sample"] for k, meta in docs.VARIABLES.items()}
    return SalesEmailContext(
        recipient_name=v["name"],
        company=v["company"],
        rep_name=v["rep_name"],
        rep_email=v["rep_email"],
        rep_phone=v["rep_phone"],
        employees_band=v["employees_band"],
        sales_employees=12,
        country=v["country"],
        phone=v["phone"],
        email=v["email"],
        meeting_at=v["meeting_at"],
        meeting_date=v["meeting_date"],
        meeting_time=v["meeting_time"],
        meeting_link=v["meeting_link"],
        calendar_url=v["calendar_url"],
        proposal_url=v["proposal_url"] if sample == "deal" else None,
        reply_url=v["reply_url"],
        links={name: "https://business.sales.emasteryacademy.com/" + name
               for name in ("articles", "free_product", "case_study", "offer", "review")},
        crm_url=v["crm_url"],
        extra={
            "contact_name": v["contact_name"],
            "offer_url": v["offer_url"],
            "onboarding_url": v["onboarding_url"],
            "invited_by": v["invited_by"],
            "when": "غدًا",
            "offer_quote": {"gross": 48000, "users": 12, "years": 1, "pct": 15, "discount": 7200, "vat": 6120,
                            "total": 46920, "total_display": 46920, "per_user_month": 283.33} if sample == "deal" else None,
            "webinar": {"title": "كيف تبني فريق مبيعات يحقق المستهدف", "speaker_name": "د. ثابت حجازي",
                        "speaker_title": "خبير تطوير فرق المبيعات", "date_label": "الخميس 17 ديسمبر",
                        "time_label": "8:00 م", "platform": "Zoom", "link": "https://zoom.us/j/000",
                        "link_label": "سجلوا مقعدكم", "lines": [], "points": []},
        },
        videos={"attended": "https://youtu.be/dQw4w9WgXcQ", "nobooking": "https://youtu.be/dQw4w9WgXcQ",
                "noshow": "https://youtu.be/dQw4w9WgXcQ", "nurture": "https://youtu.be/dQw4w9WgXcQ",
                "attended_quiet": "https://youtu.be/dQw4w9WgXcQ"},
        unsubscribe_url="https://example.com/unsubscribe",
    )
