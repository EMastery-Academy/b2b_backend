"""Landing-page forms (Framer) that post straight to the backend instead of Bitrix/Zapier.

Pure domain code: form configuration, Framer signature verification and best-effort contact
extraction from free-form field names (Arabic or English).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field, replace
from typing import Any

from app.modules.integrations.domain.models import LeadDraft

# Forms known out of the box. CRM_FORMS (JSON) adds or overrides entries; secrets come from
# CRM_FORM_SECRETS ({"form_key": "<Framer webhook secret>"}).
FORMS_ORIGINATOR = "mastery-backend-forms"  # not "mastery-backend": these leads run no journey

# Finished assessments (application/assessments.py) are submissions of this form. Their payload has
# a ``_meta`` part with what the assessment itself decides (title, recipients, owner, contact).
ASSESSMENT_FORM = "sales-assessment"
SUBMISSION_META = "_meta"

DEFAULT_FORMS: dict[str, dict[str, Any]] = {
    # Responsible: Ebrahim (Bitrix user 14), unless the assessment's own settings name someone.
    ASSESSMENT_FORM: {
        "title": "تقييم",
        "notify": ["ebrahim@emasteryacademy.com"],
        "fallback": ["b.saleh@emasteryacademy.com"],
        "bitrix": {"enabled": True, "assigned_by_id": 14},
    },
    "integrated-marketing": {
        "title": "صفحة التسويق المتكامل",
        "notify": ["ebrahim@emasteryacademy.com"],
        "fallback": ["b.saleh@emasteryacademy.com"],
        "forward_url": None,  # e.g. the old Zapier hook, once Bitrix behind it works again
        # Responsible: Hossam Anwar (Bitrix user 16, hossam.anwar@emasteryacademy.com).
        "bitrix": {"enabled": True, "assigned_by_id": 16},
    },
    # b2b_sales_academy/emastry.html — the support team's page (business.emasteryacademy.com).
    # Same lead mapping as their Hostinger lead.php, plus a source so the leads can be told apart.
    "team-training-48h": {
        "title": "ابدأ تدريب فريقك خلال 48 ساعة",
        "notify": ["ebrahim@emasteryacademy.com"],
        "fallback": ["b.saleh@emasteryacademy.com"],
        "public": True,
        "allowed_origins": ["https://business.emasteryacademy.com", "https://mastery-business.pages.dev"],
        "bitrix": {
            "enabled": True,
            "assigned_by_id": 16,
            "fields": {
                "TITLE": "{company}",
                "NAME": "{full_name}",
                "POST": "{job_title}",
                "COMMENTS": "{notes}",
                "UF_CRM_1763654826992": "{employees}",
            },
        },
    },
}


@dataclass(frozen=True)
class FormConfig:
    key: str
    title: str
    notify: tuple[str, ...]
    fallback: tuple[str, ...] = ()
    forward_url: str | None = None
    secret: str | None = field(default=None, repr=False)
    public: bool = False  # browser posts allowed (no Framer signature): origin allowlist + rate limit
    allowed_origins: tuple[str, ...] = ()
    bitrix_enabled: bool = False
    bitrix_assigned_by_id: int | None = None
    bitrix_fields: dict[str, str] = field(default_factory=dict)


def _emails(value: Any) -> tuple[str, ...]:
    items = value if isinstance(value, list) else str(value or "").split(",")
    return tuple(item.strip() for item in items if isinstance(item, str) and "@" in item)


def load_forms(raw_forms: str | None, raw_secrets: str | None) -> dict[str, FormConfig]:
    forms = {key: dict(value) for key, value in DEFAULT_FORMS.items()}
    try:
        extra = json.loads(raw_forms or "{}")
    except ValueError:
        extra = {}
    if isinstance(extra, dict):
        for key, value in extra.items():
            if isinstance(value, dict):
                forms[str(key)] = {**forms.get(str(key), {}), **value}
    try:
        secrets = json.loads(raw_secrets or "{}")
    except ValueError:
        secrets = {}
    out: dict[str, FormConfig] = {}
    for key, value in forms.items():
        forward = value.get("forward_url")
        bitrix = value.get("bitrix") if isinstance(value.get("bitrix"), dict) else {}
        assigned = bitrix.get("assigned_by_id")
        origins = value.get("allowed_origins") or []
        out[key] = FormConfig(
            key=key,
            title=str(value.get("title") or key),
            notify=_emails(value.get("notify")),
            fallback=_emails(value.get("fallback")),
            forward_url=forward if isinstance(forward, str) and forward.startswith("https://") else None,
            secret=str(secrets.get(key)) if isinstance(secrets, dict) and secrets.get(key) else None,
            public=bool(value.get("public")),
            allowed_origins=tuple(str(o).rstrip("/") for o in origins if str(o).startswith("https://")),
            bitrix_enabled=bool(bitrix.get("enabled")),
            bitrix_assigned_by_id=int(assigned) if str(assigned or "").isdigit() else None,
            bitrix_fields={str(k): str(v) for k, v in (bitrix.get("fields") or {}).items()},
        )
    return out


def framer_signature(secret: str, body: bytes, submission_id: str) -> str:
    """``sha256=`` + HMAC-SHA256(secret, raw body + submission id) — Framer form webhooks."""
    digest = hmac.new(secret.encode(), body + submission_id.encode(), hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_framer_signature(secret: str, body: bytes, submission_id: str, header: str | None) -> bool:
    if not header or not submission_id:
        return False
    return hmac.compare_digest(framer_signature(secret, body, submission_id), header.strip())


_FIELD_HINTS: dict[str, tuple[str, ...]] = {
    "email": ("email", "e-mail", "mail", "بريد", "ايميل", "إيميل", "الإيميل"),
    "phone": ("phone", "mobile", "whatsapp", "tel", "جوال", "هاتف", "موبايل", "واتساب", "رقم"),
    "company": ("company", "organization", "organisation", "business", "شركة", "الشركة", "المنشأة", "الجهة"),
    "full_name": ("full name", "fullname", "name", "الاسم", "اسم"),
}


def _norm(key: str) -> str:
    return re.sub(r"[_\-]+", " ", key).strip().lower()


def extract_contact(payload: dict[str, Any]) -> dict[str, str | None]:
    """Best guess of name / email / phone / company from the form's own field names."""
    found: dict[str, str | None] = {"full_name": None, "email": None, "phone": None, "company": None}
    for key, value in payload.items():
        text = str(value).strip() if value not in (None, "") and not isinstance(value, (dict, list)) else ""
        if not text:
            continue
        name = _norm(str(key))
        if found["email"] is None and ("@" in text and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text)):
            found["email"] = text[:320]
            continue
        for slot in ("email", "phone", "company", "full_name"):
            if found[slot] is None and any(hint in name for hint in _FIELD_HINTS[slot]):
                if slot == "full_name" and any(h in name for h in _FIELD_HINTS["company"]):
                    continue  # "company name" is the company, not the person
                found[slot] = text[:320 if slot == "email" else 200]
                break
    return found


