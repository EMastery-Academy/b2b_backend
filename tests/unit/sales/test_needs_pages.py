"""Company needs-analysis pages: the form rules (shared vectors with the landing), brands and the
page service (create, autosave, submit once, notify once)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.sales.domain import needs_form
from app.modules.sales.domain.company_brand import clean_hex, contrast, on_color, public_brand, sniff_image
from app.modules.sales.domain.offer_pricing import page_url

pytestmark = pytest.mark.anyio

VECTORS = Path(__file__).resolve().parents[2] / "fixtures" / "needs_form_vectors.json"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# --------------------------------------------------------------------------- form rules


def test_default_template_is_valid_and_follows_the_pdf() -> None:
    doc = needs_form.default_template()
    assert needs_form.validate_doc(doc) == []
    assert [s["section"] for s in doc["steps"]] == ["01", "01", "01", "01", "02", "03", "03", "04", "04", "05", "05"]
    assert doc["steps"][-2]["id"] == "s00" and doc["steps"][-2]["section_title"] == "معلومات ختامية"
    codes = [q.get("code") for q in needs_form.questions(doc) if q.get("code")]
    assert codes[:4] == ["1.1", "1.2", "1.3", "1.4"] and codes[-1] == "5.5" and len(codes) == len(set(codes))
    matrix = needs_form.question_map(doc)["q2_2"]
    assert matrix["max_essential"] == 5 and matrix["code"] == "2.3" and not any(r.get("star") for r in matrix["rows"])
    qmap = needs_form.question_map(doc)
    assert qmap["q2_go"]["code"] == "2.2" and "q2_5" not in qmap and "q2_6" not in qmap
    assert qmap["q1_10"]["required"] and qmap["q4_3"]["pick"] == 5 and qmap["q4_4"]["type"] == "multi"


def test_shared_vectors_match() -> None:
    data = json.loads(VECTORS.read_text())
    assert data["doc"] == needs_form.default_template(), "regenerate the vectors after editing the template"
    for case in data["cases"]:
        cleaned, issues = needs_form.validate_answers(data["doc"], case["answers"], final=case["final"])
        exp = case["expected"]
        assert cleaned == exp["cleaned"], case["name"]
        assert sorted({i.path for i in issues}) == exp["issues"], case["name"]
        assert needs_form.progress_pct(data["doc"], cleaned) == exp["progress_pct"], case["name"]
        qmap = needs_form.question_map(data["doc"])
        assert {q: needs_form.is_visible(qmap[q], cleaned) for q in exp["visible"]} == exp["visible"], case["name"]


def test_doc_validation_catches_editor_mistakes() -> None:
    doc = needs_form.default_template()
    doc["steps"][2]["questions"][0]["id"] = "q1_1"  # duplicate of step 0
    doc["steps"][2]["questions"][1]["options"] = []
    doc["steps"][4]["questions"][1]["show_if"] = {"q": "q5_1", "in": ["ceo"]}  # points forward
    doc["steps"][0]["section"] = "09"
    paths = {i.path for i in needs_form.validate_doc(doc)}
    assert {"/steps/2/questions/0/id", "/steps/2/questions/1/options", "/steps/4/questions/1/show_if",
            "/steps/0/section"} <= paths
    assert needs_form.validate_doc({"steps": []})[0].path == "/steps"


def test_hidden_question_is_never_required() -> None:
    doc = needs_form.default_template()
    needs_form.question_map(doc)["q1_1"]["hidden"] = True
    answers = {"company": "x", "sector": "y", "name": "n", "email": "a@b.co", "phone": "0551234567",
               "q1_10": "lt10", "q1_12": "no", "q2_1": "lt100", "q5_3": "x"}
    assert needs_form.validate_answers(doc, answers, final=True)[1] == []


def test_summary_is_readable_arabic() -> None:
    doc = needs_form.default_template()
    answers = {"q1_1": "gt3000", "q1_3": ["hr", "other"], "q1_3_other": "الاستدامة",
               "q2_2": {"upload": "essential", "sso": "desired"}, "q4_3": {"idp": 2, "gaps": 1}, "q1_12": "yes",
               "q1_17": 4}
    text = needs_form.summary_text(doc, answers)
    assert "1.1 إجمالي عدد الموظفين: أكثر من 3,000" in text
    assert "الموارد البشرية، أخرى: الاستدامة" in text
    assert "أساسي: رفع الدورات الداخلية الخاصة بالشركة | مرغوب: الدخول الموحد (SSO)" in text
    assert "1) قياس الفجوات" in text and text.index("1) قياس") < text.index("2) بناء")
    assert "4 / 5" in text


def test_needs_url_and_brand_helpers() -> None:
    assert page_url("https://b.x/", "needs", "sasco", "AbCdEfGhIjKl") == "https://b.x/sasco/AbCdEfGhIjKl/needs"
    assert clean_hex("009da0") == "#009DA0" and clean_hex("#12") is None and clean_hex("") is None
    assert on_color("#009DA0") in {"#FFFFFF", "#101828"} and on_color("#0E1020") == "#FFFFFF"
    assert contrast("#000000", "#FFFFFF") == 21.0
    assert sniff_image(b"\x89PNG\r\n\x1a\n....") == "image/png"
    assert sniff_image(b"<svg onload=alert(1)>") is None
    assert public_brand({"primary_hex": "#009DA0", "logo_etag": None}, "/logo")["logo_url"] is None


# --------------------------------------------------------------------------- service


class _Repo:
    def __init__(self) -> None:
        self.pages: dict[str, dict] = {}
        self.leads = {"L1": {"lead_id": "L1", "company": "ساسكو", "full_name": "سارة", "email": "lead@x.co"}}

    async def get_lead_by_deal(self, deal_id):
        return self.leads["L1"] if deal_id == 90 else None

    async def get_lead_by_bitrix(self, _):
        return None

    async def get_lead(self, lead_id):
        return self.leads.get(lead_id)

    async def company_page_for_deal(self, deal_id, kind):
        return next((p for p in self.pages.values()
                     if p["bitrix_deal_id"] == deal_id and p["kind"] == kind and not p["revoked_at"]), None)

    async def insert_company_page(self, *, page_hash, kind, bitrix_deal_id, lead_id, company, slug, config, created_by=None):
        self.pages[page_hash] = {"page_hash": page_hash, "kind": kind, "bitrix_deal_id": bitrix_deal_id,
                                 "lead_id": lead_id, "company": company, "slug": slug, "config": json.loads(json.dumps(config)),
                                 "revoked_at": None, "views": 0, "first_viewed_at": None, "brand_id": None,
                                 "revision": 1, "created_at": datetime.now(UTC)}

    async def get_company_page(self, page_hash):
        page = self.pages.get(page_hash)
        return json.loads(json.dumps(page, default=str)) | {"created_at": page["created_at"]} if page else None


class _Needs:
    def __init__(self, repo: _Repo) -> None:
        self.repo = repo
        self.brands: dict[str, dict] = {}
        self.responses: dict[str, dict] = {}
        self.template_row = None

    async def get_template(self, _):
        return self.template_row

    async def get_brand(self, brand_id):
        return self.brands.get(str(brand_id))

    async def get_brand_by_slug(self, slug):
        return next((b for b in self.brands.values() if b["slug"] == slug), None)

    async def insert_brand(self, *, company, slug, updated_by):
        brand = {"brand_id": f"B{len(self.brands) + 1}", "company": company, "slug": slug, "primary_hex": "#009DA0",
                 "accent_hex": None, "ink_hex": None, "font_key": None, "logo_etag": None, "revision": 1}
        self.brands[brand["brand_id"]] = brand
        return brand

    async def set_page_brand(self, page_hash, brand_id):
        self.repo.pages[page_hash]["brand_id"] = brand_id

    async def update_page(self, page_hash, *, company, slug, config, brand_id, base_revision):
        page = self.repo.pages[page_hash]
        if page["revision"] != base_revision:
            return None
        page.update(company=company, slug=slug, config=config, brand_id=brand_id, revision=page["revision"] + 1)
        return page["revision"]

    async def get_response(self, page_hash):
        row = self.responses.get(page_hash)
        return dict(row) if row else None

    async def save_draft(self, page_hash, *, answers, current_step, progress, base_revision, respondent_name,
                         respondent_email, source_ip):
        row = self.responses.get(page_hash)
        if row is None and base_revision == 0:
            self.responses[page_hash] = {"answers": answers, "current_step": current_step, "status": "draft",
                                         "revision": 1, "progress_pct": progress, "notified_at": None}
            return "saved", 1
        if row is None or row["revision"] != base_revision:
            return "conflict", row["revision"] if row else 0
        row.update(answers=answers, current_step=current_step, revision=row["revision"] + 1)
        return "saved", row["revision"]

    async def submit(self, page_hash, *, answers, current_step, progress, respondent_name, respondent_email, source_ip):
        row = self.responses.setdefault(page_hash, {"status": "draft", "revision": 0, "notified_at": None})
        if row["status"] == "submitted":
            row.update(answers=answers, revision=row["revision"] + 1, notified_at=None)
            return "updated"
        row.update(answers=answers, status="submitted", revision=row["revision"] + 1, submitted_at="now")
        return "first"

    async def mark_notified(self, page_hash):
        row = self.responses.get(page_hash)
        if not row or row["status"] != "submitted" or row["notified_at"]:
            return False
        row["notified_at"] = "now"
        return True


class _Bitrix:
    def __init__(self) -> None:
        self.deal = {"ID": "90", "STAGE_ID": "NEW", "TITLE": "ساسكو — منصة", "ASSIGNED_BY_ID": "14"}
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


class _Mailer:
    def __init__(self) -> None:
        self.sent: list = []

    async def send(self, email):
        self.sent.append(email)


def _settings(**over) -> SimpleNamespace:
    base = dict(
        crm_enabled=True, crm_company_pages_enabled=True, crm_needs_pages_enabled=True,
        crm_company_pages_base_url="https://business.sales.emasteryacademy.com", crm_offer_page_stages="UC_1S3V5Q",
        crm_onboarding_page_stages="WON", crm_offer_rules="", crm_offer_valid_business_days=5,
        crm_offer_users_field="UF_CRM_SA_OFFER_USERS", crm_offer_years_field="UF_CRM_SA_OFFER_YEARS",
        crm_offer_discount_field="UF_CRM_SA_OFFER_DISCOUNT", crm_offer_url_field="UF_CRM_SA_OFFER_URL",
        crm_onboarding_url_field="UF_CRM_SA_ONBOARDING_URL", crm_needs_url_field="UF_CRM_SA_NEEDS_URL",
        crm_needs_notify_email="team@x.co", crm_email_contact="business@x.co", api_public_base_url="https://api.b2b.x",
        environment="production", crm_test_recipients="", crm_email_from=None, notifications_from_email="no-reply@x.co",
        crm_email_from_name="Mastery", notifications_logo_url=None, notifications_base_url="https://x",
        invoice_website="https://x", support_from_email="support@x.co",
    )
    base.update(over)
    return SimpleNamespace(**base)


def _service(raw=None, settings=None, events=None, mailer=None):
    from app.modules.sales.application.needs_pages import NeedsPageService
    from tests.unit.sales.crm_fakes import bitrix

    settings = settings or _settings()
    repo = _Repo()
    needs = _Needs(repo)

    async def publish(name, key, payload):
        if events is not None:
            events.append((name, key, payload))

    crm = bitrix(raw, settings) if raw is not None else None
    return NeedsPageService(repo, needs, crm, settings, publish=publish, mailer=mailer), repo, needs


ANSWERS = {"company": "ساسكو", "sector": "محطات", "name": "سارة", "email": "sara@client.co", "phone": "+966551234567",
           "q1_1": "gt3000", "q1_10": "10_20", "q1_12": "no", "q5_3": "500 ألف – مليون ريال", "q2_1": "1001_5000", "q5_5": "الأحد 10 صباحاً"}


async def test_page_without_a_deal_gets_the_template_and_a_brand() -> None:
    service, repo, needs = _service()
    page = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    assert page["kind"] == "needs" and page["slug"] == "saskw" and page["bitrix_deal_id"] is None
    assert service.url(page).endswith(f"/saskw/{page['page_hash']}/needs")
    assert page["config"]["needs"]["form"] == needs_form.default_template()
    assert page["brand_id"] == "B1"
    again = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    assert again["brand_id"] == "B1" and len(needs.brands) == 1  # one brand per company

    view = await service.public_view(page["page_hash"])
    assert view["kind"] == "needs" and view["brand"]["primary"] == "#009DA0" and view["valid_until"] is None
    assert view["needs"]["response"] == {"answers": {}, "current_step": None, "status": "new", "revision": 0,
                                         "submitted_at": None}


async def test_admin_chosen_slug() -> None:
    from app.modules.sales.application.needs_pages import NeedsError

    service, _, needs = _service()
    page = await service.create(bitrix_deal_id=None, company="ساسكو", slug="SASCO", created_by="admin:a")
    assert page["slug"] == "sasco" and needs.brands["B1"]["slug"] == "sasco"
    view = await service.update(page["page_hash"], company=None, slug="sasco-tna", copy=None, form=None, rep=None,
                                brand_id=None, base_revision=1)
    assert view["slug"] == "sasco-tna"
    with pytest.raises(NeedsError):
        await service.update(page["page_hash"], company=None, slug="ساسكو", copy=None, form=None, rep=None,
                             brand_id=None, base_revision=2)


async def test_deal_page_is_linked_once_in_the_deal() -> None:
    crm = _Bitrix()
    service, repo, _ = _service(crm)
    page = await service.create(bitrix_deal_id=90, company=None, created_by="admin:a")
    again = await service.create(bitrix_deal_id=90, company=None, created_by="admin:a")
    assert page["page_hash"] == again["page_hash"] and len(repo.pages) == 1
    assert page["company"] == "ساسكو" and page["lead_id"] == "L1"
    assert crm.updates == [{"UF_CRM_SA_NEEDS_URL": service.url(page)}]
    assert len(crm.comments) == 1 and "نموذج تحليل الاحتياج" in crm.comments[0]


async def test_autosave_conflict_and_lock_after_submit() -> None:
    from app.modules.sales.application.needs_pages import NeedsError

    service, repo, needs = _service()
    page = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    h = page["page_hash"]
    first = await service.save_draft(h, answers={"company": "ساسكو", "q1_1": "nope"}, current_step="s01a",
                                     base_revision=0, source_ip="1.2.3.4")
    assert first["revision"] == 1 and first["issues"] == [{"path": "/answers/q1_1", "message": "اختيار غير موجود"}]
    assert needs.responses[h]["answers"] == {"company": "ساسكو"}  # the bad answer is dropped, not stored
    with pytest.raises(NeedsError) as stale:
        await service.save_draft(h, answers={}, current_step=None, base_revision=0, source_ip=None)
    assert stale.value.code == "conflict" and stale.value.current_revision == 1

    with pytest.raises(NeedsError) as missing:
        await service.submit(h, answers={"company": "ساسكو"}, current_step="s05", source_ip=None)
    assert missing.value.code == "invalid" and {"path": "/answers/email", "message": "هذا الحقل مطلوب"} in missing.value.issues

    assert (await service.submit(h, answers=ANSWERS, current_step="s05", source_ip=None))["first"] is True
    # the form stays open for colleagues: their saves land and a second submit is an update
    saved = await service.save_draft(h, answers={**ANSWERS, "q1_2": "one"}, current_step="s01a", base_revision=2,
                                     source_ip=None)
    assert saved["revision"] == 3 and needs.responses[h]["status"] == "submitted"
    again = await service.submit(h, answers={**ANSWERS, "q1_2": "one"}, current_step="review", source_ip=None)
    assert again == {"status": "updated", "first": False, "updated": True}


async def test_people_filling_one_form_never_overwrite_each_other() -> None:
    from app.modules.sales.application.needs_pages import NeedsError

    service, _, needs = _service()
    h = (await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a"))["page_hash"]
    hr = await service.merge_draft(h, patch={"company": "ساسكو", "q1_1": "gt3000"}, cleared=None,
                                   current_step="s01a", source_ip=None)
    assert hr["status"] == "saved" and hr["answers"] == {"company": "ساسكو", "q1_1": "gt3000"}
    # a colleague in another browser (stale page, never saw HR's answers) only sends what they changed
    it = await service.merge_draft(h, patch={"q2_1": "100_500", "q1_1": "lt100"}, cleared=["company"],
                                   current_step="s02a", source_ip=None)
    assert it["answers"] == {"q1_1": "lt100", "q2_1": "100_500"} and it["current_step"] == "s02a"
    # a read (no patch): nothing written, everyone's answers back
    read = await service.merge_draft(h, patch={}, cleared=[], current_step=None, source_ip=None)
    assert read["status"] == "unchanged" and read["revision"] == it["revision"] == needs.responses[h]["revision"]
    assert read["answers"] == it["answers"]
    bad = await service.merge_draft(h, patch={"q1_2": "nope", "q4_4": "development"}, cleared=None,
                                    current_step=None, source_ip=None)
    assert bad["issues"] == [{"path": "/answers/q1_2", "message": "اختيار غير موجود"}]
    assert bad["answers"]["q4_4"] == ["development"] and "q1_2" not in bad["answers"]
    await service.submit(h, answers={**ANSWERS, **bad["answers"]}, current_step="review", source_ip=None)
    # one person sending the form does not end it for the others
    later = await service.merge_draft(h, patch={"q1_2": "one"}, cleared=None, current_step=None, source_ip=None)
    assert later["answers"]["q1_2"] == "one" and needs.responses[h]["status"] == "submitted"
    assert later["form_status"] == "submitted" and hr["form_status"] == "draft"


async def test_submit_notifies_rep_customer_and_marketing_once() -> None:
    crm, events, mailer = _Bitrix(), [], _Mailer()
    service, repo, _ = _service(crm, events=events, mailer=mailer)
    page = await service.create(bitrix_deal_id=90, company=None, created_by="admin:a")
    h = page["page_hash"]
    await service.submit(h, answers=ANSWERS, current_step="s05", source_ip=None)
    done = await service.notify(h)
    assert done == {"status": "sent", "crm": True, "emails": 3, "signal": True}
    assert "📋 العميل أرسل نموذج تحليل الاحتياج" in crm.comments[-1] and "1.1 إجمالي عدد الموظفين" in crm.comments[-1]
    assert len(crm.tasks) == 1
    assert sorted(e.to for e in mailer.sent) == ["rep@x.y", "sara@client.co", "team@x.co"]
    assert events[-1][2]["signal"] == "needs_submitted" and events[-1][2]["email"] == "lead@x.co"
    assert (await service.notify(h))["status"] == "skipped"

    # a colleague adds answers and sends again: the rep hears about it, without a second task or customer copy
    mailer.sent.clear()
    assert (await service.submit(h, answers={**ANSWERS, "q1_2": "one"}, current_step="review", source_ip=None))["updated"]
    update = await service.notify(h, update=True)
    assert update == {"status": "sent", "crm": True, "emails": 2, "signal": False}
    assert "🔄 العميل حدّث إجابات" in crm.comments[-1] and len(crm.tasks) == 1
    assert sorted(e.to for e in mailer.sent) == ["rep@x.y", "team@x.co"]
    assert all(e.subject.startswith("تحديث تحليل الاحتياج") for e in mailer.sent)


async def test_customer_copy_respects_test_recipients_outside_production() -> None:
    mailer = _Mailer()
    service, _, _ = _service(settings=_settings(environment="development", crm_test_recipients="qa@x.co"), mailer=mailer)
    page = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    await service.submit(page["page_hash"], answers=ANSWERS, current_step="s05", source_ip=None)
    await service.notify(page["page_hash"])
    assert "sara@client.co" not in [e.to for e in mailer.sent]


async def test_dashboard_edits_are_validated_and_revisioned() -> None:
    from app.modules.sales.application.needs_pages import NeedsError

    service, repo, _ = _service()
    page = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    h = page["page_hash"]
    form = needs_form.default_template()
    form["steps"][0]["questions"][1]["hidden"] = True
    view = await service.update(h, company=None, copy={"hero_title": "تحليل احتياج ساسكو", "bogus": "x"}, form=form,
                                rep={"name": "ابراهيم"}, brand_id=None, base_revision=1)
    assert view["revision"] == 2 and view["needs"]["copy"]["hero_title"] == "تحليل احتياج ساسكو"
    assert "bogus" not in view["needs"]["copy"] and view["rep"]["name"] == "ابراهيم"
    assert view["brand"]["brand_id"] == "B1"
    with pytest.raises(NeedsError) as conflict:
        await service.update(h, company=None, copy=None, form=None, rep=None, brand_id=None, base_revision=1)
    assert conflict.value.code == "conflict" and conflict.value.current_revision == 2
    broken = needs_form.default_template()
    broken["steps"][0]["title"] = ""
    with pytest.raises(NeedsError) as invalid:
        await service.update(h, company=None, copy=None, form=broken, rep=None, brand_id=None, base_revision=2)
    assert invalid.value.issues[0]["path"] == "/steps/0/title"


async def test_kill_switch_hides_needs_pages_only() -> None:
    service, repo, _ = _service(settings=_settings(crm_needs_pages_enabled=False))
    page = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    assert await service.public_view(page["page_hash"]) is None


def test_routes_exist() -> None:
    from app.main import app

    paths = app.openapi()["paths"]
    for path in ("/api/v1/crm/pages/{page_hash}/needs/draft", "/api/v1/crm/pages/{page_hash}/needs/submit",
                 "/api/v1/crm/brands/{brand_id}/logo", "/api/v1/admin/crm/pages/{page_hash}/config",
                 "/api/v1/admin/crm/pages/{page_hash}/needs", "/api/v1/admin/crm/brands/{brand_id}/logo",
                 "/api/v1/admin/crm/needs/template"):
        assert path in paths, path


async def test_rep_card_photo_and_heading() -> None:
    from app.modules.sales.application.needs_pages import NeedsError

    service, _, _ = _service()
    page = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    view = await service.update(page["page_hash"], company=None, slug=None, copy=None, form=None, brand_id=None,
                                rep={"name": "ابراهيم حجازي", "email": "ebrahim@emasteryacademy.com",
                                     "label": "تواصل مع مدير العمليات في ماستري", "photo_url": "/team/ebrahim-hegazi.webp"},
                                base_revision=1)
    assert view["rep"]["photo_url"] == "/team/ebrahim-hegazi.webp" and view["rep"]["label"].startswith("تواصل")
    for bad in ("javascript:alert(1)", "//evil.example/x.png", "http://x.co/a.png"):
        with pytest.raises(NeedsError):
            await service.update(page["page_hash"], company=None, slug=None, copy=None, form=None, brand_id=None,
                                 rep={"photo_url": bad}, base_revision=2)
