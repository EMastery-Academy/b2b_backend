"""Personalized company pages: offer pricing, slugs, hashes and the onboarding timeline (pure).

The landing page (demo1 ``src/company/pricing.ts``) recalculates the same quote live in the
browser; both implementations are checked against ``tests/fixtures/offer_pricing_vectors.json``.

    tier_pct  = pct of the highest tier with min <= users (0 below the first tier)
    years_pct = pct for the chosen subscription length (0 when unknown)
    rep_pct   = min(rep_discount_pct, rep_max_pct)
    pct       = min(tier_pct + years_pct + rep_pct, max_discount_pct)
    gross     = unit_price * users * years
    discount  = round2(gross * pct / 100)        net = gross - discount
    vat       = round2(net * vat_pct / 100)      total = round2(net + vat)
    total_display = ceil(total)                  (16,394.40 -> 16,395, as on the PDF quote)
"""

from __future__ import annotations

import json
import math
import re
import secrets
import string
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

HASH_LENGTH = 12
HASH_RE = re.compile(r"^[A-Za-z0-9]{12}$")
_ALPHABET = string.ascii_letters + string.digits

DEFAULT_RULES: dict[str, Any] = {
    "currency": "SAR",
    "unit_price": 1188,
    "vat_pct": 15,
    "min_users": 5,
    "max_users": 500,
    "tiers": [{"min": 5, "pct": 15}, {"min": 15, "pct": 20}, {"min": 50, "pct": 25}, {"min": 100, "pct": 30}],
    "years": [{"years": 1, "pct": 0}, {"years": 2, "pct": 5}, {"years": 3, "pct": 10}],
    "max_discount_pct": 40,
    "rep_max_pct": 10,
}


@dataclass(frozen=True)
class OfferRules:
    currency: str = "SAR"
    unit_price: float = 1188
    vat_pct: float = 15
    min_users: int = 5
    max_users: int = 500
    tiers: tuple[tuple[int, float], ...] = ((5, 15), (15, 20), (50, 25), (100, 30))
    years: tuple[tuple[int, float], ...] = ((1, 0), (2, 5), (3, 10))
    max_discount_pct: float = 40
    rep_max_pct: float = 10
    raw: dict[str, Any] = field(default_factory=dict, compare=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "currency": self.currency,
            "unit_price": self.unit_price,
            "vat_pct": self.vat_pct,
            "min_users": self.min_users,
            "max_users": self.max_users,
            "tiers": [{"min": m, "pct": p} for m, p in self.tiers],
            "years": [{"years": y, "pct": p} for y, p in self.years],
            "max_discount_pct": self.max_discount_pct,
            "rep_max_pct": self.rep_max_pct,
        }


def parse_rules(raw: str | dict | None) -> OfferRules:
    """CRM_OFFER_RULES (JSON); anything missing or invalid falls back to DEFAULT_RULES."""
    data: dict[str, Any] = dict(DEFAULT_RULES)
    if raw:
        try:
            loaded = json.loads(raw) if isinstance(raw, str) else dict(raw)
            if isinstance(loaded, dict):
                data.update({k: v for k, v in loaded.items() if k in DEFAULT_RULES})
        except (ValueError, TypeError):
            pass
    try:
        tiers = tuple(sorted((int(t["min"]), float(t["pct"])) for t in data["tiers"]))
        years = tuple(sorted((int(y["years"]), float(y["pct"])) for y in data["years"]))
        return OfferRules(
            currency=str(data["currency"]),
            unit_price=float(data["unit_price"]),
            vat_pct=float(data["vat_pct"]),
            min_users=int(data["min_users"]),
            max_users=int(data["max_users"]),
            tiers=tiers,
            years=years,
            max_discount_pct=float(data["max_discount_pct"]),
            rep_max_pct=float(data["rep_max_pct"]),
        )
    except (KeyError, TypeError, ValueError):
        return parse_rules(None) if raw else OfferRules()


def _r2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _num(value: Decimal) -> float | int:
    return int(value) if value == value.to_integral_value() else float(value)


def tier_pct(users: int, rules: OfferRules) -> float:
    pct = 0.0
    for minimum, value in rules.tiers:
        if users >= minimum:
            pct = value
    return pct


def years_pct(years: int, rules: OfferRules) -> float:
    return next((p for y, p in rules.years if y == years), 0.0)


