"""Lead segmentation for the B2B Sales Academy (docs/segmntations.md, sections 4-6).

Every booking answer becomes a segment dimension, and each dimension becomes an ActiveCampaign
tag, an ActiveCampaign contact field and a line in the rep's Bitrix brief:

    A heat      startTimeline           time:month | time:3months | time:exploring
    B plan      plan (package)          plan:start | plan:growth | plan:lead
    C role      jobTitle                role:gm | role:sales_mgr | role:hr | role:dm
    D sector    sector                  sector:<code> (11 + other)
    E pain      challenge (free text)   pain:<category> (9 categories, keyword match)
    F channel   utm_* / click ids / ref src:<channel>
    G behaviour landing events          beh:<code>
    H geography country                 geo:sa | geo:gcc | geo:other

Plus flags: ``email:personal`` (S13), ``committee:missing_dm`` (S11), ``stage:lead`` and
``stage:mql`` (hot + decision maker at intake). Segments S01-S07, S11-S13 are computed here;
the others (S08/S09 per tag, S10 invitees, S14-S17) are tag combinations built in ActiveCampaign.

Pure and deterministic: safe to import from workflow code.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# --------------------------------------------------------------------------- option tables
# Values and labels mirror b2b_sales_academy/demo1/src/lib/booking.ts (the payload carries labels).

TIMELINES = {  # value -> (label, heat, tag)
    "month": ("خلال شهر", "hot", "time:month"),
    "3-months": ("خلال 3 أشهر", "warm", "time:3months"),
    "exploring": ("أستكشف فقط", "cold", "time:exploring"),
}
PLANS = {  # value -> (label, tag, min team size)
    "start": ("باقة انطلاق (10 – 49 موظفاً)", "plan:start", 10),
    "growth": ("باقة نمو (50 – 99 موظفاً)", "plan:growth", 50),
    "lead": ("باقة ريادة (100 موظف فأكثر)", "plan:lead", 100),
}
ROLES = {  # value -> (label, tag)
    "general-manager": ("مدير عام", "role:gm"),
    "sales-manager": ("مدير مبيعات", "role:sales_mgr"),
    "hr": ("موارد بشرية", "role:hr"),
    "decision-maker": ("أنا صاحب القرار", "role:dm"),
}
DECISION_PARTNERS = {
    "general-manager": "المدير العام",
    "sales-manager": "مدير المبيعات",
    "hr-manager": "مدير الموارد البشرية",
    "decision-maker": "أنا صاحب القرار",
}
SECTORS = {  # value -> (label, tag code)
    "real-estate": ("العقار", "real_estate"),
    "insurance": ("التأمين", "insurance"),
    "finance": ("البنوك والتمويل", "finance"),
    "retail": ("التجزئة والتجارة", "retail"),
    "health": ("الصحة والأدوية", "health"),
    "automotive": ("السيارات", "automotive"),
    "telecom-tech": ("الاتصالات والتقنية", "telecom_tech"),
    "hospitality": ("الضيافة والمطاعم", "hospitality"),
    "industry": ("الصناعة والمقاولات", "industry"),
    "education": ("التعليم والتدريب", "education"),
}
GCC = frozenset({"AE", "KW", "QA", "BH", "OM"})
DECIDERS = frozenset({"general-manager", "decision-maker"})
HEAT_LABELS = {"hot": "ساخن", "warm": "دافئ", "cold": "بارد"}

# 9 pain categories (5.5), from the page's own gaps + testimonials. Keywords are matched on
# normalised Arabic (see _norm) and lower-cased English.
PAINS: dict[str, tuple[str, tuple[str, ...]]] = {
    "price_discount": ("الخصم أداة الإغلاق الوحيدة", ("سعر", "اسعار", "خصم", "خصومات", "غالي", "اعتراض", "هامش", "discount", "price")),
    "followup": ("العميل لا يعود بعد «خلني أفكر»", ("متابعه", "يتابع", "يختفي", "لا يرد", "ما يرد", "افكر", "follow")),
    "no_method": ("كل موظف يبيع بطريقته", ("منهجيه", "اسلوب", "توحيد", "عمليه البيع", "طريقته", "process", "method")),
    "onboarding": ("تأهيل موظف المبيعات الجديد", ("جديد", "جدد", "تاهيل", "تعيين", "onboarding")),
    "cs_knowledge": ("الفريق يبحث عن الإجابة", ("معرفه المنتج", "المنتج", "اجابه", "وقت المكالمه", "knowledge")),
    "cs_standards": ("كل موظف خدمة يرد بأسلوبه", ("جوده الخدمه", "تجربه العميل", "معايير", "خدمه العملاء", "service")),
    "complaints": ("الشكوى تُغلق ثم تعود", ("شكاوي", "شكوي", "شكاوى", "تكرار", "رضا", "complaint")),
    "turnover": ("دوران الموظفين", ("دوران", "استقاله", "تسرب", "يغادر", "turnover")),
    "leadership": ("القيادة وتحفيز الفريق", ("قياده", "تحفيز", "مشرف", "اداره الفريق", "leader", "motivat")),
}

PERSONAL_EMAIL_DOMAINS = frozenset(
    {
        "gmail.com", "googlemail.com", "hotmail.com", "hotmail.co.uk", "outlook.com", "outlook.sa",
        "live.com", "msn.com", "yahoo.com", "yahoo.co.uk", "ymail.com", "icloud.com", "me.com",
        "mac.com", "aol.com", "proton.me", "protonmail.com", "gmx.com", "mail.com", "yandex.com",
    }
)

SEARCH_HOSTS = ("google.", "bing.", "yahoo.", "duckduckgo.", "yandex.", "baidu.", "ecosia.", "search.brave.")
SOCIAL_HOSTS = (
    "facebook.", "fb.", "instagram.", "t.co", "twitter.", "x.com", "linkedin.", "lnkd.in", "tiktok.",
    "snapchat.", "youtube.", "youtu.be", "whatsapp.", "wa.me", "threads.net", "reddit.",
)
OWN_HOSTS = ("emasteryacademy.com",)
PAID_MEDIUMS = frozenset({"cpc", "ppc", "paid", "paid_social", "paidsocial", "paid-social", "cpm", "display", "ads", "ad"})
ORGANIC_SOCIAL_MEDIUMS = frozenset({"social", "organic_social", "social_organic", "post", "bio"})
BEHAVIOR_RE = re.compile(r"^[a-z0-9_]{2,40}$")

# Channel -> label for the rep's brief.
CHANNEL_LABELS = {
    "meta_ads": "إعلانات Meta",
    "google_ads": "Google Ads",
    "tiktok_ads": "إعلانات TikTok",
    "snap_ads": "إعلانات Snapchat",
    "linkedin_ads": "إعلانات LinkedIn",
    "x_ads": "إعلانات X",
    "bing_ads": "Microsoft Ads",
    "paid_other": "إعلان مدفوع (أخرى)",
    "social": "شبكات اجتماعية (مجاني)",
    "organic": "بحث عضوي",
    "email": "بريد",
    "whatsapp": "واتساب",
    "sms": "رسائل SMS",
    "website": "موقع ماستري الرئيسي",
    "referral": "إحالة من موقع آخر",
    "campaign": "حملة (UTM)",
    "direct": "مباشر",
    "unknown": "غير معروف (أُنشئ في Bitrix)",
}


# --------------------------------------------------------------------------- helpers


def _norm(text: str | None) -> str:
    value = str(text or "").lower()
    value = re.sub(r"[ً-ٰٟـ]", "", value)  # diacritics + tatweel
    value = re.sub("[أإآ]", "ا", value).replace("ة", "ه").replace("ى", "ي")
    return " ".join(value.split())


def _match(options: dict[str, Any], value: Any, label_of=lambda item: item[0]) -> str | None:
    """Option value from either its value or its label (the payload carries labels)."""
    text = " ".join(str(value or "").split())
    if not text:
        return None
    if text in options:
        return text
    for key, item in options.items():
        if label_of(item) == text:
            return key
    return None


def payload_of(row: dict[str, Any] | None) -> dict[str, Any]:
    raw = (row or {}).get("payload_json")
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _attr(payload: dict[str, Any], row: dict[str, Any], key: str) -> str:
    attribution = payload.get("attribution") if isinstance(payload.get("attribution"), dict) else {}
    return str(attribution.get(key) or row.get(key) or "").strip()


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def classify_channel(attribution: dict[str, Any] | None) -> str:
    """Section 5.6 (F): utm_* + click ids + referrer -> one channel code."""
    a = {k: str(v or "").strip() for k, v in (attribution or {}).items()}
    source, medium = a.get("utm_source", "").lower(), a.get("utm_medium", "").lower()
    paid = medium in PAID_MEDIUMS or "paid" in medium or medium.startswith("cp")
    organic_social = medium in ORGANIC_SOCIAL_MEDIUMS

    def is_(*names: str) -> bool:
        return any(name in source for name in names)

    if a.get("gclid") or a.get("gbraid") or a.get("wbraid") or (is_("google", "youtube") and paid):
        return "google_ads"
    if is_("facebook", "instagram", "meta") or source in ("fb", "ig") or (a.get("fbclid") and not source):
        return "social" if organic_social else "meta_ads"
    if a.get("ttclid") or is_("tiktok"):
        return "social" if organic_social else "tiktok_ads"
    if a.get("sccid") or is_("snapchat", "snap"):
        return "social" if organic_social else "snap_ads"
    if a.get("li_fat_id") or is_("linkedin"):
        return "linkedin_ads" if paid or a.get("li_fat_id") else "social"
    if is_("twitter", "x.com") or source == "x":
        return "x_ads" if paid else "social"
    if a.get("msclkid") or (is_("bing", "microsoft") and paid):
        return "bing_ads"
    if medium == "email" or is_("newsletter", "activecampaign", "mailchimp", "sendpulse"):
        return "email"
    if "whatsapp" in medium or is_("whatsapp"):
        return "whatsapp"
    if medium == "sms" or is_("sms"):
        return "sms"
    if is_("emasteryacademy", "mastery_main") or medium == "website":
        return "website"
    if source or medium:
        if paid:
            return "paid_other"
        if organic_social:
            return "social"
        if medium == "organic" or is_("google", "bing"):
            return "organic"
        return "campaign"
    host = _host(a.get("referrer", ""))
    if not host:
        return "direct"
    if any(host == own or host.endswith("." + own) for own in OWN_HOSTS):
        return "website"
    if any(marker in host for marker in SEARCH_HOSTS):
        return "organic"
    if any(marker in host for marker in SOCIAL_HOSTS):
        return "social"
    return "referral"


def classify_pains(challenge: str | None) -> list[str]:
    text = _norm(challenge)
    if not text:
        return []
    return [key for key, (_, words) in PAINS.items() if any(_norm(word) in text for word in words)]


def email_type(email: str | None) -> str | None:
    domain = str(email or "").rsplit("@", 1)[-1].strip().lower()
    if "@" not in str(email or "") or not domain:
        return None
    return "personal" if domain in PERSONAL_EMAIL_DOMAINS else "work"


def clean_behavior(values: Any) -> list[str]:
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for value in values:
        code = str(value or "").strip().lower()
        if BEHAVIOR_RE.match(code) and code not in out:
            out.append(code)
    return out[:30]


def with_utm(url: str | None, *, source: str, medium: str, campaign: str | None, content: str | None = None) -> str | None:
    """Adds UTM tags to our own landing links (emasteryacademy.com and the Pages domain);
    other URLs and links that already carry utm_source are returned unchanged."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    host = (parts.hostname or "").lower()
    ours = any(host == own or host.endswith("." + own) for own in OWN_HOSTS) or host.endswith(".pages.dev")
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    if not ours or "utm_source" in query:
        return url
    query.update({"utm_source": source, "utm_medium": medium})
    if campaign:
        query["utm_campaign"] = campaign
    if content:
        query["utm_content"] = content
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


