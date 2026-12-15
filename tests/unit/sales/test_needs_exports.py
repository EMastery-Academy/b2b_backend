"""Needs-analysis exports: hidden steps, report sections, where a draft stopped, xlsx and routes."""

from __future__ import annotations

import copy
import io
import zipfile
from datetime import UTC, datetime

import pytest

from app.modules.sales.application import needs_export
from app.modules.sales.application.needs_pages import NeedsError
from app.modules.sales.domain import needs_form
from tests.unit.sales.test_needs_pages import ANSWERS, _service, _settings

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _doc() -> dict:
    return copy.deepcopy(needs_form.DEFAULT_TEMPLATE)


def test_hidden_steps_are_left_out_everywhere() -> None:
    doc = _doc()
    hidden_id = doc["steps"][1]["id"]
    doc["steps"][1]["hidden"] = True
    live = needs_form.live_form(doc)
    assert hidden_id not in [s["id"] for s in live["steps"]]
    assert len(live["steps"]) == len(doc["steps"]) - 1
    assert hidden_id not in [b["step_id"] for b in needs_form.report_sections(doc, {})]
    assert needs_form.step_position(doc, hidden_id) is None


def test_all_steps_hidden_is_an_editor_mistake() -> None:
    doc = _doc()
    for step in doc["steps"]:
        step["hidden"] = True
    assert any("خطوة واحدة" in i.message for i in needs_form.validate_doc(doc))


def test_report_sections_list_every_visible_question() -> None:
    doc = _doc()
    sections = needs_form.report_sections(doc, ANSWERS)
    first = next(b for b in sections if b["step_id"] == "s00")  # contact details, now in 05
    assert first["section"] == "05" and first["total"] == len(first["items"])
    by_label = {i["label"]: i for i in first["items"]}
    assert any(i["value"] == "ساسكو" for i in by_label.values())
    assert first["answered"] == sum(1 for i in first["items"] if i["value"] is not None)
    # an unanswered question is still listed, with no value
    assert any(i["value"] is None for b in sections for i in b["items"])


def test_step_position_for_drafts_and_review() -> None:
    doc = _doc()
    steps = needs_form.live_form(doc)["steps"]
    pos = needs_form.step_position(doc, steps[2]["id"])
    assert pos == {"id": steps[2]["id"], "index": 3, "total": len(steps), "title": steps[2]["title"],
                   "section": steps[2]["section"]}
    review = needs_form.step_position(doc, "review")
    assert review and review["title"] == "المراجعة والإرسال"
    assert needs_form.step_position(doc, None) is None
    assert needs_form.step_position(doc, "nope") is None


def _report(**over) -> dict:
    doc = _doc()
    base = {"hash": "h", "slug": "sasco", "company": "ساسكو", "status": "draft", "progress_pct": 40,
            "step": needs_form.step_position(doc, doc["steps"][1]["id"]), "submitted_at": None,
            "updated_at": datetime(2026, 12, 15, 8, 0, tzinfo=UTC), "respondent_name": "سارة",
            "respondent_email": "sara@client.co", "sections": needs_form.report_sections(doc, ANSWERS),
            "generated_at": datetime(2026, 12, 15, 9, 0, tzinfo=UTC),
            "brand": {"primary": "#009DA0", "ink": "#0E1020", "logo": None}}
    return base | over


def test_xlsx_is_a_right_to_left_workbook_with_two_sheets() -> None:
    body = needs_export.xlsx_bytes(_report())
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        names = set(z.namelist())
        assert {"xl/workbook.xml", "xl/worksheets/sheet1.xml", "xl/worksheets/sheet2.xml", "xl/styles.xml"} <= names
        sheet = z.read("xl/worksheets/sheet1.xml").decode()
        assert 'rightToLeft="1"' in sheet and "ساسكو" in sheet
        assert "<cellStyles" in z.read("xl/styles.xml").decode()
    assert needs_export.filename(_report(), "xlsx") == "needs-analysis-sasco.xlsx"


def test_report_html_marks_latin_values_left_to_right() -> None:
    html = needs_export.report_html(_report())
    assert '<span class="ltr">+966551234567</span>' in html
    assert "توقّف عند" in html
    submitted = needs_export.report_html(_report(status="submitted", submitted_at=datetime(2026, 12, 15, tzinfo=UTC)))
    assert "توقّف عند" not in submitted


async def test_public_export_needs_a_saved_response() -> None:
    service, repo, needs = _service()
    page = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    h = page["page_hash"]
    with pytest.raises(NeedsError):
        await service.export_report(h, public=True)
    admin = await service.export_report(h, public=False)
    assert admin["status"] == "new" and admin["sections"]

    needs.get_brand_logo = _no_logo
    await service.save_draft(h, answers=ANSWERS, current_step=needs_form.live_form(service.form_of(repo.pages[h]))["steps"][1]["id"],
                             base_revision=0, source_ip=None)
    report = await service.export_report(h, public=True)
    assert report["status"] == "draft" and report["step"]["index"] == 2
    assert report["respondent_email"] == "sara@client.co"


async def test_public_export_respects_the_kill_switch() -> None:
    service, _, _ = _service(settings=_settings(crm_needs_pages_enabled=False))
    page = await service.create(bitrix_deal_id=None, company="ساسكو", created_by="admin:a")
    with pytest.raises(NeedsError):
        await service.export_report(page["page_hash"], public=True)


async def _no_logo(_):
    return None


def test_export_routes_exist() -> None:
    from app.main import app

    paths = app.openapi()["paths"]
    assert "get" in paths["/api/v1/crm/pages/{page_hash}/needs/export"]
    assert "get" in paths["/api/v1/admin/crm/pages/{page_hash}/needs/export"]


def test_exports_show_the_new_question_types() -> None:
    answers = {**ANSWERS, "q1_6n": {"trainees": 120, "non_arabic": 15}, "q2_go": "1_3m",
               "q4_3": {"gaps": 1, "impact": 2, "behavior": 3, "idp": 4, "talent": 5}, "q4_4": "development"}
    cleaned, issues = needs_form.validate_answers(_doc(), answers, final=False)
    assert issues == [] and cleaned["q4_4"] == ["development"]
    report = _report(sections=needs_form.report_sections(_doc(), cleaned))
    values = {i["code"]: i["value"] for s in report["sections"] for i in s["items"]}
    assert values["1.6"] == "عدد المستهدفين بالتدريب: 120؛ عدد غير الناطقين بالعربية منهم: 15"
    assert values["2.2"] == "1 – 3 أشهر" and values["4.3"].startswith("1) ") and "5) تنمية المواهب" in values["4.3"]
    assert values["4.4"] == "للتطوير فقط (خطط تدريب وتطوير)"
    with zipfile.ZipFile(io.BytesIO(needs_export.xlsx_bytes(report))) as z:
        sheet = z.read("xl/worksheets/sheet1.xml").decode() + z.read("xl/worksheets/sheet2.xml").decode()
    assert "عدد غير الناطقين بالعربية منهم" in sheet and "كوتش" not in sheet  # matrix unanswered here
    assert "عدد المستهدفين بالتدريب وغير الناطقين بالعربية" in needs_export.report_html(report)
