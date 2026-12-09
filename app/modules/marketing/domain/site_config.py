"""B2B landing runtime config (dashboard → landing): tracking pixel IDs and home section order.

The landing (b2b_sales_academy/demo1) keeps its build-time defaults (``src/config/sections.ts``, env
pixel IDs) and applies this config after load; ``configured: false`` or a null part keeps them.
Same rules in the B2C backend (``crm/domain/site_config.py``): keep them in step.
"""

from __future__ import annotations

import re
from typing import Any

CONFIG_KEY = "b2b_landing"
MAX_IDS = 5

# Home sections below the hero, in the landing's build order, with its build-time visibility.
KNOWN_SECTIONS: tuple[dict[str, Any], ...] = (
    {"key": "proof", "label": "أرقام وشركاء", "default_visible": True},
    {"key": "gaps", "label": "فجوات فريق المبيعات", "default_visible": True},
    {"key": "demo", "label": "العرض التفاعلي", "default_visible": False},
    {"key": "offer", "label": "ركائز العرض", "default_visible": False},
    {"key": "how", "label": "كيف نعمل", "default_visible": True},
    {"key": "paths", "label": "المسارات التدريبية", "default_visible": True},
    {"key": "ai", "label": "الذكاء الاصطناعي", "default_visible": True},
    {"key": "reports", "label": "التقارير", "default_visible": False},
    {"key": "story", "label": "قصة نجاح", "default_visible": True},
    {"key": "trainers", "label": "الخبراء", "default_visible": False},
    {"key": "pricing", "label": "الأسعار", "default_visible": False},
    {"key": "faq", "label": "الأسئلة الشائعة", "default_visible": True},
    {"key": "booking", "label": "حجز الجلسة", "default_visible": True},
)
SECTION_KEYS = tuple(s["key"] for s in KNOWN_SECTIONS)

META_RE = re.compile(r"^\d{5,20}$")
GTAG_RE = re.compile(r"^(G|AW|GT|DC)-[A-Z0-9]{4,20}$")
AC_RE = re.compile(r"^\d{1,20}$")


class SiteConfigError(ValueError):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors[:5]))
        self.errors = errors


def _ids(errors: list[str], path: str, raw: Any, pattern: re.Pattern[str]) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append(f"{path}: must be a list")
        return []
    out: list[str] = []
    for i, value in enumerate(raw):
        value = str(value or "").strip()
        if not value:
            continue
        if not pattern.match(value):
            errors.append(f"{path}[{i}]: {value!r} is not a valid ID")
        elif value not in out:
            out.append(value)
    if len(out) > MAX_IDS:
        errors.append(f"{path}: at most {MAX_IDS} IDs")
    return out


def _upper(raw: Any) -> Any:
    return [str(v or "").strip().upper() for v in raw] if isinstance(raw, list) else raw


def validate_site_config(raw: Any) -> dict[str, Any]:
    """Whitelist and normalise; raises ``SiteConfigError`` listing every problem."""
    errors: list[str] = []
    if not isinstance(raw, dict):
        raise SiteConfigError(["config: must be an object"])
    out: dict[str, Any] = {"pixels": None, "sections": None}
    pixels = raw.get("pixels")
    if pixels is not None:
        if not isinstance(pixels, dict):
            errors.append("pixels: must be an object")
        else:
            ac = str(pixels.get("ac_account_id") or "").strip() or None
            if ac and not AC_RE.match(ac):
                errors.append("pixels.ac_account_id: must be digits")
            out["pixels"] = {
                "meta": _ids(errors, "pixels.meta", pixels.get("meta"), META_RE),
                "gtag": _ids(errors, "pixels.gtag", _upper(pixels.get("gtag")), GTAG_RE),
                "ac_account_id": ac,
            }
    sections = raw.get("sections")
    if sections is not None:
        if not isinstance(sections, list):
            errors.append("sections: must be a list")
        else:
            seen: set[str] = set()
            out["sections"] = []
            for i, item in enumerate(sections):
                key = item.get("key") if isinstance(item, dict) else None
                if key not in SECTION_KEYS:
                    errors.append(f"sections[{i}].key: unknown section {key!r}")
                    continue
                if key in seen:
                    errors.append(f"sections[{i}].key: {key} is listed twice")
                    continue
                seen.add(key)
                out["sections"].append({"key": key, "visible": bool(item.get("visible", True))})
    if errors:
        raise SiteConfigError(errors)
    return out


def public_view(config: dict[str, Any] | None, updated_at: Any = None) -> dict[str, Any]:
    """What the landing reads; ``configured: false`` = keep every build default."""
    if not config:
        return {"configured": False, "pixels": None, "sections": None, "updated_at": None}
    return {
        "configured": True,
        "pixels": config.get("pixels"),
        "sections": config.get("sections"),
        "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else updated_at,
    }
