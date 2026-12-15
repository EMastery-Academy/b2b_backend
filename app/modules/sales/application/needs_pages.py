"""Company needs-analysis pages: «نموذج تحليل الاحتياج» as a co-branded, multi-step page.

    dashboard  POST /admin/crm/pages {kind: "needs", bitrix_deal_id? , company?}
        -> crm.company_pages (kind needs, /{slug}/{hash}/needs) with a copy of the form template,
           the page copy and the rep card; the company's brand (crm.company_brands) is shared by
           all of its pages; with a deal the link goes into UF_CRM_SA_NEEDS_URL + a deal note
    landing    GET  /crm/pages/{hash}                 -> brand + form + saved answers
               PUT  /crm/pages/{hash}/needs/draft     -> autosave (revisioned, partial answers)
               POST /crm/pages/{hash}/needs/submit    -> required answers checked, answers locked
    submit     -> (once) a deal note with the answers + a task for the deal's rep, an email to the
                  rep (+ CRM_NEEDS_NOTIFY_EMAIL) and a confirmation to the respondent, and the
                  ``needs_submitted`` intent signal for the lead (outbox, like ``offer_viewed``).

Pages are never made by a deal stage: the team decides which company gets one.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from app.core.config import Settings
from app.modules.integrations.domain.models import TaskDraft
from app.modules.sales.application.company_pages import NEEDS, VIEWED_EVENT, CompanyPageService, _publish, pages_on
from app.modules.sales.application.crm import deal_ref, int_id
from app.modules.sales.domain import needs_form
from app.modules.sales.domain.company_brand import public_brand
from app.modules.sales.domain.offer_pricing import HASH_RE, new_hash, slugify
from app.platform.calendar import BusinessCalendar

if TYPE_CHECKING:
    from app.modules.sales.application.ports import CrmPort
    from app.modules.sales.infrastructure.needs_repository import NeedsRepository
    from app.modules.sales.infrastructure.repositories import CrmRepository

logger = logging.getLogger("app.crm.needs_pages")


SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def clean_slug(value: str | None) -> str | None:
    """An admin-chosen link slug ("sasco"); None when empty or not URL-safe."""
    text = str(value or "").strip().lower()
    return text if text and len(text) <= 48 and SLUG_RE.match(text) else None


def needs_on(settings: Settings) -> bool:
    return pages_on(settings) and bool(getattr(settings, "crm_needs_pages_enabled", True))


class NeedsError(Exception):
    """A request the page cannot take: ``code`` maps to the HTTP status in the routers."""

    def __init__(self, code: str, message: str = "", *, issues: list[dict[str, str]] | None = None,
                 current_revision: int | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.issues = issues or []
        self.current_revision = current_revision


class NeedsPageService:
    def __init__(self, repo: CrmRepository, needs: NeedsRepository, crm: CrmPort | None, settings: Settings,
                 *, publish=None, mailer=None) -> None:
        self._repo = repo
        self._needs = needs
        self._crm = crm
        self._settings = settings
        self._pages = CompanyPageService(repo, crm, settings, publish=publish)
        self._publish = publish or _publish
        self._mailer = mailer  # NotificationService-like (send(OutboundEmail)); default: Resend
        self._calendar = BusinessCalendar()

    # ------------------------------------------------------------------ helpers

    def url(self, page: dict[str, Any]) -> str:
        return self._pages.url(page)

    def logo_url(self, brand_id: Any, etag: str | None, *, absolute: bool = False) -> str:
        """Relative for the landing (its /api proxy forwards /api/v1/crm/* here, same origin);
        absolute for the dashboard."""
        path = f"/api/v1/crm/brands/{brand_id}/logo?v={etag or '0'}"
        if not absolute:
            return path
        return str(getattr(self._settings, "api_public_base_url", "") or "").rstrip("/") + path

    async def template(self) -> dict[str, Any]:
        """The form new pages copy: the dashboard's edited template, else the built-in one."""
        row = await self._needs.get_template(needs_form.TEMPLATE_KEY)
        if row and not needs_form.validate_doc(row.get("doc")):
            return {"doc": row["doc"], "revision": int(row["revision"]), "custom": True,
                    "updated_at": row.get("updated_at"), "updated_by": row.get("updated_by")}
        return {"doc": needs_form.default_template(), "revision": 0, "custom": False, "updated_at": None,
                "updated_by": None}

    async def _live_needs_page(self, page_hash: str) -> dict[str, Any]:
        if not HASH_RE.match(page_hash or ""):
            raise NeedsError("not_found")
        page = await self._repo.get_company_page(page_hash)
        if page is None or page.get("revoked_at") is not None or page.get("kind") != NEEDS:
            raise NeedsError("not_found")
        return page

    @staticmethod
    def form_of(page: dict[str, Any]) -> dict[str, Any]:
        doc = ((page.get("config") or {}).get("needs") or {}).get("form") or needs_form.default_template()
        return needs_form.live_form(doc)

    async def brand_for(self, company: str, *, created_by: str | None, slug: str | None = None) -> dict[str, Any]:
        slug = slug or slugify(company)
        brand = await self._needs.get_brand_by_slug(slug)
        if brand is None:
            brand = await self._needs.insert_brand(company=company, slug=slug, updated_by=created_by)
        return brand

    # ------------------------------------------------------------------ create

    async def create(self, *, bitrix_deal_id: int | None, company: str | None, created_by: str,
                     slug: str | None = None) -> dict[str, Any]:
        """A needs page for a deal (one live page per deal) or for a company without a deal."""
        deal = lead_row = None
        contact_name = None
        if bitrix_deal_id:
            existing = await self._repo.company_page_for_deal(int(bitrix_deal_id), NEEDS)
            if existing is not None:
                return existing
            if self._crm is None:
                raise NeedsError("crm_unavailable")
            deal = await self._crm.get(deal_ref(int(bitrix_deal_id)))
            if deal is None:
                raise NeedsError("deal_not_found")
            lead_row = await self._repo.get_lead_by_deal(int(bitrix_deal_id))
            if lead_row is None and int_id(deal.lead_id):
                lead_row = await self._repo.get_lead_by_bitrix(int(deal.lead_id))
            deal_company, contact_name = await self._pages._names(deal, lead_row)
            company = (company or "").strip() or deal_company
        company = (company or "").strip()
        if not company:
            raise NeedsError("company_required")
        rep = await self._pages._rep(deal.assignee_id if deal else None)
        template = await self.template()
        today = datetime.now(UTC).astimezone(self._calendar.tz).date()
        config = {
            "contact_name": contact_name,
            "quote_number": str(bitrix_deal_id or ""),
            "rep": rep,
            "issued_at": today.isoformat(),
            "needs": {"form": template["doc"], "copy": needs_form.default_copy(),
                      "template_revision": template["revision"]},
        }
        page_slug = clean_slug(slug) or slugify(company)
        brand = await self.brand_for(company, created_by=created_by, slug=page_slug)
        page_hash = new_hash()
        await self._repo.insert_company_page(
            page_hash=page_hash,
            kind=NEEDS,
            bitrix_deal_id=int(bitrix_deal_id) if bitrix_deal_id else None,
            lead_id=str(lead_row["lead_id"]) if lead_row else None,
            company=company,
            slug=page_slug,
            config=config,
            created_by=created_by,
        )
        await self._needs.set_page_brand(page_hash, str(brand["brand_id"]))
        page = await self._repo.get_company_page(page_hash)
        if page is None:
            raise NeedsError("not_found")
        if deal is not None:
            await self._pages._write_link(int(bitrix_deal_id), deal, page, created=True)  # type: ignore[arg-type]
        return page

    # ------------------------------------------------------------------ dashboard edits

    async def update(self, page_hash: str, *, company: str | None, copy: dict[str, Any] | None,
                     slug: str | None = None,
                     form: dict[str, Any] | None, rep: dict[str, Any] | None, brand_id: str | None,
                     base_revision: int) -> dict[str, Any]:
        page = await self._repo.get_company_page(page_hash)
        if page is None or page.get("revoked_at") is not None:
            raise NeedsError("not_found")
        config = dict(page.get("config") or {})
        if page["kind"] == NEEDS:
            needs = dict(config.get("needs") or {})
            if form is not None:
                issues = needs_form.validate_doc(form)
                if issues:
                    raise NeedsError("invalid", issues=[i.as_dict() for i in issues])
                needs["form"] = form
            if copy is not None:
                merged = needs_form.default_copy()
                merged.update({k: str(v)[:1000] for k, v in copy.items() if k in merged and v is not None})
                needs["copy"] = merged
            config["needs"] = needs
        elif form is not None or copy is not None:
            raise NeedsError("invalid", issues=[{"path": "/form", "message": "only needs pages have a form"}])
        if rep is not None:
            current = dict(config.get("rep") or {})
            current.update({k: (str(v).strip()[:200] or None) if v is not None else None
                            for k, v in rep.items() if k in ("name", "title", "phone", "whatsapp", "email", "label")})
            if "photo_url" in rep:
                photo = str(rep.get("photo_url") or "").strip()
                if photo and not (photo.startswith("https://") or (photo.startswith("/") and not photo.startswith("//"))):
                    raise NeedsError("invalid", issues=[{"path": "/rep/photo_url",
                                                        "message": "رابط الصورة يبدأ بـ https:// أو / (مسار في الموقع)"}])
                current["photo_url"] = photo[:500] or None
            config["rep"] = current
        name = (company or page["company"]).strip()[:200] or page["company"]
        if slug is not None and not clean_slug(slug):
            raise NeedsError("invalid", issues=[{"path": "/slug", "message": "الرابط المختصر: حروف إنجليزية وأرقام و -"}])
        new_slug = clean_slug(slug) or page["slug"]
        if brand_id is not None and await self._needs.get_brand(brand_id) is None:
            raise NeedsError("invalid", issues=[{"path": "/brand_id", "message": "unknown brand"}])
        revision = await self._needs.update_page(
            page_hash, company=name, slug=new_slug, config=config,
            brand_id=brand_id if brand_id is not None else (str(page["brand_id"]) if page.get("brand_id") else None),
            base_revision=base_revision,
        )
        if revision is None:
            current = await self._repo.get_company_page(page_hash)
            raise NeedsError("conflict", current_revision=int((current or {}).get("revision") or 0))
        return await self.admin_view(page_hash)

    async def admin_view(self, page_hash: str) -> dict[str, Any]:
        page = await self._repo.get_company_page(page_hash)
        if page is None:
            raise NeedsError("not_found")
        brand = await self._needs.get_brand(str(page["brand_id"])) if page.get("brand_id") else None
        out = {
            "hash": page["page_hash"],
            "kind": page["kind"],
            "company": page["company"],
            "slug": page["slug"],
            "bitrix_deal_id": page.get("bitrix_deal_id"),
            "url": self.url(page),
            "revision": int(page.get("revision") or 1),
            "revoked_at": page.get("revoked_at"),
            "views": page.get("views"),
            "rep": (page.get("config") or {}).get("rep") or {},
            "brand": self.brand_admin(brand),
            "needs": None,
        }
        if page["kind"] == NEEDS:
            needs = (page.get("config") or {}).get("needs") or {}
            out["needs"] = {"form": needs.get("form") or needs_form.default_template(),
                            "copy": {**needs_form.default_copy(), **(needs.get("copy") or {})}}
        return out

    def brand_admin(self, brand: dict[str, Any] | None) -> dict[str, Any] | None:
        if not brand:
            return None
        return {
            "brand_id": str(brand["brand_id"]),
            "company": brand["company"],
            "slug": brand["slug"],
            "website": brand.get("website"),
            "primary": brand.get("primary_hex"),
            "accent": brand.get("accent_hex"),
            "ink": brand.get("ink_hex"),
            "font": brand.get("font_key") or "mastery",
            "logo_url": self.logo_url(brand["brand_id"], brand.get("logo_etag"), absolute=True) if brand.get("logo_etag") else None,
            "revision": int(brand.get("revision") or 1),
            "updated_at": brand.get("updated_at"),
        }

    # ------------------------------------------------------------------ public

    async def public_view(self, page_hash: str) -> dict[str, Any] | None:
        """The company page payload plus ``brand`` (every kind) and ``needs`` (needs pages)."""
        view = await self._pages.public_view(page_hash)
        if view is None:
            return None
        page = await self._repo.get_company_page(page_hash)
        if page is None:
            return None
        if page["kind"] == NEEDS and not needs_on(self._settings):
            return None
        brand = await self._needs.get_brand(str(page["brand_id"])) if page.get("brand_id") else None
        view["brand"] = public_brand(brand, self.logo_url(brand["brand_id"], brand.get("logo_etag")) if brand else None)
        view["needs"] = None
        if page["kind"] == NEEDS:
            view["valid_until"] = None
            needs = (page.get("config") or {}).get("needs") or {}
            response = await self._needs.get_response(page_hash)
            view["needs"] = {
                "form": self.form_of(page),
                "copy": {**needs_form.default_copy(), **(needs.get("copy") or {})},
                "response": {
                    "answers": (response or {}).get("answers") or {},
                    "current_step": (response or {}).get("current_step"),
                    "status": (response or {}).get("status") or "new",
                    "revision": int((response or {}).get("revision") or 0),
                    "submitted_at": (response or {}).get("submitted_at"),
                },
            }
        return view

    @staticmethod
    def _respondent(answers: dict[str, Any]) -> tuple[str | None, str | None]:
        return answers.get("name") or None, answers.get("email") or None

    async def merge_draft(self, page_hash: str, *, patch: Any, cleared: Any, current_step: str | None,
                          source_ip: str | None) -> dict[str, Any]:
        """Several people fill one company's form: each browser sends only what it changed
        (``patch``, ``cleared`` ids) and gets back everyone's answers. No patch and no step change
        = a read (nothing is written)."""
        page = await self._live_needs_page(page_hash)
        doc = self.form_of(page)
        patch = patch if isinstance(patch, dict) else {}
        cleared = [key for key in cleared if isinstance(key, str)] if isinstance(cleared, list) else []
        current: int | None = 0
        for _ in range(4):
            stored = await self._needs.get_response(page_hash)
            # a sent form stays open: colleagues keep adding answers and can send again
            base = int(stored["revision"]) if stored else 0
            merged = dict((stored or {}).get("answers") or {})
            merged.update(patch)
            for key in cleared:
                merged.pop(key, None)
            cleaned, issues = needs_form.validate_answers(doc, merged, final=False)
            step = current_step or (stored or {}).get("current_step")
            if not patch and not cleared and step == (stored or {}).get("current_step"):
                return {"status": "unchanged", "revision": base, "answers": cleaned, "current_step": step, "issues": [],
                        "form_status": (stored or {}).get("status") or "draft"}
            name, email = self._respondent(cleaned)
            outcome, current = await self._needs.save_draft(
                page_hash, answers=cleaned, current_step=step, progress=needs_form.progress_pct(doc, cleaned),
                base_revision=base, respondent_name=name, respondent_email=email, source_ip=source_ip,
            )
            if outcome == "locked":
                raise NeedsError("locked")
            if outcome == "saved":
                return {"status": "saved", "revision": current, "answers": cleaned, "current_step": step,
                        "issues": [i.as_dict() for i in issues],
                        "form_status": (stored or {}).get("status") or "draft"}
        raise NeedsError("conflict", current_revision=current)

    async def save_draft(self, page_hash: str, *, answers: Any, current_step: str | None, base_revision: int,
                         source_ip: str | None) -> dict[str, Any]:
        page = await self._live_needs_page(page_hash)
        doc = self.form_of(page)
        cleaned, issues = needs_form.validate_answers(doc, answers, final=False)
        name, email = self._respondent(cleaned)
        outcome, revision = await self._needs.save_draft(
            page_hash, answers=cleaned, current_step=current_step, progress=needs_form.progress_pct(doc, cleaned),
            base_revision=base_revision, respondent_name=name, respondent_email=email, source_ip=source_ip,
        )
        if outcome == "locked":
            raise NeedsError("locked")
        if outcome == "conflict":
            raise NeedsError("conflict", current_revision=revision)
        return {"status": "saved", "revision": revision, "issues": [i.as_dict() for i in issues]}

    async def submit(self, page_hash: str, *, answers: Any, current_step: str | None,
                     source_ip: str | None) -> dict[str, Any]:
        page = await self._live_needs_page(page_hash)
        doc = self.form_of(page)
        cleaned, issues = needs_form.validate_answers(doc, answers, final=True)
        if issues:
            raise NeedsError("invalid", issues=[i.as_dict() for i in issues])
        name, email = self._respondent(cleaned)
        outcome = await self._needs.submit(
            page_hash, answers=cleaned, current_step=current_step, progress=needs_form.progress_pct(doc, cleaned),
            respondent_name=name, respondent_email=email, source_ip=source_ip,
        )
        return {"status": {"first": "submitted", "updated": "updated"}.get(outcome or "", "already_submitted"),
                "first": outcome == "first", "updated": outcome == "updated"}

    # ------------------------------------------------------------------ after submit

    async def notify(self, page_hash: str, *, update: bool = False) -> dict[str, Any]:
        """Once per submission: Bitrix note + task, emails, marketing signal. Best effort per channel.
        ``update`` (sent again after more answers): a deal note and the team email only."""
        if not await self._needs.mark_notified(page_hash):
            return {"status": "skipped"}
        page = await self._repo.get_company_page(page_hash)
        response = await self._needs.get_response(page_hash)
        if page is None or response is None:
            return {"status": "missing"}
        doc = self.form_of(page)
        answers = response.get("answers") or {}
        summary = needs_form.summary_text(doc, answers)
        done: dict[str, Any] = {"status": "sent", "crm": False, "emails": 0, "signal": False}
        deal_id = page.get("bitrix_deal_id")
        if deal_id and self._crm is not None:
            done["crm"] = await self._crm_note(page, int(deal_id), summary, update=update)
        done["emails"] = await self._emails(page, answers, doc, update=update)
        if not update:
            done["signal"] = await self._signal(page, answers)
        logger.info("crm_needs_submitted_notified", extra={"hash": page_hash, **done})
        return done

    async def _crm_note(self, page: dict[str, Any], deal_id: int, summary: str, *, update: bool = False) -> bool:
        ref = deal_ref(deal_id)
        try:
            if update:
                await self._crm.add_note(
                    ref, f"🔄 العميل حدّث إجابات نموذج تحليل الاحتياج بعد إرساله ({self.url(page)})\n\n{summary}"[:60000])
                return True
            await self._crm.add_note(ref, f"📋 العميل أرسل نموذج تحليل الاحتياج ({self.url(page)})\n\n{summary}"[:60000])
            deal = await self._crm.get(ref)
            responsible = int_id(deal.assignee_id) if deal else None
            if responsible:
                await self._crm.add_task(
                    TaskDraft(
                        title=f"راجع تحليل الاحتياج: {page['company']}",
                        description="أرسل العميل نموذج تحليل الاحتياج. راجع الإجابات في ملاحظة الصفقة أو لوحة التحكم، "
                                    "وأكّد موعد جلسة المناقشة (30 – 45 دقيقة).",
                        assignee_id=str(responsible),
                        deadline=self._calendar.add_business_hours(datetime.now(UTC), 8),
                        links=(ref,),
                    )
                )
            return True
        except Exception:  # noqa: BLE001
            logger.warning("crm_needs_note_failed", extra={"deal_id": deal_id})
            return False

    def _mailer_or_default(self):
        if self._mailer is None:
            from app.modules.messaging.application.services import NotificationService
            from app.modules.messaging.infrastructure.resend_adapter import ResendEmailSender

            self._mailer = NotificationService(ResendEmailSender(self._settings))
        return self._mailer

    async def _emails(self, page: dict[str, Any], answers: dict[str, Any], doc: dict[str, Any], *,
                      update: bool = False) -> int:
        from app.modules.sales.application.needs_emails import customer_email, team_email

        settings = self._settings
        rep = (page.get("config") or {}).get("rep") or {}
        team = [addr for addr in dict.fromkeys([
            rep.get("email"),
            getattr(settings, "crm_needs_notify_email", None) or getattr(settings, "crm_email_contact", None),
        ]) if addr]
        from app.modules.messaging.application import b2b_email

        outbound = [team_email(settings, page, answers, doc, to, self.url(page), update=update) for to in team]
        # Outside production the customer copy goes only to CRM_TEST_RECIPIENTS (like every customer email).
        if not update and answers.get("email") and b2b_email.recipient_allowed(settings, answers["email"]):
            outbound.append(customer_email(settings, page, answers, doc))
        sent = 0
        mailer = self._mailer_or_default()
        for email in outbound:
            try:
                await mailer.send(email)
                sent += 1
            except Exception:  # noqa: BLE001
                logger.warning("crm_needs_email_failed", extra={"hash": page["page_hash"]})
        return sent

    async def _signal(self, page: dict[str, Any], answers: dict[str, Any]) -> bool:
        lead = await self._repo.get_lead(str(page["lead_id"])) if page.get("lead_id") else None
        email = (lead or {}).get("email") or answers.get("email")
        if not email:
            return False
        await self._publish(
            VIEWED_EVENT,
            f"company_page:{page['page_hash']}:needs_submitted",
            {"email": email, "lead_id": str(page["lead_id"]) if page.get("lead_id") else None, "kind": NEEDS,
             "signal": "needs_submitted", "detail": "needs_page"},
        )
        return True

    # ------------------------------------------------------------------ dashboard: answers

    async def answers_view(self, page_hash: str) -> dict[str, Any]:
        page = await self._repo.get_company_page(page_hash)
        if page is None or page["kind"] != NEEDS:
            raise NeedsError("not_found")
        doc = self.form_of(page)
        response = await self._needs.get_response(page_hash)
        answers = (response or {}).get("answers") or {}
        return {
            "hash": page_hash,
            "company": page["company"],
            "status": (response or {}).get("status") or "new",
            "progress_pct": needs_form.progress_pct(doc, answers),
            "current_step": (response or {}).get("current_step"),
            "step": needs_form.step_position(doc, (response or {}).get("current_step")),
            "submitted_at": (response or {}).get("submitted_at"),
            "updated_at": (response or {}).get("updated_at"),
            "respondent_name": (response or {}).get("respondent_name"),
            "respondent_email": (response or {}).get("respondent_email"),
            "steps": needs_form.step_progress(doc, answers),
            "sections": [{"section": b["section"], "title": b["title"],
                          "items": [{"label": label, "value": text} for label, text in b["items"]]}
                         for b in needs_form.summary_sections(doc, answers)],
            "answers": answers,
        }

    async def export_report(self, page_hash: str, *, public: bool) -> dict[str, Any]:
        """Everything an export shows: every visible question (answered or not), progress, where a
        draft stopped, and the brand (colours + logo bytes). ``public`` = the company's own download:
        live pages only, kill switch respected, and only once something is saved."""
        if public:
            if not needs_on(self._settings):
                raise NeedsError("not_found")
            page = await self._live_needs_page(page_hash)
        else:
            page = await self._repo.get_company_page(page_hash)
            if page is None or page["kind"] != NEEDS:
                raise NeedsError("not_found")
        doc = self.form_of(page)
        response = await self._needs.get_response(page_hash) or {}
        if public and not response:
            raise NeedsError("not_found")
        answers = response.get("answers") or {}
        brand = await self._needs.get_brand(str(page["brand_id"])) if page.get("brand_id") else None
        logo = await self._needs.get_brand_logo(str(brand["brand_id"])) if brand and brand.get("logo_etag") else None
        return {
            "hash": page_hash,
            "slug": page.get("slug"),
            "company": page.get("company"),
            "status": response.get("status") or "new",
            "progress_pct": needs_form.progress_pct(doc, answers),
            "step": needs_form.step_position(doc, response.get("current_step")),
            "submitted_at": response.get("submitted_at"),
            "updated_at": response.get("updated_at"),
            "respondent_name": response.get("respondent_name") or answers.get("name"),
            "respondent_email": response.get("respondent_email") or answers.get("email"),
            "sections": needs_form.report_sections(doc, answers),
            "generated_at": datetime.now(UTC).astimezone(self._calendar.tz),
            "brand": {
                "primary": (brand or {}).get("primary_hex"),
                "ink": (brand or {}).get("ink_hex"),
                "logo": (logo[0], logo[1]) if logo else None,
            },
        }


__all__ = ["NeedsError", "NeedsPageService", "clean_slug", "needs_on"]