@dataclass(frozen=True)
class SubmissionView:
    """A stored submission as the team, the CRM and marketing should see it."""

    form: FormConfig
    payload: dict[str, Any]
    contact: dict[str, str | None]
    job_title: str | None = None
    tags: tuple[str, ...] = ()
    starts_marketing: bool = True
    assessment: dict[str, Any] = field(default_factory=dict)  # result and details for marketing


def submission_view(form: FormConfig, payload: dict[str, Any]) -> SubmissionView:
    """``_meta`` counts for the assessment form only: every other form's payload is written by the
    visitor, who must not choose who gets emailed."""
    meta = payload.get(SUBMISSION_META)
    if form.key != ASSESSMENT_FORM or not isinstance(meta, dict):
        return SubmissionView(form, payload, extract_contact(payload))
    return SubmissionView(
        form=replace(
            form,
            title=str(meta.get("title") or form.title),
            notify=_emails(meta.get("notify")) or form.notify,
            bitrix_assigned_by_id=meta.get("assigned_by_id") or form.bitrix_assigned_by_id,
        ),
        payload={k: v for k, v in payload.items() if k != SUBMISSION_META},
        contact=meta.get("contact") or {},
        job_title=meta.get("job_title"),
        tags=tuple(meta.get("tags") or ()),
        starts_marketing=False,
        assessment=meta.get("assessment") or {},
    )


def flatten(payload: dict[str, Any]) -> list[tuple[str, str]]:
    """Field rows for the notification email (form order)."""
    rows = []
    for key, value in payload.items():
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False)
        rows.append((str(key), "—" if value in (None, "") else str(value)))
    return rows


class _Blank(dict):
    def __missing__(self, key: str) -> str:
        return ""


# Form field mappings (CRM_FORMS "bitrix.fields") name either a draft attribute or a CRM field
# code; the classic lead field codes map onto the neutral draft, anything else (custom
# fields) is passed to the CRM as-is.
_DRAFT_FIELDS = {
    "TITLE": "title",
    "NAME": "first_name",
    "LAST_NAME": "last_name",
    "COMPANY_TITLE": "company",
    "POST": "position",
    "COMMENTS": "comments",
    "SOURCE_DESCRIPTION": "source_description",
}
_DRAFT_FIELDS.update({value: value for value in _DRAFT_FIELDS.values()})


def form_lead_draft(form: FormConfig, submission_id: str, payload: dict[str, Any], contact: dict[str, str | None]) -> LeadDraft:
    """The CRM lead for a form submission: a generic mapping (name, phone, email, company,
    every field in the comments) overridden by the form's own templates (``{field}``)."""
    name = (contact.get("full_name") or "").strip()
    first, _, last = name.partition(" ")
    who = contact.get("company") or name or contact.get("email") or contact.get("phone") or "—"
    all_fields = "\n".join(f"{k}: {v}" for k, v in flatten(payload))
    values: dict[str, Any] = {
        "title": f"{form.title} — {who}",
        "first_name": first or name,
        "last_name": last,
        "company": contact.get("company") or None,
        "position": None,
        "comments": f"{all_fields}\n\n(from mastery backend · {form.key})",
        "source_description": f"{form.title} (form: {form.key})",
    }
    extra: dict[str, Any] = {}
    rendered_values = _Blank({str(k): ("" if v is None else str(v)) for k, v in payload.items()})
    for target, template in form.bitrix_fields.items():
        rendered = template.format_map(rendered_values).strip()
        if not rendered:
            continue
        attribute = _DRAFT_FIELDS.get(target)
        if attribute == "comments":
            rendered = f"{rendered}\n\n—\n{values['comments']}"
        if attribute:
            values[attribute] = rendered
        else:
            extra[target] = rendered
    if any(_DRAFT_FIELDS.get(k) == "first_name" for k in form.bitrix_fields) and not any(
        _DRAFT_FIELDS.get(k) == "last_name" for k in form.bitrix_fields
    ):
        values["last_name"] = ""  # the form maps the whole name into the first name (like lead.php)
    return LeadDraft(
        **values,
        emails=tuple(e for e in [contact.get("email")] if e),
        phones=tuple(p for p in [contact.get("phone")] if p),
        assignee_id=str(form.bitrix_assigned_by_id) if form.bitrix_assigned_by_id else None,
        origin_id=f"form:{submission_id}",
        originator=FORMS_ORIGINATOR,
        extra=extra,
    )
