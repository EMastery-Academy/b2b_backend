"""Landing-page form submissions: store, notify the sales team, optionally forward.

    Framer form --(signed webhook)--> POST /api/v1/crm/forms/{form_key}
        -> crm.form_submissions (once per Framer submission id; Framer retries until 2xx)
        -> email to the form's ``notify`` list (fallback list when that send fails)
        -> optional forward of the raw fields to ``forward_url`` (e.g. the old Zapier hook)
        -> Bitrix lead (when the form enables it) through the webhook → app-proxy failover,
           once per submission (ORIGIN_ID form:<id>)
        -> ActiveCampaign contact (best effort) with the base tags + form:<form_key> +
           evt:lead_created (and the lead_created event)
    Failed notifications and Bitrix syncs are retried by the CRM worker (``FormNotifier.retry_pending``).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol

from app.core.config import Settings
from app.modules.integrations.domain.models import EntityKind
from app.modules.sales.domain.forms import (
    FORMS_ORIGINATOR,
    FormConfig,
    extract_contact,
    flatten,
    form_lead_draft,
    load_forms,
)

if TYPE_CHECKING:
    from app.modules.sales.infrastructure.repositories import CrmRepository

logger = logging.getLogger("app.crm.forms")

MAX_NOTIFY_ATTEMPTS = 6
MAX_BITRIX_ATTEMPTS = 12


class EmailSender(Protocol):
    async def send(self, email: Any) -> str: ...


def forms_for(settings: Settings) -> dict[str, FormConfig]:
    return load_forms(settings.crm_forms, settings.crm_form_secrets)


def build_notification(settings: Settings, form: FormConfig, row: dict[str, Any], to_email: str):
    """Internal "new form submission" email (classic B2B layout: every field in a table)."""
    from app.modules.messaging.domain.models import OutboundEmail
    from app.modules.messaging.infrastructure.templates import render_email

    payload = json.loads(row["payload_json"] or "{}")
    who = row.get("full_name") or row.get("email") or row.get("phone") or "عميل جديد"
    created = row.get("created_at")
    details = flatten(payload)
    if isinstance(created, datetime):
        details.append(("وقت الإرسال (UTC)", created.strftime("%Y-%m-%d %H:%M")))
    subject = f"طلب جديد من {form.title}: {who}"
    lines = [
        f"وصل طلب جديد من نموذج «{form.title}».",
        "البيانات كما أدخلها العميل بالأسفل. الرد على هذا البريد يصل إلى العميل مباشرة." if row.get("email") else
        "البيانات كما أدخلها العميل بالأسفل.",
    ]
    html = render_email(
        "b2b_sales_email.html.j2",
        {
            "subject": subject,
            "eyebrow": f"نموذج جديد · {form.title}",
            "heading": f"عميل محتمل جديد: {who}",
            "recipient_name": "فريق المبيعات",
            "lines": lines,
            "details": details,
            "steps": [],
            "steps_title": None,
            "action_url": None,
            "action_label": None,
            "signature": None,
            "logo_url": settings.notifications_logo_url,
            "base_url": settings.notifications_base_url,
            "website": settings.invoice_website,
            "support_email": settings.support_from_email,
        },
    )
    text = "\n".join([f"‏{line}" for line in lines] + [""] + [f"‏{k}: {v}" for k, v in details])
    return OutboundEmail(
        to=to_email,
        subject=subject,
        html=html,
        text=text,
        from_email=settings.crm_email_from or settings.notifications_from_email,
        from_name=settings.crm_email_from_name,
        reply_to=row.get("email") or None,
        tags=[{"name": "category", "value": f"form_{form.key}"[:256]}, {"name": "source", "value": "mastery-backend"}],
    )


class FormNotifier:
    def __init__(self, repo: CrmRepository, sender: EmailSender, settings: Settings, *, http=None, crm=None) -> None:
        self._repo = repo
        self._sender = sender
        self._settings = settings
        self._http = http
        self._crm = crm  # CrmProvider; default: the registry's (CRM_PROVIDER)

    def _crm_port(self):
        if self._crm is None:
            from app.modules.integrations.infrastructure.registry import get_crm_provider

            self._crm = get_crm_provider(self._settings)
        return self._crm

    async def sync_bitrix(self, row: dict[str, Any]) -> str:
        """Create the CRM lead for a submission (idempotent). Returns created | exists | skipped | failed."""
        form = forms_for(self._settings).get(row["form_key"])
        if form is None or not form.bitrix_enabled:
            return "skipped"
        if row.get("bitrix_lead_id"):
            return "exists"
        submission_id = str(row["submission_id"])
        payload = json.loads(row["payload_json"] or "{}")
        origin = f"form:{submission_id}".lower()
        try:
            crm = self._crm_port()
            lead_id = await crm.find_by_origin(EntityKind.LEAD, origin, originator=FORMS_ORIGINATOR)
            outcome = "exists"
            if lead_id is None:
                lead_id = await crm.create_lead(
                    form_lead_draft(form, submission_id.lower(), payload, extract_contact(payload))
                )
                outcome = "created"
        except Exception as exc:  # noqa: BLE001 - stored and notified already; the worker retries
            logger.warning("crm_form_bitrix_failed", extra={"form": form.key, "error": str(exc)[:200]})
            await self._repo.bump_form_bitrix_attempts(submission_id, str(exc))
            return "failed"
        await self._repo.mark_form_submission(
            submission_id,
            bitrix_lead_id=int(lead_id),
            bitrix_error=None,
            bitrix_synced_at=datetime.now(UTC).replace(tzinfo=None),
        )
        return outcome

    async def sync_activecampaign(self, row: dict[str, Any], *, client=None) -> str:
        """Best-effort ActiveCampaign contact for a submission: base tags + ``form:<key>`` + list.

        Idempotent (contact/sync by email, duplicate tags ignored). Returns synced | skipped | failed."""
        settings = self._settings
        if not settings.activecampaign_b2b_enabled:
            return "skipped"
        payload = json.loads(row.get("payload_json") or "{}")
        contact = extract_contact(payload) if isinstance(payload, dict) else {}
        email = row.get("email") or contact.get("email")
        if not email:
            return "skipped"
        from app.modules.sales.domain.marketing import (
            MarketingEvent,
            contact_fields,
            event_data,
            event_tag,
        )
        from app.modules.integrations.infrastructure.activecampaign.client import (
            parse_tags,
            sync_b2b_contact,
        )

        source = f"form:{row['form_key']}"
        company = row.get("company") or contact.get("company")
        try:
            await sync_b2b_contact(
                settings,
                email=email,
                full_name=row.get("full_name") or contact.get("full_name"),
                phone=row.get("phone") or contact.get("phone"),
                tags=[
                    *parse_tags(settings.activecampaign_b2b_base_tags),
                    source,
                    event_tag(MarketingEvent.LEAD_CREATED),
                ],
                subscribe=True,
                fields=contact_fields(
                    lead_row=None, company=company, stage=MarketingEvent.LEAD_CREATED, source=source
                ),
                event=MarketingEvent.LEAD_CREATED.value,
                event_data=event_data(source=source, company=company),
                client=client,
            )
        except Exception as exc:  # noqa: BLE001 - marketing mirror; never blocks the submission
            logger.warning("crm_form_activecampaign_failed", extra={"form": row.get("form_key"), "error": str(exc)[:200]})
            return "failed"
        return "synced"

    async def notify(self, row: dict[str, Any]) -> str:
        """Email the form's team; on failure the fallback list. Returns notified | failed."""
        form = forms_for(self._settings).get(row["form_key"])
        submission_id = str(row["submission_id"])
        if form is None:
            await self._repo.mark_form_submission(submission_id, status="failed", last_error="unknown form")
            return "failed"
        await self._repo.bump_form_attempts(submission_id)
        errors: list[str] = []
        for group in (form.notify, form.fallback):
            sent = []
            for address in group:
                try:
                    await self._sender.send(build_notification(self._settings, form, row, address))
                    sent.append(address)
                except Exception as exc:  # noqa: BLE001 - try the next address / the fallback list
                    errors.append(f"{address}: {str(exc)[:200]}")
                    logger.warning("crm_form_notify_failed", extra={"form": form.key, "to": address})
            if sent:
                await self._repo.mark_form_submission(
                    submission_id,
                    status="notified",
                    notified_to=",".join(sent)[:400],
                    notified_at=datetime.now(UTC).replace(tzinfo=None),
                    last_error="; ".join(errors)[:1000] or None,
                )
                return "notified"
        await self._repo.mark_form_submission(
            submission_id, status="failed", last_error=("; ".join(errors) or "no recipients")[:1000]
        )
        return "failed"

    async def forward(self, row: dict[str, Any]) -> bool:
        """Best-effort copy of the raw fields to the form's ``forward_url``."""
        form = forms_for(self._settings).get(row["form_key"])
        if form is None or not form.forward_url or row.get("forwarded_at"):
            return False
        import httpx

        try:
            client = self._http or httpx.AsyncClient(timeout=10)
            response = await client.post(form.forward_url, json=json.loads(row["payload_json"] or "{}"))
            if self._http is None:
                await client.aclose()
            response.raise_for_status()
        except Exception:  # noqa: BLE001 - forwarding never blocks storing or notifying
            logger.warning("crm_form_forward_failed", extra={"form": form.key})
            return False
        await self._repo.mark_form_submission(str(row["submission_id"]), forwarded_at=datetime.now(UTC).replace(tzinfo=None))
        return True

    async def retry_pending(self, *, older_than_seconds: int = 60) -> dict[str, int]:
        stats = {"notified": 0, "failed": 0, "bitrix_created": 0, "bitrix_exists": 0, "bitrix_failed": 0, "bitrix_skipped": 0}
        for row in await self._repo.form_submissions_to_notify(
            older_than_seconds=older_than_seconds, max_attempts=MAX_NOTIFY_ATTEMPTS
        ):
            stats[await self.notify(row)] += 1
        bitrix_forms = [key for key, form in forms_for(self._settings).items() if form.bitrix_enabled]
        for row in await self._repo.form_submissions_to_sync(form_keys=bitrix_forms, max_attempts=MAX_BITRIX_ATTEMPTS):
            stats[f"bitrix_{await self.sync_bitrix(row)}"] += 1
        return stats