# --------------------------------------------------------------------------- the segment


@dataclass(frozen=True)
class LeadSegment:
    heat: str | None = None  # hot | warm | cold
    timeline: str | None = None  # month | 3-months | exploring
    plan: str | None = None  # start | growth | lead
    role: str | None = None  # general-manager | sales-manager | hr | decision-maker
    decision_partner: str | None = None
    sector: str | None = None  # tag code (real_estate ...) or "other"
    sector_label: str | None = None
    pains: tuple[str, ...] = ()
    challenge: str | None = None
    channel: str = "direct"
    last_channel: str | None = None
    country_code: str | None = None
    email_kind: str | None = None  # work | personal
    invite_email: str | None = None
    behavior: tuple[str, ...] = ()
    utm: dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------ derived

    @property
    def geo(self) -> str | None:
        code = (self.country_code or "").strip().upper()
        if not code:
            return None
        return "sa" if code == "SA" else "gcc" if code in GCC else "other"

    @property
    def decider(self) -> bool:
        return self.role in DECIDERS

    @property
    def committee_missing(self) -> bool:
        """S11: neither the person booking nor the partner they named is a decision maker."""
        if self.role is None or self.decider or self.invite_email:
            return False
        return self.decision_partner not in DECIDERS

    @property
    def mql(self) -> bool:
        """Section 3: «خلال شهر» and a decision maker qualifies at intake (score >= threshold
        is the other way in, scored in ActiveCampaign)."""
        return self.heat == "hot" and self.decider

    @property
    def segments(self) -> list[str]:
        out: list[str] = []
        if self.heat == "hot":
            out.append("S01" if self.decider else "S02")
        elif self.heat == "warm":
            out.append("S03")
        elif self.heat == "cold":
            out.append("S04")
        if self.plan == "lead":
            out.append("S05")
        if self.plan == "growth" and (self.role == "hr" or "faq_qiwa" in self.behavior):
            out.append("S06")
        if self.plan == "start":
            out.append("S07")
        if self.committee_missing:
            out.append("S11")
        if self.geo and self.geo != "sa":
            out.append("S12")
        if self.email_kind == "personal":
            out.append("S13")
        return out

    def tags(self) -> list[str]:
        tags = ["stage:lead"]
        if self.mql:
            tags.append("stage:mql")
        if self.timeline:
            tags.append(TIMELINES[self.timeline][2])
        if self.plan:
            tags.append(PLANS[self.plan][1])
        if self.role:
            tags.append(ROLES[self.role][1])
        if self.sector:
            tags.append(f"sector:{self.sector}")
        tags += [f"pain:{p}" for p in self.pains]
        tags += self.channel_tags()
        if self.geo:
            tags.append(f"geo:{self.geo}")
        if self.email_kind == "personal":
            tags.append("email:personal")
        if self.committee_missing:
            tags.append("committee:missing_dm")
        if self.invite_email:
            tags.append("committee:invited_dm")
        tags += [f"beh:{b}" for b in self.behavior]
        return tags

    def channel_tags(self) -> list[str]:
        return [] if self.channel == "unknown" else [f"src:{self.channel}"]

    def fields(self) -> dict[str, str]:
        """ActiveCampaign contact fields (perstag -> text); empty values left out."""
        values = {
            "B2B_HEAT": self.heat,
            "B2B_TIMELINE": TIMELINES[self.timeline][0] if self.timeline else None,
            "B2B_PLAN": self.plan,
            "B2B_ROLE": ROLES[self.role][0] if self.role else None,
            "B2B_DECISION_PARTNER": DECISION_PARTNERS.get(self.decision_partner or ""),
            "B2B_SECTOR": self.sector_label,
            "B2B_PAIN": ",".join(self.pains),
            "B2B_CHALLENGE": self.challenge,
            "B2B_CHANNEL": None if self.channel == "unknown" else self.channel,
            "B2B_LAST_CHANNEL": self.last_channel,
            "B2B_UTM_SOURCE": self.utm.get("utm_source"),
            "B2B_UTM_MEDIUM": self.utm.get("utm_medium"),
            "B2B_UTM_CAMPAIGN": self.utm.get("utm_campaign"),
            "B2B_EMAIL_TYPE": self.email_kind,
            "B2B_SEGMENT": ",".join(self.segments),
        }
        return {k: str(v)[: 1000 if k == "B2B_CHALLENGE" else 255] for k, v in values.items() if v}

    # ------------------------------------------------------------ sales side

    @property
    def first_contact_hours(self) -> float:
        """Business hours the rep has for the first call (A02 / 5.1). The cold lead still booked
        a consultation, so it keeps a call task, only with more room."""
        if self.heat == "hot":
            return 1 if self.decider else 2
        if self.heat == "warm":
            return 16  # two business days
        if self.heat == "cold":
            return 24
        return 2

    @property
    def hot_escalation_hours(self) -> float | None:
        """A02 step 2: a hot lead still untouched after 4 business hours goes to the manager."""
        return 4 if self.heat == "hot" else None

    def brief(self) -> list[tuple[str, str]]:
        """(label, value) rows for the rep: Bitrix comment and the internal email."""
        rows: list[tuple[str, str]] = []
        if self.segments:
            rows.append(("الشريحة", " · ".join(self.segments)))
        if self.heat:
            rows.append(("الحرارة", f"{HEAT_LABELS[self.heat]} ({TIMELINES[self.timeline][0]})" if self.timeline else HEAT_LABELS[self.heat]))
        if self.plan:
            rows.append(("الباقة", PLANS[self.plan][0]))
        if self.role:
            rows.append(("المسمى", ROLES[self.role][0]))
        if self.decision_partner:
            rows.append(("شريك القرار", DECISION_PARTNERS.get(self.decision_partner, self.decision_partner)))
        if self.invite_email:
            rows.append(("دعا صاحب القرار", self.invite_email))
        if self.sector_label:
            rows.append(("القطاع", self.sector_label))
        if self.challenge:
            rows.append(("التحدي", self.challenge[:300]))
        if self.pains:
            rows.append(("فئة الألم", "، ".join(PAINS[p][0] for p in self.pains)))
        channel = CHANNEL_LABELS.get(self.channel, self.channel)
        campaign = self.utm.get("utm_campaign")
        rows.append(("القناة", f"{channel} — {campaign}" if campaign else channel))
        if self.last_channel and self.last_channel != self.channel:
            rows.append(("آخر قناة قبل الحجز", CHANNEL_LABELS.get(self.last_channel, self.last_channel)))
        if self.email_kind == "personal":
            rows.append(("تنبيه", "بريد شخصي: تحقّق من الشركة قبل الجلسة (S13)"))
        if self.geo and self.geo != "sa":
            rows.append(("تنبيه", "خارج السعودية (S12)"))
        if self.committee_missing:
            rows.append(("تنبيه", "صاحب القرار غير مشارك: اطلب دعوته للجلسة (S11)"))
        if self.behavior:
            rows.append(("سلوك على الصفحة", ", ".join(self.behavior)))
        return rows

    def brief_text(self) -> str:
        return "🧭 ملخص التقسيم (Segmentation)\n" + "\n".join(f"• {k}: {v}" for k, v in self.brief())

    def bitrix_values(self) -> dict[str, str]:
        """Plain values for optional Bitrix lead fields (CRM_LEAD_SEGMENT_FIELDS maps key -> UF)."""
        return {
            "heat": self.heat or "",
            "timeline": TIMELINES[self.timeline][0] if self.timeline else "",
            "plan": PLANS[self.plan][0] if self.plan else "",
            "role": ROLES[self.role][0] if self.role else "",
            "decision_partner": DECISION_PARTNERS.get(self.decision_partner or "", ""),
            "sector": self.sector_label or "",
            "pain": ",".join(self.pains),
            "challenge": self.challenge or "",
            "channel": self.channel,
            "segment": ",".join(self.segments),
            "invite_email": self.invite_email or "",
        }