def quote(users: int, years: int, rep_discount_pct: float, rules: OfferRules) -> dict[str, Any]:
    """The price of ``users`` seats for ``years`` years (see the module docstring)."""
    rep = min(max(float(rep_discount_pct or 0), 0.0), rules.rep_max_pct)
    pct = min(tier_pct(users, rules) + years_pct(years, rules) + rep, rules.max_discount_pct)
    d_pct = Decimal(str(pct))
    gross = Decimal(str(rules.unit_price)) * users * years
    discount = _r2(gross * d_pct / 100)
    net = gross - discount
    vat = _r2(net * Decimal(str(rules.vat_pct)) / 100)
    total = _r2(net + vat)
    per_user_month = _r2(net / users / (12 * years)) if users and years else Decimal(0)
    return {
        "users": users,
        "years": years,
        "tier_pct": tier_pct(users, rules),
        "years_pct": years_pct(years, rules),
        "rep_pct": rep,
        "pct": pct,
        "gross": _num(gross),
        "discount": _num(discount),
        "net": _num(net),
        "vat": _num(vat),
        "total": _num(total),
        "total_display": math.ceil(total),
        "per_user_month": _num(per_user_month),
    }


# --------------------------------------------------------------------------- links

_AR_LATIN = {
    "ا": "a", "أ": "a", "إ": "e", "آ": "a", "ب": "b", "ت": "t", "ث": "th", "ج": "j", "ح": "h", "خ": "kh",
    "د": "d", "ذ": "th", "ر": "r", "ز": "z", "س": "s", "ش": "sh", "ص": "s", "ض": "d", "ط": "t", "ظ": "z",
    "ع": "a", "غ": "gh", "ف": "f", "ق": "q", "ك": "k", "ل": "l", "م": "m", "ن": "n", "ه": "h", "و": "w",
    "ي": "y", "ى": "a", "ة": "a", "ء": "", "ئ": "e", "ؤ": "o",
}
_STOP = {"شركة", "مؤسسة", "company", "co", "ltd", "llc", "est"}


def slugify(company: str | None) -> str:
    """URL-safe ASCII slug of a company name; Arabic is transliterated. Never empty."""
    words = []
    for word in re.split(r"\s+", (company or "").strip().lower()):
        if not word or word in _STOP:
            continue
        if word.startswith("ال") and len(word) > 3:
            word = "al" + word[2:]
        latin = "".join(_AR_LATIN.get(ch, ch) for ch in word)
        latin = re.sub(r"[^a-z0-9]+", "", latin)
        if latin:
            words.append(latin)
    slug = "-".join(words)[:48].strip("-")
    return slug or "company"


def new_hash() -> str:
    return "".join(secrets.choice(_ALPHABET) for _ in range(HASH_LENGTH))


def page_url(base_url: str, kind: str, slug: str, page_hash: str) -> str:
    url = f"{base_url.rstrip('/')}/{slug}/{page_hash}"
    return url + f"/{kind}" if kind in ("onboarding", "needs") else url


# --------------------------------------------------------------------------- onboarding timeline

# «حزمة تهيئة العميل»: key, Arabic title, English title, start offset (business days), length.
ONBOARDING_PHASES: tuple[tuple[str, str, str], ...] = (
    ("contracting", "التعاقد والاعتماد", "Contracting & Service Agreement"),
    ("tna", "تحليل الاحتياج التدريبي", "Training Needs Analysis - TNA"),
    ("design", "تصميم الخطة التدريبية", "Training Plan Design"),
    ("launch", "التفعيل المباشر والإشراف", "Platform Launch & Management"),
    ("review", "التقييم والمتابعة المستمرة", "Review & Recognition"),
)


def onboarding_phases(won: date, years: int, add_business_days) -> list[dict[str, str]]:
    """Phase dates from the won date. ``add_business_days(date, n)`` -> date (KSA week).

    contracting: the won day; TNA: 5 business days; plan design: 3 business days (the package);
    launch: 3 business days; review: monthly from a month after launch until the term ends."""
    tna_start = add_business_days(won, 1)
    tna_end = add_business_days(tna_start, 4)
    design_start = add_business_days(tna_end, 1)
    design_end = add_business_days(design_start, 2)
    launch_start = add_business_days(design_end, 1)
    launch_end = add_business_days(launch_start, 2)
    review_start = launch_end + timedelta(days=30)
    try:
        review_end = won.replace(year=won.year + max(years, 1))
    except ValueError:  # 29 Feb
        review_end = won + timedelta(days=365 * max(years, 1))
    spans = [(won, won), (tna_start, tna_end), (design_start, design_end), (launch_start, launch_end), (review_start, review_end)]
    return [
        {"key": key, "title": title, "en": en, "start": start.isoformat(), "end": end.isoformat()}
        for (key, title, en), (start, end) in zip(ONBOARDING_PHASES, spans, strict=True)
    ]


def end_of_day(day: date, tz) -> str:
    return datetime(day.year, day.month, day.day, 23, 59, 59, tzinfo=tz).isoformat()
