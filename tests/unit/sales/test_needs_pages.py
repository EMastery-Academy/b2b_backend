"""Company needs-analysis pages: the form rules (shared vectors with the landing), brands and the
page service (create, autosave, submit once, notify once)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.modules.sales.domain import needs_form
from app.modules.sales.domain.company_brand import clean_hex, contrast, on_color, public_brand, sniff_image
from app.modules.sales.domain.offer_pricing import page_url
from tests.unit.sales.needs_answers import full_answers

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
    assert [s["id"] for s in doc["steps"]][-2:] == ["s00", "s05"]  # who is filling it: in the closing section
    codes = [q.get("code") for q in needs_form.questions(doc) if q.get("code")]
    assert codes[:4] == ["1.1", "1.2", "1.3", "1.4"] and codes[-1] == "5.5" and len(codes) == len(set(codes))
    matrix = needs_form.question_map(doc)["q2_2"]
    assert "max_essential" not in matrix and matrix["code"] == "2.3" and not any(r.get("star") for r in matrix["rows"])
    qmap = needs_form.question_map(doc)
    assert qmap["q2_go"]["code"] == "2.2" and "q2_5" not in qmap and "q2_6" not in qmap
    assert qmap["q4_3"]["pick"] == 5
    assert all(q.get("required") and not q.get("optional") for q in qmap.values() if q["type"] != "info")
    assert not {"q1_5", "q1_16", "q4_4"} & set(qmap)  # repeated 3.5, 1.10 and 4.4


def test_features_have_no_limit_unless_a_form_sets_one() -> None:
    doc = needs_form.default_template()
    matrix = needs_form.question_map(doc)["q2_2"]
    every = {"q2_2": {r["id"]: "essential" for r in matrix["rows"]}}
    assert needs_form.validate_answers(doc, every, final=False)[1] == []
    matrix["max_essential"] = 5
    assert [i.path for i in needs_form.validate_answers(doc, every, final=False)[1]] == ["/answers/q2_2"]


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
    answers = full_answers(doc)
    assert "q1_1" not in answers and needs_form.validate_answers(doc, answers, final=True)[1] == []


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
        self.view_times: dict[str, list] = {}
        self.leads = {"L1": {"lead_id": "L1", "company": "ساسكو", "full_name": "سارة", "email": "lead@x.co"}}

    async def company_page_view_times(self, page_hash, *, since):
        return [at for at in self.view_times.get(page_hash, []) if at >= since]

    async def company_page_views_logged_since(self, page_hash):
        return min(self.view_times.get(page_hash, []), default=None)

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
        self.responses: dict[tuple[str, str], dict] = {}
        self.versions: list[dict] = []
        self.clock = 0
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

    def _now(self) -> datetime:
        self.clock += 1
        return datetime(2026, 12, 16, 10, self.clock, tzinfo=UTC)

    async def get_response(self, page_hash, respondent_key):
        row = self.responses.get((page_hash, respondent_key))
        return dict(row) if row else None

    async def list_responses(self, page_hash):
        rows = [dict(r) for (h, _), r in self.responses.items() if h == page_hash]
        return sorted(rows, key=lambda r: r["updated_at"], reverse=True)

    async def count_responses(self, page_hash):
        return len(await self.list_responses(page_hash))

    async def save_draft(self, page_hash, respondent_key, *, answers, current_step, progress, base_revision,
                         respondent_name, respondent_email, source_ip):
        row = self.responses.get((page_hash, respondent_key))
        if (row["revision"] if row else 0) != base_revision:
            return "conflict", row["revision"] if row else 0
        if row is None:
            row = {"response_id": str(uuid4()), "page_hash": page_hash, "respondent_key": respondent_key,
                   "status": "draft", "revision": 0}
            self.responses[(page_hash, respondent_key)] = row
        row.update(answers=answers, current_step=current_step, progress_pct=progress, revision=row["revision"] + 1,
                   respondent_name=respondent_name, respondent_email=respondent_email, updated_at=self._now())
        return "saved", row["revision"]

    async def add_version(self, page_hash, respondent_key, *, answers, form, progress, respondent_name,
                          respondent_email, source_ip):
        row = self.responses[(page_hash, respondent_key)]
        row["status"] = "submitted"
        no = 1 + max((v["version_no"] for v in self.versions if v["response_id"] == row["response_id"]
                      or v["respondent_email"] == respondent_email), default=0)
        self.versions.append({"version_id": str(uuid4()), "response_id": row["response_id"], "page_hash": page_hash,
                              "version_no": no, "answers": answers, "form": form, "progress_pct": progress,
                              "respondent_name": respondent_name, "respondent_email": respondent_email,
                              "submitted_at": self._now(), "notified_at": None})
        return {"version_id": self.versions[-1]["version_id"], "version_no": no}

    async def list_versions(self, page_hash):
        return [{k: v for k, v in row.items() if k != "form"} for row in reversed(self.versions) if row["page_hash"] == page_hash]

    async def get_version(self, page_hash, version_id):
        return next((dict(v) for v in self.versions if v["version_id"] == version_id and v["page_hash"] == page_hash), None)

    async def mark_notified(self, version_id):
        row = next(v for v in self.versions if v["version_id"] == version_id)
        claimed, row["notified_at"] = row["notified_at"] is None, "now"
        return claimed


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
        crm_needs_pages_base_url="https://business.emasteryacademy.com",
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


SARA, OMAR = "a" * 32, "b" * 32  # two browsers
ANSWERS = full_answers(needs_form.default_template())
OMARS = {**ANSWERS, "name": "عمر", "email": "omar@client.co"}


async def _send(service, h, key=SARA, answers=ANSWERS):
    return await service.submit(h, key, answers=answers, current_step="review", source_ip=None)


async def test_page_without_a_deal_gets_the_template_and_a_brand() -> None:
    service, repo, needs = _service()
    page = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    assert page["kind"] == "needs" and page["slug"] == "saskw" and page["bitrix_deal_id"] is None
    assert service.url(page) == f"https://business.emasteryacademy.com/saskw/{page['page_hash']}/needs"
    assert page["config"]["needs"]["form"] == needs_form.default_template()
    assert page["brand_id"] == "B1"
    again = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    assert again["brand_id"] == "B1" and len(needs.brands) == 1  # one brand per company

    view = await service.public_view(page["page_hash"])
    assert view["kind"] == "needs" and view["brand"]["primary"] == "#009DA0" and view["valid_until"] is None
    assert set(view["needs"]) == {"form", "copy"}  # nobody's answers are public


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


async def test_each_person_saves_and_reads_only_their_own_answers() -> None:
    from app.modules.sales.application.needs_pages import NeedsError

    service, _, needs = _service()
    h = (await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a"))["page_hash"]

    async def save(key, patch=None, cleared=None, step=None):
        return await service.save_draft(h, key, patch=patch, cleared=cleared, current_step=step, source_ip=None)

    sara = await save(SARA, {"name": "سارة", "q1_1": "gt3000"}, step="s00")
    assert sara["status"] == "saved" and sara["answers"] == {"name": "سارة", "q1_1": "gt3000"}
    omar = await save(OMAR)  # a first visit is a read: nothing stored, nobody else's answers
    assert omar["status"] == "unchanged" and omar["answers"] == {} and len(needs.responses) == 1
    await save(OMAR, {"name": "عمر", "q1_1": "lt100"})
    # two tabs of one person: each sends only its changes
    assert (await save(SARA, {"q1_2": "one"}, ["q1_1"]))["answers"] == {"name": "سارة", "q1_2": "one"}
    assert (await save(SARA))["answers"] == {"name": "سارة", "q1_2": "one"}
    bad = await save(SARA, {"q1_2": "nope"})
    assert bad["issues"] == [{"path": "/answers/q1_2", "message": "اختيار غير موجود"}] and "q1_2" not in bad["answers"]
    for key in (None, "", "x" * 32, "A" * 32, 7):
        with pytest.raises(NeedsError) as refused:
            await save(key, {"q1_1": "lt100"})
        assert refused.value.code == "respondent_required"


async def test_the_number_of_people_on_a_page_is_capped(monkeypatch) -> None:
    from app.modules.sales.application import needs_pages

    monkeypatch.setattr(needs_pages, "MAX_PEOPLE", 1)
    service, _, _ = _service()
    h = (await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a"))["page_hash"]
    await service.save_draft(h, SARA, patch={"q1_1": "lt100"}, cleared=None, current_step=None, source_ip=None)
    with pytest.raises(needs_pages.NeedsError) as full:
        await service.save_draft(h, OMAR, patch={"q1_1": "lt100"}, cleared=None, current_step=None, source_ip=None)
    assert full.value.code == "too_many_people"


async def test_every_send_is_a_numbered_version_of_that_person() -> None:
    from app.modules.sales.application.needs_pages import NeedsError

    service, repo, needs = _service()
    h = (await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a"))["page_hash"]
    with pytest.raises(NeedsError) as missing:
        await _send(service, h, answers={k: v for k, v in ANSWERS.items() if k != "q1_2"})
    assert missing.value.issues == [{"path": "/answers/q1_2", "message": "هذا الحقل مطلوب"}] and not needs.versions

    first = await _send(service, h)
    assert first["status"] == "submitted" and first["version"] == 1
    assert (await _send(service, h)) == {"status": "already_submitted", "version": 1, "version_id": None}
    assert (await _send(service, h, OMAR, OMARS))["version"] == 1
    second = await _send(service, h, answers={**ANSWERS, "q1_2": "gt15"})
    assert second["version"] == 2 and len(needs.versions) == 3
    # the same email from another browser continues the numbering
    assert (await _send(service, h, "c" * 32, {**ANSWERS, "q1_2": "2_5"}))["version"] == 3
    mine = await service.save_draft(h, SARA, patch=None, cleared=None, current_step=None, source_ip=None)
    assert [v["version"] for v in mine["versions"]] == [2, 1]

    # the form changes later: what was sent still shows the old wording
    repo.pages[h]["config"]["needs"]["form"]["steps"][0]["questions"][0]["label"] = "سؤال جديد"
    view = await service.answers_view(h, version_id=first["version_id"])
    assert view["sections"][0]["items"][0]["label"] == "إجمالي عدد الموظفين"


async def test_dashboard_groups_versions_by_sender_and_marks_changes() -> None:
    from app.modules.sales.application.needs_pages import NeedsError

    service, _, _ = _service()
    h = (await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a"))["page_hash"]
    empty = await service.answers_view(h)
    assert empty["status"] == "new" and empty["people"] == [] and empty["selected"] is None and empty["sections"]

    one = await _send(service, h)
    await _send(service, h, answers={**ANSWERS, "q1_2": "gt15"})
    await service.save_draft(h, OMAR, patch={"name": "عمر", "q1_1": "lt100"}, cleared=None, current_step="s01a", source_ip=None)
    view = await service.answers_view(h)
    assert view["totals"] == {"people": 2, "versions": 2, "drafts": 1}
    omar, sara = view["people"]
    assert omar["name"] == "عمر" and omar["versions"] == [] and omar["drafts"][0]["step"]["id"] == "s01a"
    assert omar["personal_url"].endswith(f"/needs?r={OMAR}")
    assert (sara["email"], sara["phone"], sara["job_title"]) == ("sara@client.co", "+966551234567", "مديرة التدريب")
    assert [v["version"] for v in sara["versions"]] == [2, 1] and sara["drafts"] == []
    # default: the latest version, with what changed since the one before
    assert view["selected"]["version"] == 2 and view["selected"]["compared_to"] == 1 and view["progress_pct"] == 100
    changed = [i for b in view["sections"] for i in b["items"] if i.get("changed")]
    assert [(i["id"], i["previous"], i["value"]) for i in changed] == [("q1_2", "موقع واحد", "أكثر من 15 موقعاً")]
    old = await service.answers_view(h, version_id=one["version_id"])
    assert old["selected"]["version"] == 1 and old["selected"]["compared_to"] is None

    draft = await service.answers_view(h, response_id=omar["drafts"][0]["response_id"])
    assert draft["status"] == "draft" and draft["respondent_name"] == "عمر"
    for bad in ({"version_id": "nope"}, {"response_id": str(uuid4())}, {"version_id": str(uuid4())}):
        with pytest.raises(NeedsError):
            await service.answers_view(h, **bad)


async def test_every_version_reaches_the_team_and_the_first_also_the_sender() -> None:
    crm, events, mailer = _Bitrix(), [], _Mailer()
    service, _, _ = _service(crm, events=events, mailer=mailer)
    h = (await service.create(bitrix_deal_id=90, company=None, created_by="admin:a"))["page_hash"]
    sent = await _send(service, h)
    assert await service.notify(h, sent["version_id"]) == {"status": "sent", "crm": True, "emails": 3, "signal": True}
    assert "📋 سارة أرسل نموذج تحليل الاحتياج — نسخة 1" in crm.comments[-1] and "1.1 إجمالي عدد الموظفين" in crm.comments[-1]
    assert sorted(e.to for e in mailer.sent) == ["rep@x.y", "sara@client.co", "team@x.co"]
    copy_ = next(e for e in mailer.sent if e.to == "sara@client.co")
    assert f"?r={SARA}" in copy_.html and f"?r={SARA}" in copy_.text
    assert not any(SARA in e.html for e in mailer.sent if e.to != "sara@client.co")
    assert events[-1][2]["signal"] == "needs_submitted" and events[-1][2]["email"] == "lead@x.co"
    assert (await service.notify(h, sent["version_id"]))["status"] == "skipped"

    # her next version: the team only; a colleague's first one: the team and the colleague. No second task.
    mailer.sent.clear()
    again = await _send(service, h, answers={**ANSWERS, "q1_2": "gt15"})
    assert (await service.notify(h, again["version_id"]))["emails"] == 2 and "🔄 سارة" in crm.comments[-1]
    assert all(e.subject.endswith("سارة (نسخة 2)") for e in mailer.sent)
    omar = await _send(service, h, OMAR, OMARS)
    assert await service.notify(h, omar["version_id"]) == {"status": "sent", "crm": True, "emails": 3, "signal": False}
    assert len(crm.tasks) == 1 and len(events) == 1


async def test_the_manager_gets_every_version_once() -> None:
    mailer = _Mailer()
    settings = _settings(crm_needs_manager_email="Manager@x.co, team@x.co", crm_dashboard_base_url="https://dash.x/")
    service, _, _ = _service(_Bitrix(), settings=settings, mailer=mailer)
    h = (await service.create(bitrix_deal_id=90, company=None, created_by="admin:a"))["page_hash"]
    sent = await _send(service, h)
    await service.notify(h, sent["version_id"])
    assert sorted(e.to for e in mailer.sent) == ["Manager@x.co", "rep@x.y", "sara@client.co", "team@x.co"]
    manager = next(e for e in mailer.sent if e.to == "Manager@x.co")
    assert f"https://dash.x/pages/{h}?tab=analytics" in manager.html
    # the rep is also the manager: one email, not two
    page = await service._repo.get_company_page(h)
    page["config"]["rep"]["email"] = "manager@x.co"
    assert service.team_recipients(page) == ["manager@x.co", "team@x.co"]


async def test_analytics_counts_opens_people_and_versions() -> None:
    from app.modules.sales.application.needs_pages import NeedsError

    service, repo, _ = _service(settings=_settings(crm_needs_manager_email="manager@x.co"))
    h = (await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a"))["page_hash"]
    now = datetime.now(UTC).replace(tzinfo=None)
    repo.pages[h].update(views=5, first_viewed_at=now, last_viewed_at=now)
    repo.view_times[h] = [now, now]
    first = await _send(service, h)
    await _send(service, h, answers={**ANSWERS, "q1_2": "gt15"})
    await service.save_draft(h, OMAR, patch={"q1_1": "100"}, cleared=[], current_step="s01", source_ip=None)
    out = await service.analytics(h, days=7)
    assert out["totals"] == {"opens": 5, "started": 2, "sent": 1, "not_sent": 1, "versions": 2, "drafts": 1,
                             "last_sent_at": out["versions"][0]["submitted_at"]}
    assert len(out["days"]) == 7 and out["series"][0] == {"key": "opens", "total": 2, "points": [0, 0, 0, 0, 0, 0, 2]}
    assert [v["version"] for v in out["versions"]] == [2, 1] and out["versions"][1]["version_id"] == first["version_id"]
    assert out["versions"][0]["name"] == "سارة" and out["versions"][0]["team_notified"] is False
    assert out["opens"]["daily_since"] == now and out["notify"] == ["business@x.co", "team@x.co", "manager@x.co"]
    assert [len(p["versions"]) for p in out["people"]] in ([0, 2], [2, 0])
    with pytest.raises(NeedsError):
        await service.analytics("nope")


async def test_customer_copy_respects_test_recipients_outside_production() -> None:
    mailer = _Mailer()
    service, _, _ = _service(settings=_settings(environment="development", crm_test_recipients="qa@x.co"), mailer=mailer)
    page = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    sent = await _send(service, page["page_hash"])
    await service.notify(page["page_hash"], sent["version_id"])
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
    # downloads are for the dashboard only
    assert "/api/v1/crm/pages/{page_hash}/needs/export" not in paths
    assert "/api/v1/admin/crm/pages/{page_hash}/needs/export" in paths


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


def test_stored_forms_get_the_same_changes_and_keep_edited_wording() -> None:
    from scripts.upgrade_needs_forms import upgrade_form

    current = needs_form.default_template()
    assert upgrade_form(current) == current
    old = needs_form.default_template()
    sender = old["steps"].pop(-2)
    # the sender's details were the first step for a day (Dec 16)
    old["steps"].insert(0, {**sender, "section": "00", "section_title": "بيانات المرسل"})
    practices = next(s for s in old["steps"] if s["id"] == "s01b")
    practices["questions"].insert(0, {"id": "q1_5", "code": "1.5", "type": "text", "label": "لغة التدريب المفضلة"})
    qmap = needs_form.question_map(old)
    qmap["q1_2"].pop("required")
    qmap["q2_2"].update(max_essential=5, hint="اختر «أساسي» لخمس مزايا فقط كحد أقصى، حتى تتضح أولوياتكم الفعلية")
    qmap["q3_9"]["label"] = "صياغة عدّلها الفريق"
    new = upgrade_form(old)
    assert needs_form.question_map(new)["q3_9"]["label"] == "صياغة عدّلها الفريق"
    needs_form.question_map(new)["q3_9"]["label"] = needs_form.question_map(current)["q3_9"]["label"]
    assert new == current
