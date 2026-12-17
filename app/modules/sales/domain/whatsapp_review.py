"""Look at a template the way Meta will, before it is submitted.

A rejected template emails the WhatsApp account's managers, so a submission is compared with what Meta
already approved on this number and with its published rejection reasons
(developers.facebook.com/documentation/business-messaging/whatsapp/templates/template-review).

``problems`` are certain rejections and stop the submission. ``warnings`` are only risks: staff read them
and decide. Passing both does not promise an approval: Meta also judges the content by its Commerce and
Business policies.
"""

from __future__ import annotations

import re
from typing import Any

_VARIABLE = re.compile(r"\{\{\d+\}\}")
_MARKDOWN = re.compile(r"[*_~`]")
_TEST_WORDS = re.compile(r"(?<!\w)(تجريبية|تجريبي|تجربة|اختبار|test|testing)(?!\w)", re.IGNORECASE)
# Meta publishes no number. The shortest approved text with a variable on this number has 13 words, and the
# most variables per word is one in 4.25 (2026-12-17).
MIN_WORDS = 12
MIN_WORDS_PER_VARIABLE = 4


def _parts(components: list[dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    return {str(part.get("type") or "").upper(): part for part in components or []}


def _wording(components: list[dict[str, Any]] | None) -> tuple[str, str]:
    """Body and footer, what Meta compares to find duplicates."""
    parts = _parts(components)
    return tuple(" ".join(str(parts.get(name, {}).get("text") or "").split()) for name in ("BODY", "FOOTER"))  # type: ignore[return-value]


def _features(components: list[dict[str, Any]] | None) -> set[str]:
    """The optional parts a template uses: header, footer, reply_button, link_button."""
    parts = _parts(components)
    found = {"footer"} if parts.get("FOOTER") else set()
    if str(parts.get("HEADER", {}).get("format") or "").upper() == "TEXT":
        found.add("header")
    kinds = {str(button.get("type") or "").upper() for button in parts.get("BUTTONS", {}).get("buttons") or []}
    return found | ({"reply_button"} if "QUICK_REPLY" in kinds else set()) | ({"link_button"} if "URL" in kinds else set())


def review(payload: dict[str, Any], live: dict[tuple[str, str], dict[str, Any]]) -> tuple[list[str], list[dict[str, Any]]]:
    """(problems, warnings) of one ``draft_payload`` against the templates on the number."""
    components = payload["components"]
    parts = _parts(components)
    problems: list[str] = []
    wording = _wording(components)
    twin = next((name for (name, language), row in live.items()
                 if language == payload["language"] and _wording(row.get("components")) == wording), None)
    if twin:
        problems.append(f"Meta rejects duplicates: the template {twin} has the same text")
    if _MARKDOWN.search(str(parts.get("HEADER", {}).get("text") or "")):
        problems.append("header: no formatting characters (* _ ~ `)")

    warnings: list[dict[str, Any]] = []
    body = str(parts["BODY"].get("text") or "")
    words, variables = len(_VARIABLE.sub("x", body).split()), len(_VARIABLE.findall(body))
    if words < MIN_WORDS or (variables and words / variables < MIN_WORDS_PER_VARIABLE):
        warnings.append({"code": "short_text", "message": f"The text is short ({words} words, {variables} variables): "
                                                          "Meta rejects too many variables for the length"})
    approved: set[str] = set()
    for row in live.values():
        if str(row.get("status") or "").upper() == "APPROVED":
            approved |= _features(row.get("components"))
    new = sorted(_features(components) - approved)
    if new:
        warnings.append({"code": "never_approved", "parts": new,
                         "message": f"No approved template on this number has: {', '.join(new)}"})
    if _TEST_WORDS.search(" ".join([body, *(str(parts.get(name, {}).get("text") or "") for name in ("HEADER", "FOOTER"))])):
        warnings.append({"code": "test_wording", "message": "The text reads like a test: send Meta the real message"})
    return problems, warnings
