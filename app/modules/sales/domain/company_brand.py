"""A company's brand on its pages: logo, colours and font, blended with Mastery's style.

The landing (src/company/brand.ts) turns these into CSS variables on the page root and keeps
Mastery's own call-to-action colour, so a page reads "Mastery for <company>", not a reskin.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
MAX_LOGO_BYTES = 512 * 1024
# Fonts the landing knows how to load (Google Fonts, Arabic coverage). "mastery" = our own.
FONTS = ("mastery", "ibm-plex-arabic", "tajawal", "cairo", "almarai", "noto-kufi")
COLOR_FIELDS = ("primary_hex", "accent_hex", "ink_hex")


def clean_hex(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    if not text.startswith("#"):
        text = "#" + text
    return text.upper() if HEX_RE.match(text) else None


def sniff_image(data: bytes) -> str | None:
    """The image type from its magic bytes (PNG, WebP, JPEG only: no SVG, it can carry script)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def logo_etag(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def _channel(c: float) -> float:
    c /= 255
    return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4


def luminance(hex_color: str) -> float:
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * _channel(r) + 0.7152 * _channel(g) + 0.0722 * _channel(b)


def contrast(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return round((la + 0.05) / (lb + 0.05), 2)


def on_color(hex_color: str) -> str:
    """White or near-black text, whichever reads better on ``hex_color``."""
    return "#FFFFFF" if contrast(hex_color, "#FFFFFF") >= contrast(hex_color, "#101828") else "#101828"


def public_brand(row: dict[str, Any] | None, logo_url: str | None) -> dict[str, Any] | None:
    if not row:
        return None
    primary = row.get("primary_hex")
    return {
        "company": row.get("company"),
        "primary": primary,
        "accent": row.get("accent_hex"),
        "ink": row.get("ink_hex"),
        "on_primary": on_color(primary) if primary else None,
        "font": row.get("font_key") or "mastery",
        "logo_url": logo_url if row.get("logo_etag") else None,
        "website": row.get("website"),
    }


__all__ = ["COLOR_FIELDS", "FONTS", "MAX_LOGO_BYTES", "clean_hex", "contrast", "logo_etag", "on_color",
           "public_brand", "sniff_image"]
