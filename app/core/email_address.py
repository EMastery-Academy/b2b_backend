"""Customer email addresses as providers accept them.

Arabic keyboards and copy-paste from WhatsApp put invisible direction marks, zero-width spaces,
full-width characters or Arabic-Indic digits into addresses; Resend and SendPulse then refuse the
whole send ("Invalid `to` field … non-ASCII characters"). ``clean_email`` removes what is
invisible, folds look-alikes to ASCII and returns ``None`` when what is left is still not a plain
address, so callers can skip with a clear reason instead of failing a journey step.
"""

from __future__ import annotations

import re
import unicodedata

# Bidi marks/embeddings/isolates, zero-width characters, BOM, soft hyphen, word joiner.
_INVISIBLE = re.compile("[\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_EMAIL = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
                    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,}$")
MAX_LENGTH = 254


def clean_email(value: object) -> str | None:
    """A sendable ASCII address (domain lower-cased), or ``None``."""
    if value is None:
        return None
    text = unicodedata.normalize("NFKC", str(value))  # full-width ＠ and letters -> ASCII
    text = _INVISIBLE.sub("", text).translate(_ARABIC_DIGITS)
    text = "".join(text.split())  # any whitespace, including NBSP, inside or around
    text = text.strip("<>\"'.,;:")
    if not text or len(text) > MAX_LENGTH or text.count("@") != 1:
        return None
    local, domain = text.split("@")
    if domain and not domain.isascii():
        try:
            domain = domain.encode("idna").decode("ascii")  # internationalized domain -> punycode
        except UnicodeError:
            return None
    address = f"{local}@{domain.lower()}"
    return address if _EMAIL.match(address) else None


def email_issue(value: object) -> str | None:
    """Why a customer address cannot be used: ``no_customer_email`` / ``invalid_customer_email``."""
    if value is None or not str(value).strip():
        return "no_customer_email"
    return None if clean_email(value) else "invalid_customer_email"


__all__ = ["clean_email", "email_issue"]
