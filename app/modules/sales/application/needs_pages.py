"""Company needs-analysis pages: «نموذج تحليل الاحتياج» as a co-branded, multi-step page.

    dashboard  POST /admin/crm/pages {kind: "needs", bitrix_deal_id? , company?}
        -> crm.company_pages (kind needs, /{slug}/{hash}/needs) with a copy of the form template,
           the page copy and the rep card; the company's brand (crm.company_brands) is shared by
           all of its pages; with a deal the link goes into UF_CRM_SA_NEEDS_URL + a deal note
    landing    GET  /crm/pages/{hash}                 -> brand + form (never anyone's answers)
               PUT  /crm/pages/{hash}/needs/draft     -> one person's working copy (autosave / read)
               POST /crm/pages/{hash}/needs/submit    -> required answers checked, stored as the
                                                         person's next version
    submit     -> every version: a deal note with the answers and an email to the rep
                  (+ CRM_NEEDS_NOTIFY_EMAIL); a person's first version also confirms to them; the
                  page's first version also makes the rep's task and the ``needs_submitted`` signal.

Several employees fill one page. Each browser holds a random ``respondent`` key (32 hex characters,
also the ``?r=`` of the personal link) and only ever reads its own answers. The dashboard groups
versions by the sender's email.

Pages are never made by a deal stage: the team decides which company gets one.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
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


RESPONDENT_RE = re.compile(r"^[0-9a-f]{32}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
MAX_PEOPLE = 200  # working copies on one page; the link is public, so it cannot grow without end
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
            view["needs"] = {
                "form": self.form_of(page),
                "copy": {**needs_form.default_copy(), **(needs.get("copy") or {})},
            }
        return view

    @staticmethod
    def _respondent(answers: dict[str, Any]) -> tuple[str | None, str | None]:
        return answers.get("name") or None, answers.get("email") or None

    @staticmethod
    def _key(respondent: Any) -> str:
        if not isinstance(respondent, str) or not RESPONDENT_RE.match(respondent):
            raise NeedsError("respondent_required")
        return respondent

    async def _my_versions(self, page_hash: str, stored: dict[str, Any] | None) -> list[dict[str, Any]]:
        if not stored or stored.get("status") != "submitted":
            return []
        return [{"version": v["version_no"], "submitted_at": v["submitted_at"]}
                for v in await self._needs.list_versions(page_hash) if v["response_id"] == stored["response_id"]]

    async def save_draft(self, page_hash: str, respondent: Any, *, patch: Any, cleared: Any, current_step: str | None,
                         source_ip: str | None) -> dict[str, Any]:
        """One person's working copy. The browser sends only what changed (``patch``, ``cleared``
        ids), so two tabs never overwrite each other, and gets its answers back. No patch and no step
        change = a read (nothing is written)."""
        page = await self._live_needs_page(page_hash)
        key = self._key(respondent)
        doc = self.form_of(page)
        patch = patch if isinstance(patch, dict) else {}
        cleared = [k for k in cleared if isinstance(k, str)] if isinstance(cleared, list) else []
        current = 0
        for _ in range(4):
            stored = await self._needs.get_response(page_hash, key)
            base = int(stored["revision"]) if stored else 0
            answers = {**((stored or {}).get("answers") or {}), **patch}
            for k in cleared:
                answers.pop(k, None)
            cleaned, issues = needs_form.validate_answers(doc, answers, final=False)
            step = current_step or (stored or {}).get("current_step")
            out = {"status": "unchanged", "revision": base, "answers": cleaned, "current_step": step, "issues": [],
                   "versions": await self._my_versions(page_hash, stored)}
            if not patch and not cleared and (stored is None or step == stored.get("current_step")):
                return out
            if stored is None and await self._needs.count_responses(page_hash) >= MAX_PEOPLE:
                raise NeedsError("too_many_people")
            name, email = self._respondent(cleaned)
            outcome, current = await self._needs.save_draft(
                page_hash, key, answers=cleaned, current_step=step, progress=needs_form.progress_pct(doc, cleaned),
                base_revision=base, respondent_name=name, respondent_email=email, source_ip=source_ip,
            )
            if outcome == "saved":
                return {**out, "status": "saved", "revision": current, "issues": [i.as_dict() for i in issues]}
        raise NeedsError("conflict", current_revision=current)

    async def submit(self, page_hash: str, respondent: Any, *, answers: Any, current_step: str | None,
                     source_ip: str | None) -> dict[str, Any]:
        """Stores the person's answers as their next version. Sending the same answers twice (a double
        click, a retry) is not a new version."""
        page = await self._live_needs_page(page_hash)
        key = self._key(respondent)
        doc = self.form_of(page)
        cleaned, issues = needs_form.validate_answers(doc, answers, final=True)
        if issues:
            raise NeedsError("invalid", issues=[i.as_dict() for i in issues])
        stored = await self._needs.get_response(page_hash, key)
        if stored:
            mine = [v for v in await self._needs.list_versions(page_hash) if v["response_id"] == stored["response_id"]]
            if mine and mine[0]["answers"] == cleaned:
                return {"status": "already_submitted", "version": mine[0]["version_no"], "version_id": None}
        # the working copy becomes exactly what is sent (also when no autosave reached us)
        await self.save_draft(page_hash, key, patch=cleaned, current_step=current_step, source_ip=source_ip,
                              cleared=[k for k in (stored or {}).get("answers") or {} if k not in cleaned])
        name, email = self._respondent(cleaned)
        version = await self._needs.add_version(
            page_hash, key, answers=cleaned, form=doc, progress=needs_form.progress_pct(doc, cleaned),
            respondent_name=name, respondent_email=email, source_ip=source_ip,
        )
        if version is None:
            raise NeedsError("not_found")
        return {"status": "submitted", "version": version["version_no"], "version_id": version["version_id"]}

    # ------------------------------------------------------------------ after submit

    async def notify(self, page_hash: str, version_id: str) -> dict[str, Any]:
        """Once per version: Bitrix note, emails; plus the task and marketing signal for the page's
        first version. Best effort per channel."""
        if not await self._needs.mark_notified(version_id):
            return {"status": "skipped"}
        page = await self._repo.get_company_page(page_hash)
        version = await self._needs.get_version(page_hash, version_id)
        if page is None or version is None:
            return {"status": "missing"}
        doc = version.get("form") or self.form_of(page)
        answers = version["answers"]
        first = len(await self._needs.list_versions(page_hash)) == 1
        done: dict[str, Any] = {"status": "sent", "crm": False, "emails": 0, "signal": False}
        deal_id = page.get("bitrix_deal_id")
        if deal_id and self._crm is not None:
            done["crm"] = await self._crm_note(page, int(deal_id), version, needs_form.summary_text(doc, answers), first=first)
        done["emails"] = await self._emails(page, version, doc)
        if first:
            done["signal"] = await self._signal(page, answers)
        logger.info("crm_needs_submitted_notified", extra={"hash": page_hash, **done})
        return done

    async def _crm_note(self, page: dict[str, Any], deal_id: int, version: dict[str, Any], summary: str, *,
                        first: bool) -> bool:
        ref = deal_ref(deal_id)
        try:
            who = version.get("respondent_name") or version.get("respondent_email") or "العميل"
            no = int(version["version_no"])
            title = f"📋 {who} أرسل نموذج تحليل الاحتياج" if no == 1 else f"🔄 {who} أرسل نسخة جديدة من نموذج تحليل الاحتياج"
            await self._crm.add_note(ref, f"{title} — نسخة {no} ({self.url(page)})\n\n{summary}"[:60000])
            if not first:
                return True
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

    def team_recipients(self, page: dict[str, Any]) -> list[str]:
        """Who is emailed every sent version: the page's rep, the team address and the manager."""
        settings = self._settings
        rep = (page.get("config") or {}).get("rep") or {}
        raw = [rep.get("email"),
               getattr(settings, "crm_needs_notify_email", None) or getattr(settings, "crm_email_contact", None),
               *str(getattr(settings, "crm_needs_manager_email", None) or "").split(",")]
        seen: dict[str, str] = {}
        for addr in raw:
            addr = str(addr or "").strip()
            if "@" in addr:
                seen.setdefault(addr.lower(), addr)
        return list(seen.values())

    def dashboard_url(self, page: dict[str, Any]) -> str:
        """The page's analytics in the admin dashboard (opening it is not counted as a customer open)."""
        base = str(getattr(self._settings, "crm_dashboard_base_url", "") or "").rstrip("/")
        return f"{base}/pages/{page['page_hash']}?tab=analytics" if base else self.url(page)

    def personal_url(self, page: dict[str, Any], respondent_key: str) -> str:
        """The page with one person's own answers, on any device."""
        return f"{self.url(page)}?r={respondent_key}"

    async def _emails(self, page: dict[str, Any], version: dict[str, Any], doc: dict[str, Any]) -> int:
        from app.modules.sales.application.needs_emails import customer_email, team_email

        settings = self._settings
        answers, no = version["answers"], int(version["version_no"])
        from app.modules.messaging.application import b2b_email

        outbound = [team_email(settings, page, answers, doc, to, self.dashboard_url(page), version=no)
                    for to in self.team_recipients(page)]
        # Outside production the customer copy goes only to CRM_TEST_RECIPIENTS (like every customer email).
        if no == 1 and answers.get("email") and b2b_email.recipient_allowed(settings, answers["email"]):
            mine = next((r for r in await self._needs.list_responses(page["page_hash"])
                         if r["response_id"] == version["response_id"]), None)
            outbound.append(customer_email(settings, page, answers, doc,
                                           self.personal_url(page, mine["respondent_key"]) if mine else None))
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

    async def _needs_page(self, page_hash: str) -> dict[str, Any]:
        page = await self._repo.get_company_page(page_hash)
        if page is None or page["kind"] != NEEDS:
            raise NeedsError("not_found")
        return page

    async def _selected(self, page: dict[str, Any], version_id: str | None, response_id: str | None,
                        responses: list[dict[str, Any]], versions: list[dict[str, Any]]) -> dict[str, Any]:
        """One set of answers with the form they were given to: a sent version, or a working copy.
        Neither given: the latest version, else the latest working copy, else nothing yet."""
        if any(value and not UUID_RE.match(value) for value in (version_id, response_id)):
            raise NeedsError("not_found")
        if response_id is None and (version_id or versions):
            version = await self._needs.get_version(page["page_hash"], version_id or versions[0]["version_id"])
            if version is None:
                raise NeedsError("not_found")
            return {"kind": "version", "id": version["version_id"], "version": int(version["version_no"]),
                    "status": "submitted", "doc": version.get("form") or self.form_of(page),
                    "answers": version["answers"], "current_step": None, "submitted_at": version["submitted_at"],
                    "updated_at": version["submitted_at"], "row": version}
        row = next((r for r in responses if response_id is None or r["response_id"] == response_id.lower()), None)
        if row is None and response_id:
            raise NeedsError("not_found")
        row = row or {}
        return {"kind": "draft" if row else None, "id": row.get("response_id"), "version": None,
                "status": "draft" if row else "new", "doc": self.form_of(page), "answers": row.get("answers") or {},
                "current_step": row.get("current_step"), "submitted_at": None, "updated_at": row.get("updated_at"),
                "row": row}

    def _people(self, page: dict[str, Any], responses: list[dict[str, Any]],
                versions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Everyone who filled the page, latest activity first: who they are, their versions (newest
        first) and the working copies that hold something not sent yet."""
        doc = self.form_of(page)
        people: dict[str, dict[str, Any]] = {}

        def person(row: dict[str, Any], at: Any) -> dict[str, Any]:
            answers = row["answers"]
            entry = people.setdefault(needs_form.person_key(row), {
                "id": row["response_id"], "name": None, "email": None, "phone": None, "job_title": None,
                "last_activity_at": at, "personal_url": None, "versions": [], "drafts": []})
            for field in ("name", "email", "phone", "job_title"):
                entry[field] = entry[field] or answers.get(field) or row.get(f"respondent_{field}")
            entry["last_activity_at"] = max(entry["last_activity_at"], at)
            return entry

        for v in versions:
            person(v, v["submitted_at"])["versions"].append(
                {"version_id": v["version_id"], "version": int(v["version_no"]), "submitted_at": v["submitted_at"],
                 "progress_pct": int(v.get("progress_pct") or 0)})
        for row in responses:
            entry = person(row, row["updated_at"])
            entry["personal_url"] = entry["personal_url"] or self.personal_url(page, row["respondent_key"])
            sent = next((v for v in versions if v["response_id"] == row["response_id"]), None)
            if sent is None or sent["answers"] != row["answers"]:
                entry["drafts"].append({"response_id": row["response_id"], "updated_at": row["updated_at"],
                                        "progress_pct": needs_form.progress_pct(doc, row["answers"]),
                                        "step": needs_form.step_position(doc, row.get("current_step"))})
        return sorted(people.values(), key=lambda p: p["last_activity_at"], reverse=True)

    async def answers_view(self, page_hash: str, *, version_id: str | None = None,
                           response_id: str | None = None) -> dict[str, Any]:
        """Who filled the page, and one version (or working copy) in full. A later version marks the
        answers that changed since that person's version before it."""
        page = await self._needs_page(page_hash)
        responses, versions = await self._needs.list_responses(page_hash), await self._needs.list_versions(page_hash)
        chosen = await self._selected(page, version_id, response_id, responses, versions)
        doc, answers, row = chosen["doc"], chosen["answers"], chosen["row"]
        before = None
        if row:
            mine = [v for v in versions if needs_form.person_key(v) == needs_form.person_key(row)]
            before = next((v for v in mine if chosen["version"] is None or v["version_no"] < chosen["version"]), None)
        sections = needs_form.report_sections(doc, answers)
        if before is not None:
            known = needs_form.question_map(doc)
            for block in sections:
                for item in block["items"]:
                    was = needs_form.answer_text(known[item["id"]], before["answers"])
                    if was != item["value"]:
                        item["changed"], item["previous"] = True, was
        people = self._people(page, responses, versions)
        return {
            "hash": page_hash,
            "company": page["company"],
            "people": people,
            "totals": {"people": len(people), "versions": len(versions),
                       "drafts": sum(len(p["drafts"]) for p in people)},
            "selected": {"kind": chosen["kind"], "id": chosen["id"], "version": chosen["version"],
                         "compared_to": before["version_no"] if before else None} if chosen["kind"] else None,
            "status": chosen["status"],
            "progress_pct": needs_form.progress_pct(needs_form.live_form(doc), answers),
            "current_step": chosen["current_step"],
            "step": needs_form.step_position(doc, chosen["current_step"]),
            "submitted_at": chosen["submitted_at"],
            "updated_at": chosen["updated_at"],
            **self._sender(chosen),
            "steps": needs_form.step_progress(needs_form.live_form(doc), answers),
            "sections": sections,
            "answers": answers,
        }

    async def analytics(self, page_hash: str, *, days: int = 30) -> dict[str, Any]:
        """The page in numbers: opens (total and per day), who started, who sent, every version and
        who is emailed when someone sends."""
        page = await self._needs_page(page_hash)
        responses, versions = await self._needs.list_responses(page_hash), await self._needs.list_versions(page_hash)
        people = self._people(page, responses, versions)
        tz = self._calendar.tz
        today = datetime.now(UTC).astimezone(tz).date()
        days = max(1, min(int(days), 90))
        calendar = [today - timedelta(days=offset) for offset in range(days - 1, -1, -1)]
        start = datetime(calendar[0].year, calendar[0].month, calendar[0].day, tzinfo=tz).astimezone(UTC)

        def local_day(value: Any):
            if value is None:
                return None
            value = value if value.tzinfo else value.replace(tzinfo=UTC)
            return value.astimezone(tz).date()

        opens = dict.fromkeys(calendar, 0)
        for at in await self._repo.company_page_view_times(page_hash, since=start.replace(tzinfo=None)):
            if local_day(at) in opens:
                opens[local_day(at)] += 1
        sends = dict.fromkeys(calendar, 0)
        for v in versions:
            if local_day(v["submitted_at"]) in sends:
                sends[local_day(v["submitted_at"])] += 1
        names = {v["version_id"]: p for p in people for v in p["versions"]}
        sent_people = [p for p in people if p["versions"]]
        total_opens = int(page.get("views") or 0)
        return {
            "hash": page_hash,
            "company": page["company"],
            "url": self.url(page),
            "created_at": page.get("created_at"),
            "revoked_at": page.get("revoked_at"),
            "opens": {
                "total": total_opens,
                "first_at": page.get("first_viewed_at"),
                "last_at": page.get("last_viewed_at"),
                # Opens are logged one by one since this date; older ones are only in the total.
                "daily_since": await self._repo.company_page_views_logged_since(page_hash),
            },
            "totals": {
                "opens": total_opens,
                "started": len(people),
                "sent": len(sent_people),
                "not_sent": len(people) - len(sent_people),
                "versions": len(versions),
                "drafts": sum(len(p["drafts"]) for p in people),
                "last_sent_at": versions[0]["submitted_at"] if versions else None,
            },
            "days": [d.isoformat() for d in calendar],
            "series": [{"key": "opens", "total": sum(opens.values()), "points": list(opens.values())},
                       {"key": "versions", "total": sum(sends.values()), "points": list(sends.values())}],
            "people": people,
            "versions": [{"version_id": v["version_id"], "version": int(v["version_no"]),
                          "submitted_at": v["submitted_at"], "progress_pct": int(v.get("progress_pct") or 0),
                          "name": (names.get(v["version_id"]) or {}).get("name") or v.get("respondent_name"),
                          "email": (names.get(v["version_id"]) or {}).get("email") or v.get("respondent_email"),
                          "job_title": (names.get(v["version_id"]) or {}).get("job_title"),
                          "team_notified": v.get("notified_at") is not None} for v in versions],
            "notify": self.team_recipients(page),
        }

    @staticmethod
    def _sender(chosen: dict[str, Any]) -> dict[str, Any]:
        answers, row = chosen["answers"], chosen["row"]
        return {
            "respondent_name": row.get("respondent_name") or answers.get("name"),
            "respondent_email": row.get("respondent_email") or answers.get("email"),
            "respondent_phone": answers.get("phone"),
            "respondent_job_title": answers.get("job_title"),
        }

    async def export_report(self, page_hash: str, *, version_id: str | None = None,
                            response_id: str | None = None) -> dict[str, Any]:
        """Everything an export shows of one version or working copy (default: the latest): the sender,
        every visible question (answered or not), progress and the brand (colours + logo bytes)."""
        page = await self._needs_page(page_hash)
        chosen = await self._selected(page, version_id, response_id, await self._needs.list_responses(page_hash),
                                      await self._needs.list_versions(page_hash))
        doc, answers = chosen["doc"], chosen["answers"]
        brand = await self._needs.get_brand(str(page["brand_id"])) if page.get("brand_id") else None
        logo = await self._needs.get_brand_logo(str(brand["brand_id"])) if brand and brand.get("logo_etag") else None
        return {
            "hash": page_hash,
            "slug": page.get("slug"),
            "company": page.get("company"),
            "status": chosen["status"],
            "version": chosen["version"],
            "progress_pct": needs_form.progress_pct(needs_form.live_form(doc), answers),
            "step": needs_form.step_position(doc, chosen["current_step"]),
            "submitted_at": chosen["submitted_at"],
            "updated_at": chosen["updated_at"],
            **self._sender(chosen),
            "sections": needs_form.report_sections(doc, answers),
            "generated_at": datetime.now(UTC).astimezone(self._calendar.tz),
            "brand": {
                "primary": (brand or {}).get("primary_hex"),
                "ink": (brand or {}).get("ink_hex"),
                "logo": (logo[0], logo[1]) if logo else None,
            },
        }


__all__ = ["NeedsError", "NeedsPageService", "clean_slug", "needs_on"]
