"""Render notification email HTML from Jinja templates.

Emails use table-based markup and the Mastery Academy palette (ink/coral/cream)
so they stay legible in clients that strip modern CSS. The logo is referenced
by an absolute URL (``NOTIFICATIONS_LOGO_URL``).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"


@lru_cache
def _environment() -> Environment:
    return Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )


def render_email(template_name: str, context: dict[str, Any]) -> str:
    return _environment().get_template(template_name).render(**context)
