"""Personalized company pages: pricing (shared vectors with demo1), slugs and the page service."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.sales.domain.offer_pricing import (
    HASH_RE,
    OfferRules,
    new_hash,
    onboarding_phases,
    page_url,
    parse_rules,
    quote,
    slugify,
)
from tests.unit.sales.crm_fakes import bitrix

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


VECTORS = Path(__file__).resolve().parents[2] / "fixtures" / "offer_pricing_vectors.json"


def test_pdf_quote_is_reproduced() -> None:
    # «مختبرات الدقة العالية» quote 4111: 15 users x 1188, 20% off, 15% VAT -> 16,395 SAR.
    q = quote(15, 1, 0, OfferRules())
    assert (q["gross"], q["pct"], q["discount"], q["net"], q["vat"]) == (17820, 20, 3564, 14256, 2138.4)
    assert q["total"] == 16394.4 and q["total_display"] == 16395 and q["per_user_month"] == 79.2


def test_shared_vectors() -> None:
    data = json.loads(VECTORS.read_text())
    rules = parse_rules(data["rules"])
    for case in data["cases"]:
        got = quote(case["users"], case["years"], case["rep_discount_pct"], rules)
        for key, value in case["expected"].items():
            assert got[key] == pytest.approx(value), (case, key)


def test_discount_is_capped_and_rep_discount_limited() -> None:
    rules = OfferRules()
    assert quote(500, 3, 50, rules)["pct"] == 40
    assert quote(15, 1, 50, rules)["rep_pct"] == 10
    assert quote(4, 1, 0, rules)["pct"] == 0  # below the first tier


def test_rules_fall_back_on_bad_json() -> None:
    assert parse_rules("not json") == OfferRules()
    custom = parse_rules('{"unit_price": 1000, "tiers": [{"min": 1, "pct": 5}]}')
    assert custom.unit_price == 1000 and custom.tiers == ((1, 5.0),) and custom.vat_pct == 15


def test_slugs_and_hashes() -> None:
    assert slugify("مختبرات الدقة العاليه") == "mkhtbrat-aldqa-alaalyh"
    assert slugify("شركة Acme Trading") == "acme-trading"
    assert slugify("") == "company" and slugify("!!!") == "company"
    h = new_hash()
    assert HASH_RE.match(h) and h != new_hash()
    assert page_url("https://x.y/", "onboarding", "acme", h) == f"https://x.y/acme/{h}/onboarding"


def test_onboarding_phases_follow_the_package() -> None:
    from datetime import date, timedelta

    def add_bd(day: date, n: int) -> date:  # Sunday-Thursday week
        while n:
            day += timedelta(days=1)
            if day.weekday() not in (4, 5):
                n -= 1
        return day

    phases = onboarding_phases(date(2026, 12, 8), 1, add_bd)
    assert [p["key"] for p in phases] == ["contracting", "tna", "design", "launch", "review"]
    design = phases[2]
    assert add_bd(date.fromisoformat(design["start"]), 2) == date.fromisoformat(design["end"])  # 3 working days
    assert phases[-1]["end"] == "2027-12-08"


# --------------------------------------------------------------------------- service


class _Repo:
    def __init__(self) -> None:
        self.pages: dict[str, dict] = {}
        self.leads = {"L1": {"lead_id": "L1", "company": "مختبرات الدقة العالية", "full_name": "أحمد سالم",
                             "sales_employees": 15, "email": "a@b.c"}}

    async def get_lead_by_deal(self, deal_id):
        return self.leads["L1"] if deal_id == 77 else None

    async def get_lead_by_bitrix(self, _):
        return None

    async def get_lead(self, lead_id):
        return self.leads.get(lead_id)

    async def company_page_for_deal(self, deal_id, kind):
        return next((p for p in self.pages.values() if p["bitrix_deal_id"] == deal_id and p["kind"] == kind and not p["revoked_at"]), None)

    async def company_page_for_lead(self, lead_id, kind):
        return next((p for p in self.pages.values() if p["lead_id"] == lead_id and p["kind"] == kind), None)

    async def insert_company_page(self, *, page_hash, kind, bitrix_deal_id, lead_id, company, slug, config, created_by=None):
        self.pages[page_hash] = {"page_hash": page_hash, "kind": kind, "bitrix_deal_id": bitrix_deal_id, "lead_id": lead_id,
                                 "company": company, "slug": slug, "config": dict(config), "revoked_at": None, "views": 0,
                                 "first_viewed_at": None, "created_at": datetime.now(UTC)}

    async def update_company_page(self, page_hash, *, company, slug, config):
        self.pages[page_hash].update(company=company, slug=slug, config=dict(config))

    async def get_company_page(self, page_hash):
        page = self.pages.get(page_hash)
        return dict(page) if page else None

    async def record_company_page_view(self, page_hash):
        page = self.pages[page_hash]
        page["views"] += 1
        first = page["first_viewed_at"] is None
        page["first_viewed_at"] = page["first_viewed_at"] or datetime.now(UTC)
        return first


class _Bitrix:
    """Raw Bitrix REST fake; tests wrap it in the real provider (crm_fakes.bitrix)."""

    def __init__(self, deal: dict) -> None:
        self.deal = deal
        self.updates: list[dict] = []
        self.comments: list[str] = []
        self.tasks: list[dict] = []

    async def get_deal(self, _):
        return dict(self.deal)

    async def update_deal(self, _, fields):
        self.updates.append(fields)
        self.deal.update(fields)

    async def add_comment(self, *, entity_type, entity_id, text):
        self.comments.append(text)
        return 1

    async def add_task(self, **kwargs):
        self.tasks.append(kwargs)
        return 1

    async def get_contact(self, _):
        return None

    async def get_user(self, _):
        return {"ID": "14", "NAME": "ابراهيم", "LAST_NAME": "حجازي", "WORK_PHONE": "0551234567", "EMAIL": "rep@x.y"}


def _settings(**over) -> SimpleNamespace:
    base = dict(
        crm_enabled=True, crm_company_pages_enabled=True, crm_company_pages_base_url="https://business.sales.emasteryacademy.com",
        crm_offer_page_stages="PREPAYMENT_INVOICE,UC_1S3V5Q", crm_onboarding_page_stages="WON", crm_offer_rules="",
        crm_offer_valid_business_days=5, crm_offer_users_field="UF_CRM_SA_OFFER_USERS",
        crm_offer_years_field="UF_CRM_SA_OFFER_YEARS", crm_offer_discount_field="UF_CRM_SA_OFFER_DISCOUNT",
        crm_offer_url_field="UF_CRM_SA_OFFER_URL", crm_onboarding_url_field="UF_CRM_SA_ONBOARDING_URL",
        crm_email_contact="business@emasteryacademy.com", crm_marketing_automations_enabled=False,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _service(repo, raw, settings=None, events=None):
    """The real page service over the real Bitrix provider wrapping the raw fake."""
    from app.modules.sales.application.company_pages import CompanyPageService

    settings = settings or _settings()

    async def publish(name, key, payload):
        if events is not None:
            events.append((name, key, payload))

    return CompanyPageService(repo, bitrix(raw, settings), settings, publish=publish)


async def test_offer_page_is_created_once_and_linked_in_the_deal() -> None:
    repo, crm, events = _Repo(), _Bitrix({"ID": "77", "STAGE_ID": "UC_1S3V5Q", "TITLE": "صفقة", "ASSIGNED_BY_ID": "14",
                                          "UF_CRM_SA_OFFER_USERS": "15", "UF_CRM_SA_OFFER_DISCOUNT": ""}), []
    service = _service(repo, crm, events=events)
    first = await service.on_deal_event(77)
    again = await service.on_deal_event(77)  # the link write-back fires another webhook
    assert first and first == again and len(repo.pages) == 1
    page = repo.pages[first]
    url = f"https://business.sales.emasteryacademy.com/mkhtbrat-aldqa-alaalya/{first}"
    assert page["slug"] == "mkhtbrat-aldqa-alaalya" and crm.updates == [{"UF_CRM_SA_OFFER_URL": url}]
    assert len(crm.comments) == 1 and url in crm.comments[0]
    assert page["config"]["rep"]["whatsapp"] == "966551234567" and page["config"]["users"] == 15
    assert page["config"]["rep"]["name"] == "ابراهيم حجازي" and page["config"]["quote_number"] == "77"
    # marketing gets the contact's link through the outbox (same key on a refresh: one delivery)
    linked = [e for e in events if e[0] == "sales.company_page_linked"]
    assert linked and {e[1] for e in linked} == {f"company_page:{first}:linked:mkhtbrat-aldqa-alaalya"}
    assert linked[0][2] == {"email": "a@b.c", "lead_id": "L1", "kind": "offer", "url": url, "company": "مختبرات الدقة العالية"}

    view = await service.public_view(first)
    assert view["company"] == "مختبرات الدقة العالية" and view["quote"]["total_display"] == 16395
    assert view["valid_until"] and view["onboarding"] is None and "page_id" not in view

    crm.deal["UF_CRM_SA_OFFER_USERS"] = "50"  # the rep changes the seats: same link, new numbers
    await service.on_deal_event(77)
    assert len(repo.pages) == 1 and (await service.public_view(first))["offer"]["users"] == 50


async def test_won_deal_gets_an_onboarding_page_with_the_offer_terms() -> None:
    repo, crm = _Repo(), _Bitrix({"ID": "77", "STAGE_ID": "UC_1S3V5Q", "TITLE": "صفقة", "UF_CRM_SA_OFFER_USERS": "20",
                                  "UF_CRM_SA_OFFER_YEARS": "2"})
    service = _service(repo, crm)
    await service.on_deal_event(77)
    crm.deal.update(STAGE_ID="WON", UF_CRM_SA_OFFER_USERS="", UF_CRM_SA_OFFER_YEARS="")
    onboarding = await service.on_deal_event(77)
    view = await service.public_view(onboarding)
    assert view["kind"] == "onboarding" and view["offer"]["users"] == 20 and view["offer"]["years"] == 2
    assert [p["key"] for p in view["onboarding"]["phases"]][0] == "contracting"
    links = await service.links_for_deal(77)
    assert links["onboarding_url"].endswith(f"/{onboarding}/onboarding") and links["offer_quote"]["users"] == 20
    assert crm.updates[-1] == {"UF_CRM_SA_ONBOARDING_URL": links["onboarding_url"]}
    assert set(await service.links_for_lead("L1")) == {"offer_url", "onboarding_url"}


async def test_other_stages_and_disabled_flag_do_nothing() -> None:
    repo, crm = _Repo(), _Bitrix({"ID": "77", "STAGE_ID": "NEW"})
    assert await _service(repo, crm).on_deal_event(77) is None
    crm.deal["STAGE_ID"] = "C2:WON"  # another pipeline's won stage
    assert await _service(repo, crm).on_deal_event(77) is None
    crm.deal["STAGE_ID"] = "WON"
    assert await _service(repo, crm, _settings(crm_company_pages_enabled=False)).on_deal_event(77) is None
    assert await _service(repo, crm, _settings(crm_enabled=False)).on_deal_event(77) is None
    assert repo.pages == {}


async def test_first_view_tells_the_rep_once_and_signals_marketing() -> None:
    repo, crm, events = _Repo(), _Bitrix({"ID": "77", "STAGE_ID": "UC_1S3V5Q", "TITLE": "صفقة", "ASSIGNED_BY_ID": "14"}), []
    service = _service(repo, crm, events=events)
    page_hash = await service.on_deal_event(77)
    assert await service.viewed(page_hash) == "first_view"
    assert await service.viewed(page_hash) == "viewed"
    assert len(crm.tasks) == 1 and crm.tasks[0]["bindings"] == ["D_77"] and crm.tasks[0]["responsible_id"] == 14
    assert sum("فتح" in c for c in crm.comments) == 1
    viewed = [e for e in events if e[0] == "sales.company_page_viewed"]
    assert len(viewed) == 2 and len({e[1] for e in viewed}) == 1  # one outbox key per page and KSA day
    assert viewed[0][2]["signal"] == "offer_viewed" and viewed[0][2]["email"] == "a@b.c"
    assert await service.viewed("bad") == "ignored" and await service.public_view("zzzzzzzzzzzz") is None


async def test_revoked_page_is_gone() -> None:
    repo, crm = _Repo(), _Bitrix({"ID": "77", "STAGE_ID": "UC_1S3V5Q", "TITLE": "صفقة"})
    service = _service(repo, crm)
    page_hash = await service.on_deal_event(77)
    repo.pages[page_hash]["revoked_at"] = datetime.now(UTC)
    assert await service.public_view(page_hash) is None and await service.viewed(page_hash) == "ignored"


def test_offer_viewed_scores_intent() -> None:
    from app.modules.marketing.domain.intent import points_for

    assert points_for("offer_viewed") == 15


def test_company_page_events_reach_marketing() -> None:
    from app.platform.events import subscriptions
    from app.platform.webhooks import SUBSCRIBER as WEBHOOKS

    routes = subscriptions()
    assert routes["sales.company_page_linked"] == ("app.modules.marketing.application.mirror:on_company_page_linked", WEBHOOKS)
    assert routes["sales.company_page_viewed"] == ("app.modules.marketing.application.mirror:on_company_page_viewed", WEBHOOKS)


def test_routes_keep_the_b2c_paths() -> None:
    from app.modules.sales.presentation.admin_router import router as admin_router
    from app.modules.sales.presentation.router import router as public_router

    paths = {(m, r.path) for router in (public_router, admin_router) for r in router.routes for m in r.methods}
    for method, path in (
        ("GET", "/crm/pages/{page_hash}"),
        ("POST", "/crm/pages/{page_hash}/view"),
        ("GET", "/admin/crm/pages"),
        ("POST", "/admin/crm/pages"),
        ("POST", "/admin/crm/pages/{page_hash}/revoke"),
    ):
        assert (method, path) in paths, path
