"""Email studio documents: the editable form of every Sales Academy email.

A document is JSON the operations dashboard edits and this backend renders with the Sales Academy
template (``b2b_sales_academy_email.html.j2``)::

    {"schema_version": 1,
     "meta": {"subject", "preheader"?, "eyebrow"?, "heading"?, "subheading"?, "hero"?},
     "theme": {"accent"?: "#rrggbb", "header"?: "logo" | "none"},
     "blocks": [{"type": "text", "lines": [...], "tone": "body"}, ...]}

Text may carry merge tags (``{name}``, ``{company}``, ``{reply_url}``, ``{links.articles}``,
``{webinar.title}``…), filled from the send context. Blocks may say ``"when": "<tag>"`` (kept only
when the tag has a value) or ``"unless": "<tag>"``. Pure: no I/O, no infrastructure imports.

Same rules in b2b_backend (``messaging``); keep them in step.
"""

from __future__ import annotations

import re
from typing import Any

from app.core.booking_links import BLOCKED_MESSAGE, contains_booking_link

SCHEMA_VERSION = 1
MAX_BLOCKS = 60
MAX_ITEMS = 30
MAX_TEXT = 2000
MAX_SHORT = 300

TAG_RE = re.compile(r"\{([a-z][a-z0-9_]*(?:\.[a-z0-9_]+)?)\}")
HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
SLOT_RE = re.compile(r"^[a-z0-9_]{1,40}$")
KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,79}$")

# Values used when a tag is empty; every other empty tag renders as nothing.
FALLBACKS: dict[str, str] = {
    "company": "شركتكم",
    "rep_name": "خبير المبيعات",
    "webinar.title": "ويبنار أكاديمية المبيعات",
    "webinar.link_label": "سجلوا مقعدكم",
}

# The merge tags the studio offers, with a sample used by previews. ``links.*``, ``extra.*`` and
# ``webinar.*`` take any key.
VARIABLES: dict[str, dict[str, str]] = {
    "name": {"label": "الاسم الأول", "sample": "أحمد"},
    "company": {"label": "الشركة", "sample": "شركة النخبة للتجارة"},
    "contact_name": {"label": "اسم جهة الاتصال", "sample": "أحمد العتيبي"},
    "rep_name": {"label": "خبير المبيعات", "sample": "سارة القحطاني"},
    "rep_email": {"label": "بريد الخبير", "sample": "sara@example.com"},
    "rep_phone": {"label": "هاتف الخبير", "sample": "+966500000000"},
    "meeting_at": {"label": "الموعد كاملًا", "sample": "2026-12-10 11:00"},
    "meeting_date": {"label": "تاريخ الموعد", "sample": "الخميس 10 ديسمبر 2026"},
    "meeting_time": {"label": "وقت الموعد", "sample": "11:00 ص"},
    "meeting_when": {"label": "التاريخ والوقت", "sample": "الخميس 10 ديسمبر 2026 الساعة 11:00 ص"},
    "meeting_link": {"label": "رابط الاجتماع", "sample": "https://meet.google.com/abc-defg-hij"},
    "calendar_url": {"label": "رابط التقويم", "sample": "https://calendar.google.com/calendar/render"},
    "reply_url": {"label": "الرد بالوقت المناسب", "sample": "mailto:sara@example.com?subject=meeting"},
    "proposal_url": {"label": "رابط العرض", "sample": "https://business.sales.emasteryacademy.com/offer/x"},
    "offer_url": {"label": "صفحة العرض", "sample": "https://business.sales.emasteryacademy.com/offer/x"},
    "onboarding_url": {"label": "صفحة الانضمام", "sample": "https://business.sales.emasteryacademy.com/start/x"},
    "invited_by": {"label": "دعاه", "sample": "محمد"},
    "employees_band": {"label": "حجم الشركة", "sample": "50-200"},
    "sales_employees": {"label": "عدد فريق المبيعات", "sample": "12"},
    "country": {"label": "الدولة", "sample": "SA"},
    "phone": {"label": "هاتف العميل", "sample": "+966511111111"},
    "email": {"label": "بريد العميل", "sample": "client@example.com"},
    "crm_url": {"label": "رابط Bitrix", "sample": "https://example.bitrix24.com/crm/lead/details/1/"},
    "source": {"label": "مصدر العميل", "sample": "booking_form"},
    "utm_campaign": {"label": "الحملة", "sample": "sales-academy"},
    "unsubscribe_url": {"label": "رابط إلغاء الاشتراك", "sample": "https://example.com/unsubscribe"},
}
OPEN_PREFIXES = ("links", "extra", "webinar")

