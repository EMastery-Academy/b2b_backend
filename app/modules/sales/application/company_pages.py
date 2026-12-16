"""Personalized company pages: the price offer «عرض السعر» and the onboarding page.

A deal entering one of CRM_OFFER_PAGE_STAGES (draft proposal, sent) gets an offer page at
``{base}/{slug}/{hash}``; entering CRM_ONBOARDING_PAGE_STAGES (won) gets an onboarding page at
``{base}/{slug}/{hash}/onboarding``. The link is written into the deal (custom fields
``offer_url`` / ``onboarding_url``, i.e. CRM_OFFER_URL_FIELD / CRM_ONBOARDING_URL_FIELD on Bitrix)
and the proposal / welcome emails use it.

``ensure_for_deal`` is idempotent: one live page per deal and kind; a later call refreshes what the
page shows (users, years, rep discount from the deal fields) but keeps its link. Writing the link
back into the deal fires another deal webhook; that call finds the same link and writes nothing.

The landing (demo1 src/company/*) reads ``public_view`` and recalculates the quote live with the
same rules (domain/offer_pricing.py).

Ported from the B2C backend (crm/application/company_pages.py) onto the neutral ``CrmProvider``.
Marketing hears about pages through the outbox only: ``sales.company_page_linked`` (the contact's
offer / onboarding link, for ``{offer_url}`` / ``{onboarding_url}`` in automation emails) and
``sales.company_page_viewed`` (the ``offer_viewed`` intent signal).
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

from app.core.config import Settings
from app.modules.integrations.domain.models import (
    CrmRecord,
    CrmUser,
    CustomField,
    EntityKind,
    EntityRef,
    RecordChanges,
    TaskDraft,
)
from app.modules.sales.application.crm import custom_text, deal_ref, int_id
from app.modules.sales.domain.offer_pricing import (
    HASH_RE,
    end_of_day,
    new_hash,
    onboarding_phases,
    page_url,
    parse_rules,
    quote,
    slugify,
)
from app.platform.calendar import BusinessCalendar

if TYPE_CHECKING:
    from app.modules.sales.application.ports import CrmPort
    from app.modules.sales.infrastructure.repositories import CrmRepository

logger = logging.getLogger("app.crm.company_pages")

OFFER = "offer"
ONBOARDING = "onboarding"
NEEDS = "needs"  # «نموذج تحليل الاحتياج», made by hand (application/needs_pages.py), never by a stage
KINDS = (OFFER, ONBOARDING)

LINKED_EVENT = "sales.company_page_linked"
VIEWED_EVENT = "sales.company_page_viewed"

_URL_FIELD = {OFFER: CustomField.OFFER_URL, ONBOARDING: CustomField.ONBOARDING_URL, NEEDS: CustomField.NEEDS_URL}
_URL_SETTING = {OFFER: "crm_offer_url_field", ONBOARDING: "crm_onboarding_url_field", NEEDS: "crm_needs_url_field"}
_LABEL = {OFFER: "عرض السعر المخصص", ONBOARDING: "صفحة التهيئة المخصصة", NEEDS: "نموذج تحليل الاحتياج المخصص"}
_SEEN = {OFFER: "عرض السعر", ONBOARDING: "صفحة التهيئة", NEEDS: "نموذج تحليل الاحتياج"}


def pages_on(settings: Settings) -> bool:
    return bool(getattr(settings, "crm_enabled", False) and getattr(settings, "crm_company_pages_enabled", True))


def _stages(raw: str | None) -> set[str]:
    return {part.strip() for part in (raw or "").split(",") if part.strip()}


def page_base(settings: Settings, kind: str) -> str:
    """The site a kind of page lives on: needs pages on the business site, the rest on Sales Academy."""
    return settings.crm_needs_pages_base_url if kind == NEEDS else settings.crm_company_pages_base_url


def kind_for_stage(settings: Settings, stage_id: str | None) -> str | None:
    """Which page a deal in raw CRM stage ``stage_id`` needs (None: no page)."""
    if not stage_id:
        return None
    raw = str(stage_id)  # other pipelines prefix "C{n}:", so list those stages with the prefix
    for kind, stages in ((ONBOARDING, settings.crm_onboarding_page_stages), (OFFER, settings.crm_offer_page_stages)):
        if raw in _stages(stages):
            return kind
    return None


def _int(value: Any) -> int | None:
    try:
        text = str(value or "").strip()
        return int(float(text)) if text else None
    except ValueError:
        return None


def _float(value: Any) -> float | None:
    try:
        text = str(value or "").strip().rstrip("%")
        return float(text) if text else None
    except ValueError:
        return None


def _phone_digits(value: str | None) -> str | None:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if not digits:
        return None
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("05") and len(digits) == 10:
        digits = "966" + digits[1:]
    return digits


async def _publish(name: str, key: str, payload: dict[str, Any]) -> None:
    """Queue an outbox event for marketing. Best effort: a page never fails on it."""
    from app.platform import events as platform_events

    try:
        await platform_events.publish_now(platform_events.IntegrationEvent(name, key, payload))
    except Exception as exc:  # noqa: BLE001
        logger.warning("crm_company_page_publish_failed", extra={"event": name, "error": str(exc)[:200]})


class CompanyPageService:
    def __init__(self, repo: CrmRepository, crm: CrmPort | None, settings: Settings, publish=None) -> None:
        self._repo = repo
        self._crm = crm
        self._settings = settings
        self._calendar = BusinessCalendar()
        self._publish = publish or _publish  # injected by tests

    # ------------------------------------------------------------------ links

    def url(self, page: dict[str, Any]) -> str:
        return page_url(page_base(self._settings, page["kind"]), page["kind"], page["slug"], page["page_hash"])

    # ------------------------------------------------------------------ create / refresh

    async def on_deal_event(self, bitrix_deal_id: int, deal: CrmRecord | None = None) -> str | None:
        """CRM deal webhook: the page the deal's current stage needs (best effort, never raises)."""
        if not pages_on(self._settings) or self._crm is None:
            return None
        try:
            deal = deal if deal is not None else await self._crm.get(deal_ref(bitrix_deal_id))
            if deal is None:
                return None
            kind = kind_for_stage(self._settings, deal.status)
            if kind is None:
                return None
            page = await self.ensure_for_deal(int(bitrix_deal_id), kind, deal=deal)
            return page["page_hash"] if page else None
        except Exception:  # noqa: BLE001 - a page must never break deal routing
            logger.exception("crm_company_page_failed", extra={"deal_id": bitrix_deal_id})
            return None

    async def ensure_for_deal(
        self, bitrix_deal_id: int, kind: str, *, deal: CrmRecord | None = None, created_by: str = "crm"
    ) -> dict[str, Any] | None:
        if kind not in KINDS:
            raise ValueError(kind)
        if deal is None:
            if self._crm is None:
                return None
            deal = await self._crm.get(deal_ref(bitrix_deal_id))
        if deal is None:
            return None
        lead_row = await self._repo.get_lead_by_deal(int(bitrix_deal_id))
        if lead_row is None and int_id(deal.lead_id):
            lead_row = await self._repo.get_lead_by_bitrix(int(deal.lead_id))
        company, contact_name = await self._names(deal, lead_row)
        existing = await self._repo.company_page_for_deal(int(bitrix_deal_id), kind)
        offer_page = existing if kind == OFFER else await self._repo.company_page_for_deal(int(bitrix_deal_id), OFFER)
        config = await self._config(kind, deal, lead_row, contact_name, existing, offer_page)
        slug = slugify(company)
        if existing is None:
            page_hash = new_hash()
            await self._repo.insert_company_page(
                page_hash=page_hash,
                kind=kind,
                bitrix_deal_id=int(bitrix_deal_id),
                lead_id=str(lead_row["lead_id"]) if lead_row else None,
                company=company,
                slug=slug,
                config=config,
                created_by=created_by,
            )
            page = await self._repo.get_company_page(page_hash)
        else:
            if existing.get("config") != config or existing.get("company") != company or existing.get("slug") != slug:
                await self._repo.update_company_page(existing["page_hash"], company=company, slug=slug, config=config)
            page = await self._repo.get_company_page(existing["page_hash"])
        if page is None:
            return None
        await self._write_link(int(bitrix_deal_id), deal, page, created=existing is None)
        await self._announce(page, lead_row)
        return page

    async def _names(self, deal: CrmRecord, lead_row: dict[str, Any] | None) -> tuple[str, str | None]:
        company = (lead_row or {}).get("company")
        contact_name = (lead_row or {}).get("full_name")
        if not contact_name and int_id(deal.contact_id) and self._crm is not None:
            try:
                contact = await self._crm.get(EntityRef(EntityKind.CONTACT, str(deal.contact_id)))
                contact_name = (contact.full_name if contact else "") or None
            except Exception:  # noqa: BLE001
                contact_name = None
        return str(company or deal.title or "شركتكم").strip(), (contact_name or None)

    async def _config(
        self,
        kind: str,
        deal: CrmRecord,
        lead_row: dict[str, Any] | None,
        contact_name: str | None,
        existing: dict[str, Any] | None,
        offer_page: dict[str, Any] | None,
    ) -> dict[str, Any]:
        settings = self._settings
        rules = parse_rules(settings.crm_offer_rules)
        previous = (existing or {}).get("config") or {}
        offer_cfg = (offer_page or {}).get("config") or {}
        users = (
            _int(custom_text(deal, CustomField.OFFER_USERS))
            or _int(offer_cfg.get("users"))
            or _int((lead_row or {}).get("sales_employees"))
            or rules.min_users
        )
        users = max(rules.min_users, min(rules.max_users, users))
        years = _int(custom_text(deal, CustomField.OFFER_YEARS)) or _int(offer_cfg.get("years")) or 1
        if years not in {y for y, _ in rules.years}:
            years = 1
        discount = _float(custom_text(deal, CustomField.OFFER_DISCOUNT))
        if discount is None:
            discount = _float(offer_cfg.get("rep_discount_pct")) or 0.0
        discount = max(0.0, min(rules.rep_max_pct, discount))

        rep = await self._rep(deal.assignee_id)
        today = datetime.now(UTC).astimezone(self._calendar.tz).date()
        config: dict[str, Any] = {
            "users": users,
            "years": years,
            "rep_discount_pct": discount,
            "contact_name": contact_name,
            "quote_number": str(deal.ref.id or ""),
            "rep": rep,
            "issued_at": previous.get("issued_at") or today.isoformat(),
        }
        if kind == OFFER:
            issued = date.fromisoformat(config["issued_at"])
            valid = self._business_days(issued, settings.crm_offer_valid_business_days)
            config["valid_until"] = previous.get("valid_until") or end_of_day(valid, self._calendar.tz)
        else:
            config["won_at"] = previous.get("won_at") or today.isoformat()
        return config

    def _business_days(self, start: date, days: int) -> date:
        tz = self._calendar.tz
        moved = self._calendar.add_business_days(datetime(start.year, start.month, start.day, 12, tzinfo=tz), days)
        return moved.astimezone(tz).date()

    async def _rep(self, user_id: Any) -> dict[str, Any]:
        user: CrmUser | None = None
        if int_id(user_id) and self._crm is not None:
            try:
                user = await self._crm.get_user(str(user_id))
            except Exception:  # noqa: BLE001 - the rep card falls back to the team
                user = None
        phone = (user.phone if user else None) or None
        return {
            "name": ((user.name or "").strip() if user else "") or "فريق أكاديمية المبيعات",
            "title": "خبير المبيعات",
            "phone": phone,
            "whatsapp": _phone_digits(phone),
            "email": (user.email if user else None) or getattr(self._settings, "crm_email_contact", None),
        }

    async def _write_link(self, bitrix_deal_id: int, deal: CrmRecord, page: dict[str, Any], *, created: bool) -> None:
        if self._crm is None:
            return
        kind = page["kind"]
        url = self.url(page)
        ref = deal_ref(bitrix_deal_id)
        if getattr(self._settings, _URL_SETTING[kind], None) and custom_text(deal, _URL_FIELD[kind]) != url:
            try:
                await self._crm.update(ref, RecordChanges(custom={_URL_FIELD[kind].value: url}))
            except Exception:  # noqa: BLE001 - the field may not exist yet (run /admin/crm/setup/ensure)
                logger.warning("crm_company_page_link_write_failed", extra={"deal_id": bitrix_deal_id, "kind": kind})
        if created:
            label = _LABEL.get(kind, "الصفحة المخصصة")
            try:
                await self._crm.add_note(ref, f"🔗 {label} للعميل: {url}")
            except Exception:  # noqa: BLE001
                logger.warning("crm_company_page_comment_failed", extra={"deal_id": bitrix_deal_id})

    async def _announce(self, page: dict[str, Any], lead_row: dict[str, Any] | None) -> None:
        """Marketing keeps the contact's link (``{offer_url}`` / ``{onboarding_url}`` in its emails)."""
        email = (lead_row or {}).get("email")
        if not email:
            return
        await self._publish(
            LINKED_EVENT,
            f"company_page:{page['page_hash']}:linked:{page['slug']}",
            {
                "email": email,
                "lead_id": str(lead_row["lead_id"]) if lead_row and lead_row.get("lead_id") else None,
                "kind": page["kind"],
                "url": self.url(page),
                "company": page.get("company"),
            },
        )

    # ------------------------------------------------------------------ public

    async def public_view(self, page_hash: str) -> dict[str, Any] | None:
        """What the landing shows; None for an unknown or revoked page."""
        if not HASH_RE.match(page_hash or ""):
            return None
        page = await self._repo.get_company_page(page_hash)
        if page is None or page.get("revoked_at") is not None:
            return None
        cfg = page.get("config") or {}
        rules = parse_rules(self._settings.crm_offer_rules)
        users = int(cfg.get("users") or rules.min_users)
        years = int(cfg.get("years") or 1)
        view: dict[str, Any] = {
            "kind": page["kind"],
            "hash": page["page_hash"],
            "slug": page["slug"],
            "company": page["company"],
            "contact_name": cfg.get("contact_name"),
            "quote_number": cfg.get("quote_number"),
            "issued_at": cfg.get("issued_at"),
            "valid_until": cfg.get("valid_until") if page["kind"] == OFFER else None,
            "rep": cfg.get("rep") or {},
            "offer": {"users": users, "years": years, "rep_discount_pct": float(cfg.get("rep_discount_pct") or 0)},
            "quote": quote(users, years, float(cfg.get("rep_discount_pct") or 0), rules),
            "rules": rules.as_dict(),
            "catalog": None,
            "onboarding": None,
        }
        if page["kind"] == ONBOARDING:
            won = date.fromisoformat(str(cfg.get("won_at") or page["created_at"].date().isoformat()))
            view["onboarding"] = {
                "won_at": won.isoformat(),
                "phases": onboarding_phases(won, years, self._business_days),
                "template_url": "/onboarding/mastery-onboarding-data-template.xlsx",
                "cs": {
                    "name": "فريق نجاح العملاء",
                    "email": getattr(self._settings, "crm_email_contact", None),
                    "whatsapp": (cfg.get("rep") or {}).get("whatsapp"),
                },
            }
        return view

    async def viewed(self, page_hash: str) -> str:
        """A visit: counts it; the first one tells the rep (timeline note + task) and every visit
        of an offer page is an ``offer_viewed`` intent signal for the lead (marketing, via outbox)."""
        if not HASH_RE.match(page_hash or ""):
            return "ignored"
        page = await self._repo.get_company_page(page_hash)
        if page is None or page.get("revoked_at") is not None:
            return "ignored"
        first = await self._repo.record_company_page_view(page_hash)
        deal_id = page.get("bitrix_deal_id")
        if first and deal_id and self._crm is not None:
            what = _SEEN.get(page["kind"], "الصفحة المخصصة")
            ref = deal_ref(int(deal_id))
            try:
                await self._crm.add_note(ref, f"👀 العميل فتح {what} لأول مرة: {self.url(page)}")
                if page["kind"] == OFFER:
                    deal = await self._crm.get(ref)
                    responsible = int_id(deal.assignee_id) if deal else None
                    if responsible:
                        await self._crm.add_task(
                            TaskDraft(
                                title=f"العميل فتح العرض: {page['company']}",
                                description="فتح العميل صفحة عرض السعر المخصصة الآن. اتصل به وهو مهتم واسأله عن عدد المستخدمين والمدة المناسبة.",
                                assignee_id=str(responsible),
                                deadline=self._calendar.add_business_hours(datetime.now(UTC), 2),
                                links=(ref,),
                            )
                        )
            except Exception:  # noqa: BLE001
                logger.warning("crm_company_page_view_notify_failed", extra={"deal_id": deal_id})
        if page["kind"] == OFFER and page.get("lead_id"):
            await self._signal(page)
        return "first_view" if first else "viewed"

    async def _signal(self, page: dict[str, Any]) -> None:
        """``sales.company_page_viewed``: marketing scores ``offer_viewed`` (once per KSA day)."""
        try:
            lead = await self._repo.get_lead(str(page["lead_id"]))
        except Exception:  # noqa: BLE001
            logger.warning("crm_company_page_signal_failed", extra={"lead_id": str(page.get("lead_id"))})
            return
        email = (lead or {}).get("email")
        if not email:
            return
        today = datetime.now(UTC).astimezone(self._calendar.tz).date()
        await self._publish(
            VIEWED_EVENT,
            f"company_page:{page['page_hash']}:viewed:{today.isoformat()}",
            {
                "email": email,
                "lead_id": str(page["lead_id"]),
                "kind": page["kind"],
                "signal": "offer_viewed",
                "detail": "offer_page",
            },
        )

    # ------------------------------------------------------------------ email helpers

    async def links_for_deal(self, bitrix_deal_id: int) -> dict[str, Any]:
        """proposal_url / onboarding_url + the offer's quote, for the deal emails."""
        out: dict[str, Any] = {}
        offer = await self._repo.company_page_for_deal(int(bitrix_deal_id), OFFER)
        if offer:
            out["proposal_url"] = self.url(offer)
            out["offer_quote"] = (await self.public_view(offer["page_hash"]) or {}).get("quote")
        onboarding = await self._repo.company_page_for_deal(int(bitrix_deal_id), ONBOARDING)
        if onboarding:
            out["onboarding_url"] = self.url(onboarding)
        return out

    async def links_for_lead(self, lead_id: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for kind, key in ((OFFER, "offer_url"), (ONBOARDING, "onboarding_url")):
            page = await self._repo.company_page_for_lead(lead_id, kind)
            if page:
                out[key] = self.url(page)
        return out


__all__ = ["KINDS", "NEEDS", "OFFER", "ONBOARDING", "CompanyPageService", "kind_for_stage", "page_base", "pages_on"]