def lead_segment(row: dict[str, Any] | None) -> LeadSegment:
    """The segment of one ``crm.leads`` row (its ``payload_json`` holds the booking answers)."""
    row = row or {}
    payload = payload_of(row)
    timeline = _match(TIMELINES, payload.get("startTimeline"))
    plan = _match(PLANS, payload.get("plan"))
    if plan is None and payload:
        # Pages built before the package field: infer it from the team size.
        size = row.get("sales_employees") or payload.get("salesEmployees")
        try:
            n = int(size)
        except (TypeError, ValueError):
            n = 0
        plan = "lead" if n >= 100 else "growth" if n >= 50 else "start" if n >= 10 else None
    role = _match(ROLES, payload.get("jobTitle"))
    partner = _match(DECISION_PARTNERS, payload.get("decisionPartner"), label_of=lambda label: label)
    sector_raw = " ".join(str(payload.get("sector") or "").split())
    sector_key = _match(SECTORS, sector_raw)
    sector = SECTORS[sector_key][1] if sector_key else ("other" if sector_raw else None)
    sector_label = SECTORS[sector_key][0] if sector_key else (sector_raw[:120] or None)
    challenge = " ".join(str(payload.get("challenge") or "").split())[:1000] or None
    attribution = payload.get("attribution") if isinstance(payload.get("attribution"), dict) else {}
    merged = {
        **{k: row.get(k) for k in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term", "gclid", "fbclid", "referrer")},
        **attribution,
    }
    last = payload.get("lastTouch") if isinstance(payload.get("lastTouch"), dict) else None
    invite = str(payload.get("inviteEmail") or "").strip()
    # No booking payload and no stored attribution (a lead born in Bitrix): the channel is unknown.
    known = bool(payload) or any(merged.get(k) for k in ("utm_source", "utm_medium", "gclid", "fbclid", "referrer"))
    return LeadSegment(
        heat=TIMELINES[timeline][1] if timeline else None,
        timeline=timeline,
        plan=plan,
        role=role,
        decision_partner=partner,
        sector=sector,
        sector_label=sector_label,
        pains=tuple(classify_pains(challenge)),
        challenge=challenge,
        channel=classify_channel(merged) if known else "unknown",
        last_channel=classify_channel(last) if last else None,
        country_code=(row.get("country_code") or payload.get("country") or "").strip() or None,
        email_kind=email_type(row.get("email") or payload.get("email")),
        invite_email=invite if "@" in invite and invite.lower() != str(row.get("email") or "").lower() else None,
        behavior=tuple(clean_behavior(payload.get("behavior"))),
        utm={k: str(v)[:200] for k, v in merged.items() if k.startswith("utm_") and v},
    )


def visitor_segment(payload: dict[str, Any]) -> LeadSegment:
    """A known visitor (hero email, no booking yet): channel, email type and behaviour only."""
    attribution = payload.get("attribution") if isinstance(payload.get("attribution"), dict) else {}
    last = payload.get("lastTouch") if isinstance(payload.get("lastTouch"), dict) else None
    return LeadSegment(
        channel=classify_channel(attribution),
        last_channel=classify_channel(last) if last else None,
        email_kind=email_type(payload.get("email")),
        behavior=tuple(clean_behavior(payload.get("behavior"))),
        utm={k: str(v)[:200] for k, v in attribution.items() if k.startswith("utm_") and v},
    )