TONES = ("body", "muted")
BUTTON_STYLES = ("coral", "black")
BAR_TONES = ("ink", "accent", "soft")
HEADERS = ("logo", "none")


class DocumentError(ValueError):
    """The document breaks a rule; ``errors`` lists every problem with its path."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors[:5]))
        self.errors = errors


# --------------------------------------------------------------------------- merge tags


def tags_in(text: str) -> list[str]:
    return TAG_RE.findall(text or "")


def known_tag(tag: str) -> bool:
    if tag in VARIABLES:
        return True
    head, _, rest = tag.partition(".")
    return head in OPEN_PREFIXES and bool(rest)


def is_url_tag(tag: str) -> bool:
    return tag.endswith("_url") or tag.endswith("_link") or tag.startswith("links.") or tag in ("meeting_link",)


def lookup(values: dict[str, Any], tag: str) -> Any:
    head, _, rest = tag.partition(".")
    if rest:
        group = values.get(head)
        return group.get(rest) if isinstance(group, dict) else None
    return values.get(tag)


def has_value(values: dict[str, Any], tag: str) -> bool:
    value = lookup(values, tag)
    return value not in (None, "", [], {})


def fill(text: str, values: dict[str, Any]) -> str:
    """Replace every ``{tag}``; empty tags take their fallback or render as nothing."""

    def sub(match: re.Match[str]) -> str:
        tag = match.group(1)
        value = lookup(values, tag)
        if value in (None, "", [], {}):
            return FALLBACKS.get(tag, "")
        if isinstance(value, list):
            return "، ".join(str(v) for v in value)
        return str(value)

    return TAG_RE.sub(sub, text or "")


def expand(lines: list[str], values: dict[str, Any]) -> list[str]:
    """Fill lines; a line that is exactly one tag holding a list becomes one line per item."""
    out: list[str] = []
    for line in lines:
        match = TAG_RE.fullmatch(line.strip())
        if match and isinstance(lookup(values, match.group(1)), list):
            out.extend(str(item) for item in lookup(values, match.group(1)) if str(item).strip())
            continue
        if missing_url(line, values):
            continue
        filled = fill(line, values)
        if filled.strip():
            out.append(filled)
    return out


def missing_url(text: str, values: dict[str, Any]) -> bool:
    """True when ``text`` refers to a link tag that has no value (the line or item is dropped)."""
    return any(is_url_tag(tag) and not has_value(values, tag) for tag in tags_in(text))


# --------------------------------------------------------------------------- validation


class _Checker:
    def __init__(self) -> None:
        self.errors: list[str] = []

    def fail(self, path: str, message: str) -> None:
        self.errors.append(f"{path}: {message}")

    def text(self, path: str, value: Any, *, required: bool = True, limit: int = MAX_SHORT) -> str | None:
        if value is None or value == "":
            if required:
                self.fail(path, "required")
            return None
        if not isinstance(value, (str, int, float)):
            self.fail(path, "must be text")
            return None
        value = str(value)
        if len(value) > limit:
            self.fail(path, f"longer than {limit} characters")
        if contains_booking_link(value):
            self.fail(path, BLOCKED_MESSAGE)
        for tag in tags_in(value):
            if not known_tag(tag):
                self.fail(path, f"unknown merge tag {{{tag}}}")
        return value

    def url(self, path: str, value: Any, *, required: bool = True) -> str | None:
        value = self.text(path, value, required=required, limit=1000)
        if value is None:
            return None
        if value.startswith("https://") or value.startswith("mailto:"):
            return value
        if TAG_RE.match(value) and value.startswith("{"):
            return value  # a link tag, maybe followed by a path or query
        self.fail(path, "must start with https:// or a link tag such as {reply_url}")
        return value

    def lines(self, path: str, value: Any, *, required: bool = True) -> list[str]:
        if not isinstance(value, list):
            if required:
                self.fail(path, "must be a list")
            return []
        if len(value) > MAX_ITEMS:
            self.fail(path, f"more than {MAX_ITEMS} items")
        out = []
        for i, line in enumerate(value[:MAX_ITEMS]):
            text = self.text(f"{path}[{i}]", line, limit=MAX_TEXT)
            if text is not None:
                out.append(text)
        if required and not out:
            self.fail(path, "needs at least one item")
        return out

    def pairs(self, path: str, value: Any, *, second_url: bool = False) -> list[list[str]]:
        if not isinstance(value, list) or not value:
            self.fail(path, "needs at least one item")
            return []
        out = []
        for i, item in enumerate(value[:MAX_ITEMS]):
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                self.fail(f"{path}[{i}]", "must be a [label, value] pair")
                continue
            first = self.text(f"{path}[{i}][0]", item[0])
            second = self.url(f"{path}[{i}][1]", item[1]) if second_url else self.text(f"{path}[{i}][1]", item[1], required=False)
            out.append([first or "", second or ""])
        return out

    def choice(self, path: str, value: Any, options: tuple[str, ...], default: str) -> str:
        if value in (None, ""):
            return default
        if value not in options:
            self.fail(path, f"must be one of {', '.join(options)}")
            return default
        return str(value)


def _block(c: _Checker, path: str, raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        c.fail(path, "must be an object")
        return None
    kind = raw.get("type")
    out: dict[str, Any] = {"type": kind}
    for cond in ("when", "unless"):
        if raw.get(cond):
            tag = str(raw[cond]).strip("{}")
            if not known_tag(tag):
                c.fail(f"{path}.{cond}", f"unknown merge tag {tag}")
            out[cond] = tag
    if kind == "salutation":
        if raw.get("name"):
            out["name"] = c.text(f"{path}.name", raw["name"])
    elif kind == "text":
        out["lines"] = c.lines(f"{path}.lines", raw.get("lines"))
        out["tone"] = c.choice(f"{path}.tone", raw.get("tone"), TONES, "body")
    elif kind == "button":
        out["label"] = c.text(f"{path}.label", raw.get("label"), limit=80)
        out["url"] = c.url(f"{path}.url", raw.get("url"))
        out["style"] = c.choice(f"{path}.style", raw.get("style"), BUTTON_STYLES, "coral")
    elif kind == "signature":
        out["lines"] = c.lines(f"{path}.lines", raw.get("lines"))
    elif kind == "rule":
        pass
    elif kind == "progress":
        out["steps"] = c.lines(f"{path}.steps", raw.get("steps"))
        active = raw.get("active", 1)
        if not isinstance(active, int) or active < 1 or active > max(1, len(out["steps"])):
            c.fail(f"{path}.active", "must point at one of the steps (1-based)")
            active = 1
        out["active"] = active
    elif kind == "meeting_card":
        out["chip"] = c.text(f"{path}.chip", raw.get("chip"), required=False) or ""
        out["date"] = c.text(f"{path}.date", raw.get("date")) or ""
        out["time"] = c.text(f"{path}.time", raw.get("time"), required=False) or ""
        out["duration"] = c.text(f"{path}.duration", raw.get("duration"), required=False) or ""
        out["expert"] = c.text(f"{path}.expert", raw.get("expert"), required=False)
        out["join_url"] = c.url(f"{path}.join_url", raw.get("join_url"), required=False)
    elif kind == "links":
        out["items"] = c.pairs(f"{path}.items", raw.get("items"), second_url=True)
    elif kind == "numbered":
        out["title"] = c.text(f"{path}.title", raw.get("title"), required=False)
        out["items"] = c.lines(f"{path}.items", raw.get("items"))
    elif kind in ("icon_list", "dark_steps"):
        out["title"] = c.text(f"{path}.title", raw.get("title"), required=False)
        items = raw.get("items")
        if not isinstance(items, list) or not items:
            c.fail(f"{path}.items", "needs at least one item")
            items = []
        norm = []
        for i, item in enumerate(items[:MAX_ITEMS]):
            text, icon = (item[0], item[1] if len(item) > 1 else "") if isinstance(item, (list, tuple)) and item else (item, "")
            norm.append([c.text(f"{path}.items[{i}]", text, limit=MAX_TEXT) or "", str(icon or "")[:40]])
        out["items"] = norm
    elif kind == "timeline":
        for field in ("now_label", "now_text", "next_label", "next_text"):
            out[field] = c.text(f"{path}.{field}", raw.get(field)) or ""
        out["next_note"] = c.text(f"{path}.next_note", raw.get("next_note"), required=False)
    elif kind == "quote":
        out["text"] = c.text(f"{path}.text", raw.get("text"), limit=MAX_TEXT) or ""
        out["highlight"] = c.text(f"{path}.highlight", raw.get("highlight"), required=False) or ""
    elif kind in ("meta", "info"):
        out["items"] = c.pairs(f"{path}.items", raw.get("items"))
    elif kind == "bar_chart":
        out["title"] = c.text(f"{path}.title", raw.get("title"), required=False)
        out["subtitle"] = c.text(f"{path}.subtitle", raw.get("subtitle"), required=False)
        out["note"] = c.text(f"{path}.note", raw.get("note"), required=False)
        items = raw.get("items") if isinstance(raw.get("items"), list) else []
        if not items:
            c.fail(f"{path}.items", "needs at least one item")
        out["items"] = []
        for i, item in enumerate(items[:MAX_ITEMS]):
            if not isinstance(item, dict):
                c.fail(f"{path}.items[{i}]", "must be an object")
                continue
            pct = item.get("pct", 0)
            if not isinstance(pct, (int, float)) or pct < 0 or pct > 100:
                c.fail(f"{path}.items[{i}].pct", "must be 0-100")
                pct = 0
            out["items"].append({
                "label": c.text(f"{path}.items[{i}].label", item.get("label")) or "",
                "display": c.text(f"{path}.items[{i}].display", item.get("display")) or "",
                "pct": pct,
                "tone": c.choice(f"{path}.items[{i}].tone", item.get("tone"), BAR_TONES, "soft"),
            })
    elif kind == "offer_chart":
        pass  # the company's own quote (extra.offer_quote), drawn at send time; dropped without one
    elif kind == "video":
        slot = raw.get("slot")
        if slot is not None and not SLOT_RE.match(str(slot)):
            c.fail(f"{path}.slot", "must be a CRM_VIDEO_LINKS slot name")
        url = raw.get("url")
        if not slot and not url:
            c.fail(path, "needs a video slot or a YouTube URL")
        if slot:
            out["slot"] = str(slot)
        if url:
            out["url"] = c.url(f"{path}.url", url)
        out["label"] = c.text(f"{path}.label", raw.get("label"), required=False, limit=80) or "شاهدوا الفيديو"
    elif kind == "image":
        out["src"] = c.url(f"{path}.src", raw.get("src"))
        out["alt"] = c.text(f"{path}.alt", raw.get("alt"), required=False) or ""
        out["href"] = c.url(f"{path}.href", raw.get("href"), required=False)
        width = raw.get("width", 512)
        if not isinstance(width, int) or width < 40 or width > 512:
            c.fail(f"{path}.width", "must be 40-512 pixels")
            width = 512
        out["width"] = width
    else:
        c.fail(f"{path}.type", f"unknown block type {kind!r}")
        return None
    return out


BLOCK_TYPES = (
    "salutation", "text", "button", "signature", "rule", "progress", "meeting_card", "links", "numbered",
    "icon_list", "dark_steps", "timeline", "quote", "meta", "info", "bar_chart", "offer_chart", "video", "image",
)


def validate_document(raw: Any) -> dict[str, Any]:
    """Whitelist every field and return the normalized document, or raise ``DocumentError``."""
    c = _Checker()
    if not isinstance(raw, dict):
        raise DocumentError(["document: must be an object"])
    version = raw.get("schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        c.fail("schema_version", f"must be {SCHEMA_VERSION}")
    meta_raw = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    meta: dict[str, Any] = {"subject": c.text("meta.subject", meta_raw.get("subject"), limit=200)}
    for field in ("preheader", "eyebrow", "heading", "subheading"):
        value = c.text(f"meta.{field}", meta_raw.get(field), required=False, limit=200)
        if value:
            meta[field] = value
    hero = meta_raw.get("hero")
    if hero:
        if not isinstance(hero, dict):
            c.fail("meta.hero", "must be an object")
        else:
            meta["hero"] = {
                "chip": c.text("meta.hero.chip", hero.get("chip"), required=False) or "",
                "title": c.text("meta.hero.title", hero.get("title")) or "",
                "lines": c.lines("meta.hero.lines", hero.get("lines") or [], required=False),
            }
    theme_raw = raw.get("theme") if isinstance(raw.get("theme"), dict) else {}
    theme: dict[str, Any] = {}
    if theme_raw.get("accent"):
        if not HEX_RE.match(str(theme_raw["accent"])):
            c.fail("theme.accent", "must be a #rrggbb colour")
        else:
            theme["accent"] = str(theme_raw["accent"]).lower()
    theme["header"] = c.choice("theme.header", theme_raw.get("header"), HEADERS, "logo")
    blocks_raw = raw.get("blocks")
    if not isinstance(blocks_raw, list) or not blocks_raw:
        c.fail("blocks", "needs at least one block")
        blocks_raw = []
    if len(blocks_raw) > MAX_BLOCKS:
        c.fail("blocks", f"more than {MAX_BLOCKS} blocks")
    blocks = [b for i, raw_block in enumerate(blocks_raw[:MAX_BLOCKS]) if (b := _block(c, f"blocks[{i}]", raw_block))]
    if c.errors:
        raise DocumentError(c.errors)
    return {"schema_version": SCHEMA_VERSION, "meta": meta, "theme": theme, "blocks": blocks}


# --------------------------------------------------------------------------- resolving


def resolve_blocks(doc: dict[str, Any], values: dict[str, Any]) -> list[dict[str, Any]]:
    """Fill merge tags, apply ``when``/``unless`` and drop links whose tag is empty.

    ``video`` and ``offer_chart`` are left for the renderer (they need the send context)."""
    out: list[dict[str, Any]] = []
    for block in doc.get("blocks") or []:
        if block.get("when") and not has_value(values, block["when"]):
            continue
        if block.get("unless") and has_value(values, block["unless"]):
            continue
        b = {k: v for k, v in block.items() if k not in ("when", "unless")}
        kind = b["type"]
        if kind in ("text", "signature"):
            b["lines"] = expand(b["lines"], values)
            if not b["lines"]:
                continue
        elif kind == "button":
            if missing_url(b["url"], values):
                continue
            b = {**b, "label": fill(b["label"], values), "url": fill(b["url"], values)}
        elif kind == "links":
            b["items"] = [(fill(label, values), fill(url, values)) for label, url in b["items"] if not missing_url(url, values)]
            if not b["items"]:
                continue
        elif kind == "salutation":
            b["name"] = fill(b.get("name") or "{name}", values)
        elif kind == "numbered":
            b["title"] = fill(b["title"], values) if b.get("title") else None
            b["items"] = expand(b["items"], values)
            if not b["items"]:
                continue
        elif kind in ("icon_list", "dark_steps"):
            b["title"] = fill(b["title"], values) if b.get("title") else None
            b["items"] = [(fill(text, values), icon) for text, icon in b["items"]]
        elif kind in ("meta", "info"):
            b["items"] = [(fill(label, values), fill(value, values)) for label, value in b["items"]]
        elif kind == "progress":
            b["steps"] = [fill(step, values) for step in b["steps"]]
        elif kind == "meeting_card":
            for field in ("chip", "date", "time", "duration", "expert"):
                if b.get(field):
                    b[field] = fill(b[field], values)
            b["date"] = b["date"] or "—"
            b["join_url"] = fill(b["join_url"], values) if b.get("join_url") and not missing_url(b["join_url"], values) else None
        elif kind in ("timeline", "quote", "bar_chart"):
            for field, value in list(b.items()):
                if isinstance(value, str) and field != "type":
                    b[field] = fill(value, values)
            if kind == "bar_chart":
                b["items"] = [{**i, "label": fill(i["label"], values), "display": fill(i["display"], values)} for i in b["items"]]
        elif kind == "image":
            b["src"] = fill(b["src"], values)
            b["href"] = fill(b["href"], values) if b.get("href") and not missing_url(b["href"], values) else None
        elif kind == "video" and b.get("url"):
            b["url"] = fill(b["url"], values)
        out.append(b)
    return out


def resolve_meta(doc: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    meta = dict(doc.get("meta") or {})
    for field in ("subject", "preheader", "eyebrow", "heading", "subheading"):
        if meta.get(field):
            meta[field] = fill(meta[field], values).strip() or None
    if meta.get("hero"):
        hero = meta["hero"]
        meta["hero"] = {
            "chip": fill(hero.get("chip", ""), values),
            "title": fill(hero.get("title", ""), values),
            "lines": [line for line in (fill(x, values) for x in hero.get("lines") or []) if line.strip()],
        }
    return meta


def tags_used(doc: dict[str, Any]) -> list[str]:
    """Every merge tag the document refers to (for the studio's checklist)."""
    found: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, str):
            found.extend(tags_in(value))
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)

    walk(doc)
    return list(dict.fromkeys(found))


def valid_key(key: str) -> bool:
    return bool(KEY_RE.match(key or ""))
