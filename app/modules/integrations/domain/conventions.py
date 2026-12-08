"""Conventions shared by every provider adapter and the business modules.

Kept in the integrations domain so adapters never import a business module.
"""

from __future__ import annotations

import re
from typing import Any

# ORIGIN_ID prefix / originator of every record the backend creates in the CRM.
ORIGINATOR_ID = "mastery-backend"
# Marks everything our automations create in Bitrix (task tag, comment footer, lead note).
BACKEND_TAG = "from mastery backend"


_COMPOUND_HEADS = {"عبد", "ابو", "ابن", "ام", "نور"}


def split_full_name(value: str) -> tuple[str, str]:
    """Arabic compound first names (عبد الله، أبو بكر) keep two tokens as the first name."""
    parts = value.split()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return parts[0], ""
    head = re.sub("[أإآ]", "ا", parts[0])
    if head in _COMPOUND_HEADS:
        if len(parts) == 2:
            return " ".join(parts), ""
        return " ".join(parts[:2]), " ".join(parts[2:])
    return parts[0], " ".join(parts[1:])


def first_value(record: dict[str, Any] | None, key: str) -> str | None:
    """First VALUE of a Bitrix multifield (EMAIL, PHONE, WEB)."""
    for item in (record or {}).get(key) or []:
        value = (item or {}).get("VALUE")
        if value:
            return str(value).strip()
    return None


def same_phone(a: str | None, b: str | None) -> bool:
    """True when two numbers are the same line, whatever the format.

    ``01023154225`` (Egypt, local), ``+20 102 315 4225`` and ``00201023154225`` all match:
    trunk zeros and country codes are ignored by comparing the significant tail (>= 8 digits).
    """
    da, db = re.sub(r"\D", "", a or "").lstrip("0"), re.sub(r"\D", "", b or "").lstrip("0")
    if len(da) < 8 or len(db) < 8:
        return False
    return da == db or da.endswith(db) or db.endswith(da)
