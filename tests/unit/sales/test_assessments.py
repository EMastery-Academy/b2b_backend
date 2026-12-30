"""Assessments: document rules, scoring, analytics, and that a finished quiz never starts a journey."""

from __future__ import annotations

import copy
import json
from datetime import date, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.modules.sales.application.assessments import AssessmentError, AssessmentService
from app.modules.sales.application.forms import FormNotifier, build_notification
from app.modules.sales.application.services import _is_sales_academy_lead
from app.modules.sales.domain import assessments as rules
from app.modules.sales.domain.assessment_analytics import analytics
from app.modules.sales.domain.assessment_templates import SALES_READINESS as DOC
from app.modules.sales.domain.forms import ASSESSMENT_FORM, load_forms, submission_view
from app.modules.sales.domain.models import ORIGINATOR_ID, BookingLead, build_lead_draft

pytestmark = pytest.mark.anyio
SCORED = [q["id"] for q in DOC["questions"] if q["axis"]]
CONTACT = {"full_name": "سارة أحمد", "company": "النخبة", "job_title": "مديرة مبيعات", "team_size": "6_15",
           "phone": "00966 55 123 4567", "email": "Sara@Elite.sa"}


def answers(total: int, challenge: str = "o1") -> dict[str, str]:
    """A full set of answers whose points add up to ``total`` (11–44), filled from the first question."""
    points, extra = dict.fromkeys(SCORED, 1), total - 11
    for q in SCORED:
        step = min(3, extra)
        points[q] += step
        extra -= step
    assert extra == 0
    return {**{q: f"o{p}" for q, p in points.items()}, "q12": challenge}


# --------------------------------------------------------------------------- document


def test_the_marketing_document_is_publishable() -> None:
    assert rules.validate_doc(DOC) == []
    assert len(DOC["questions"]) == 12 and len(SCORED) == 11 and [len(q["options"]) for q in DOC["questions"]] == [4] * 12
    assert [(lv["min"], lv["max"]) for lv in DOC["levels"]] == [(0, 30), (31, 55), (56, 80), (81, 100)]


def test_the_browser_never_gets_points_or_result_texts() -> None:
    public = json.dumps(rules.public_doc(DOC), ensure_ascii=False)
    assert "points" not in public and "levels" not in public and DOC["levels"][0]["title"] not in public


@pytest.mark.parametrize(("edit", "path"), [
    (lambda d: d["levels"][1].update(min=35), "/levels/1/min"),  # gap
    (lambda d: d["levels"][1].update(min=30), "/levels/1/min"),  # overlap
    (lambda d: d["levels"][3].update(max=99), "/levels/3/max"),
    (lambda d: d["questions"][0].update(axis="nope"), "/questions/0/axis"),
    (lambda d: d["questions"][1].update(id="q1"), "/questions/1/id"),
    (lambda d: d["questions"][0]["options"][0].pop("points"), "/questions/0/options/0/points"),
    (lambda d: [o.update(points=2) for o in d["questions"][0]["options"]], "/questions/0/options"),
    (lambda d: d["questions"][10].update(axis=None), "/axes/5"),  # nothing left in the AI axis
    (lambda d: d["contact"]["fields"].pop(), "/contact/fields"),  # no email
    (lambda d: d["cta"].update(book_url="javascript:alert(1)"), "/cta/book_url"),
    (lambda d: d["cta"].update(book_url="//evil.example"), "/cta/book_url"),
    (lambda d: d["tie_break"]["axes"].update(o9="ai"), "/tie_break/axes"),
    (lambda d: d.pop("intro"), "/intro"),
])
def test_publish_checks(edit, path) -> None:
    doc = copy.deepcopy(DOC)
    edit(doc)
    assert path in {i.path for i in rules.validate_doc(doc)}


@pytest.mark.parametrize("junk", [None, [], {}, {"questions": ["x"], "axes": 3, "levels": [None], "contact": [], "cta": 1}])
def test_a_broken_draft_is_reported_not_crashed_on(junk) -> None:
    assert rules.validate_doc(junk)


def test_slugs() -> None:
    assert rules.slug_ok("sales-team-readiness") and not any(map(rules.slug_ok, ("r", "results", "A b", "-x", "", "ت")))


# --------------------------------------------------------------------------- scoring


def test_every_possible_total_follows_the_documents_formula_and_levels() -> None:
    names = {30: "foundation", 55: "effort", 80: "organized", 100: "elite"}
    for total in range(11, 45):
        result = rules.score(DOC, answers(total))
        assert result["score"] == round((total - 11) / 33 * 100)
        assert result["level_id"] == next(name for top, name in names.items() if result["score"] <= top)
    assert rules.score(DOC, answers(11))["score"] == 0 and rules.score(DOC, answers(44))["score"] == 100


def test_axis_bands_match_the_document_for_two_questions() -> None:
    for first in range(1, 5):
        for second in range(1, 5):
            given = {**answers(11), "q1": f"o{first}", "q2": f"o{second}"}
            band = rules.score(DOC, given)["axes"][0]["band"]
            total = first + second
            assert band == ("strong" if total >= 6 else "medium" if total >= 4 else "weak"), total


def test_one_question_axis_can_be_strong() -> None:
    bands = [rules.score(DOC, {**answers(11), "q11": f"o{i}"})["axes"][5]["band"] for i in range(1, 5)]
    assert bands == ["weak", "medium", "strong", "strong"]


def test_priorities_are_the_weakest_and_the_biggest_challenge_breaks_ties() -> None:
    assert rules.score(DOC, answers(11, "o4"))["priorities"] == ["training", "process"]
    weak_ai = {**answers(44), "q11": "o1", "q7": "o3"}
    assert rules.score(DOC, weak_ai)["priorities"] == ["ai", "data"]
    assert rules.score(DOC, answers(44))["priorities"] == []


def test_result_fills_the_score_into_the_whatsapp_text() -> None:
    view = rules.result_view(DOC, rules.score(DOC, answers(29)))
    assert "نتيجتي 55." in view["cta"]["whatsapp_text"] and view["level"]["name"] == "فريق يعمل بالاجتهاد"


def test_answers_and_contact_are_checked() -> None:
    cleaned, issues = rules.clean_answers(DOC, {"q1": "o2", "q2": "o9", "zz": "o1"}, final=False)
    assert cleaned == {"q1": "o2"} and [i.path for i in issues] == ["/answers/q2"]
    assert len(rules.clean_answers(DOC, {}, final=True)[1]) == 12
    person, issues = rules.clean_contact(DOC, CONTACT)
    assert issues == [] and person["phone"] == "+966551234567" and person["email"] == "Sara@elite.sa"
    _, issues = rules.clean_contact(DOC, {**CONTACT, "email": "x", "phone": "05", "team_size": "all", "company": " "})
    assert {i.path for i in issues} == {"/contact/email", "/contact/phone", "/contact/team_size", "/contact/company"}


# --------------------------------------------------------------------------- service (in-memory storage)


class Repo:
    def __init__(self) -> None:
        self.assessment = {"assessment_id": str(uuid4()), "slug": "ready", "title": DOC["title"], "status": "published",
                           "live_version_id": str(uuid4()), "settings": {"notify": ["lead@x.co"], "assigned_by_id": 7}}
        self.version = {"version_id": self.assessment["live_version_id"], "assessment_id": self.assessment["assessment_id"], "doc": DOC}
        self.row: dict | None = None
        self.saved: dict = {}

    async def get_by_slug(self, slug):
        return self.assessment if slug == "ready" else None

    async def get(self, _):
        return self.assessment

    async def get_version(self, version_id):
        return self.version if version_id == self.version["version_id"] else None

    async def response_by_key(self, _, key):
        return self.row if self.row and self.row["respondent_key"] == key else None

    async def response_by_token(self, token):
        return self.row if self.row and self.row["result_token"] == token else None

    async def get_response(self, _):
        return self.row

    async def start_response(self, *, version_id, respondent_key, token, source_ip, **_):
        self.row = {"response_id": str(uuid4()), "assessment_id": self.assessment["assessment_id"], "version_id": version_id,
                    "respondent_key": respondent_key, "result_token": token, "status": "started", "submission_id": None,
                    "source_ip": source_ip, "email_status": None, "completed_at": None}
        return self.row

    async def complete(self, _, *, answers, contact, result):
        self.saved = {q: o for q, (o, _) in answers.items()}
        self.row.update(contact, status="completed", result=result, level_id=result["level_id"], email_status="pending",
                        completed_at=datetime(2026, 12, 24, 22, 40))
        return True

    async def answers(self, _):
        return self.saved

    async def set_submission(self, _, submission_id):
        self.row["submission_id"] = submission_id

    async def claim_email(self, _, *, max_attempts):
        claimed = self.row["email_status"] in ("pending", "failed")
        self.row["email_status"] = "sending" if claimed else self.row["email_status"]
        return claimed

    async def set_email_status(self, _, status):
        self.row["email_status"] = status


class Forms:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    async def insert_form_submission(self, **values):
        found = next((r for r in self.rows if r["external_id"] == values["external_id"]), None)
        if found:
            return found, False
        self.rows.append({**values, "submission_id": str(uuid4())})
        return self.rows[-1], True


class Sender:
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.sent = fail, []

    async def send(self, email):
        if self.fail:
            raise RuntimeError("down")
        self.sent.append(email)


SETTINGS = SimpleNamespace(
    crm_assessments_base_url="https://site.test", environment="production", crm_test_recipients="", crm_forms="{}",
    crm_form_secrets="{}", notifications_logo_url="https://x/l.svg", notifications_base_url="https://x", invoice_website="x",
    support_from_email="s@x.y", crm_email_from=None, notifications_from_email="n@x.y", crm_email_from_name="ماستري",
    crm_email_contact="business@x.y",
)
KEY = "a" * 32


async def _submit(service, **over):
    return await service.submit("ready", **{"respondent": KEY, "version_id": None, "answers": answers(29), "contact": CONTACT,
                                            "attribution": {}, "source_ip": "1.1.1.1", **over})


async def test_submit_scores_on_the_server_and_repeats_safely() -> None:
    repo = Repo()
    service = AssessmentService(repo, SETTINGS)
    reply, deliver = await _submit(service)
    assert reply["result"]["score"] == 55 and deliver == repo.row["response_id"]
    again, deliver = await _submit(service, answers=answers(44))
    assert again == reply and deliver is None
    shared = await service.result(reply["token"])
    assert "Sara" not in json.dumps(shared, ensure_ascii=False, default=str) and "سارة" not in json.dumps(shared, ensure_ascii=False, default=str)


async def test_details_are_needed_before_any_result() -> None:
    repo = Repo()
    with pytest.raises(AssessmentError) as caught:
        await _submit(AssessmentService(repo, SETTINGS), contact={})
    assert {i["path"] for i in caught.value.issues} >= {"/contact/email", "/contact/full_name"}
    with pytest.raises(AssessmentError):
        await AssessmentService(repo, SETTINGS).result(repo.row["result_token"])


async def test_taken_offline_stops_new_attempts_but_not_open_ones() -> None:
    repo = Repo()
    service = AssessmentService(repo, SETTINGS)
    with pytest.raises(AssessmentError):
        await _submit(service, contact={})
    repo.assessment["status"] = "draft"
    assert (await _submit(service))[0]["token"]
    with pytest.raises(AssessmentError) as caught:
        await _submit(service, respondent="b" * 32)
    assert caught.value.code == "not_found"


async def _delivered(repo=None, sender=None):
    repo, forms, sender, after = repo or Repo(), Forms(), sender or Sender(), []

    async def after_submission(submission_id):
        after.append(submission_id)

    service = AssessmentService(repo, SETTINGS)
    _, response_id = await _submit(service)

    async def deliver():
        await service.deliver(response_id, forms=forms, after_submission=after_submission, sender=sender)

    await deliver()
    return repo, forms, sender, after, deliver


async def test_delivery_makes_one_lead_and_one_email() -> None:
    repo, forms, sender, after, deliver = await _delivered()
    await deliver()
    assert len(forms.rows) == len(sender.sent) == len(after) == 1
    email = sender.sent[0]
    assert email.to == "Sara@elite.sa" and "55" in email.subject and f"/assessments/ready/r/{repo.row['result_token']}" in email.html
    assert "display:inline-block;padding" not in email.html  # customer emails have no buttons


async def test_a_failed_result_email_is_retried_without_a_second_lead() -> None:
    sender = Sender(fail=True)
    repo, forms, _, after, deliver = await _delivered(sender=sender)
    assert repo.row["email_status"] == "failed"
    sender.fail = False
    await deliver()
    assert repo.row["email_status"] == "sent" and len(sender.sent) == len(forms.rows) == len(after) == 1


# --------------------------------------------------------------------------- lead, never a journey


async def _form_row() -> dict:
    _, forms, _, _, _ = await _delivered()
    row = forms.rows[0]
    return {**row, "payload_json": json.dumps(row["payload"], ensure_ascii=False), **row["contact"], "created_at": None,
            "bitrix_lead_id": None}


async def test_the_crm_lead_is_not_one_the_journeys_adopt() -> None:
    created = []

    class Crm:
        async def find_by_origin(self, *_, **__):
            return None

        async def create_lead(self, draft):
            created.append(draft)
            return 5

    class Marks:
        async def mark_form_submission(self, *_, **__): ...

    assert await FormNotifier(Marks(), None, SETTINGS, crm=Crm()).sync_bitrix(await _form_row()) == "created"
    lead = created[0]
    assert lead.originator != ORIGINATOR_ID and not _is_sales_academy_lead(lead.source_description)
    assert lead.assignee_id == "7" and lead.position == "مديرة مبيعات" and lead.emails == ("Sara@elite.sa",)
    assert "55 من 100" in lead.comments and "_meta" not in lead.comments


async def test_a_title_can_not_turn_the_lead_into_a_journey_lead() -> None:
    row = await _form_row()
    payload = json.loads(row["payload_json"])
    payload["_meta"]["title"] = "تقييم «B2B Sales Academy»"  # always prefixed by the service
    from app.modules.sales.domain.forms import form_lead_draft

    view = submission_view(load_forms(None, None)[ASSESSMENT_FORM], payload)
    assert not _is_sales_academy_lead(form_lead_draft(view.form, "x", view.payload, view.contact).source_description)


async def test_team_email_uses_the_assessments_own_recipients(outbox) -> None:
    row = await _form_row()
    form = load_forms(None, None)[ASSESSMENT_FORM]
    assert submission_view(form, json.loads(row["payload_json"])).form.notify == ("lead@x.co",)
    email = build_notification(SETTINGS, form, row, "lead@x.co")
    assert "النخبة" in email.html and "_meta" not in email.html


def test_assessment_leads_go_to_ebrahim_by_default() -> None:
    forms = load_forms(None, None)
    assert submission_view(forms[ASSESSMENT_FORM], {"_meta": {"assigned_by_id": None}}).form.bitrix_assigned_by_id == 14
    assert forms["team-training-48h"].bitrix_assigned_by_id == forms["integrated-marketing"].bitrix_assigned_by_id == 16


def test_other_forms_cannot_choose_recipients_through_the_payload() -> None:
    form = load_forms(None, None)["team-training-48h"]
    view = submission_view(form, {"email": "a@b.co", "_meta": {"notify": ["evil@x.co"], "title": "x"}})
    assert view.form is form and view.starts_marketing


@pytest.mark.parametrize("list_id", ["14", None])
async def test_marketing_gets_its_own_list_but_no_lead_created(monkeypatch, list_id) -> None:
    from app.modules.marketing.application import mirror
    from app.platform.events import IntegrationEvent

    monkeypatch.setattr(mirror, "get_settings", lambda: SimpleNamespace(activecampaign_b2b_enabled=True, activecampaign_b2b_base_tags="B2B", activecampaign_b2b_assessment_list_id=list_id))
    calls = []

    async def sync(_settings, **kwargs):
        calls.append(kwargs)

    payload = {"form_key": ASSESSMENT_FORM, "email": "a@b.co", "tags": ["assessment:ready"], "lead_created": False}
    await mirror.on_form_submitted(IntegrationEvent("sales.form_submitted", "k", payload), sync=sync)
    assert calls[0]["tags"] == ["B2B", f"form:{ASSESSMENT_FORM}", "assessment:ready"]
    assert calls[0]["event"] is None and calls[0]["subscribe"] is bool(list_id) and calls[0]["list_id"] == list_id and "B2B_STAGE" not in calls[0]["fields"]
    await mirror.on_form_submitted(IntegrationEvent("sales.form_submitted", "k", {"form_key": "f", "email": "a@b.co"}), sync=sync)
    assert calls[1]["event"] == "lead_created" and calls[1]["subscribe"] is True and calls[1]["list_id"] is None


async def test_the_result_and_details_reach_the_marketing_contact(outbox) -> None:
    from app.modules.marketing.domain.events import CONTACT_FIELDS, assessment_fields

    row = await _form_row()
    assert await FormNotifier(None, None, SETTINGS).publish_marketing(row) == "queued"
    (event,) = outbox.named("sales.form_submitted")
    assert event.payload["tags"] == ["assessment:ready", f"assessment-level:{_level(55)}"] and event.payload["lead_created"] is False
    fields = assessment_fields(event.payload["assessment"])
    assert fields["B2B_ASSESSMENT_SCORE"] == "55" and fields["B2B_JOB_TITLE"] == "مديرة مبيعات"
    assert fields["B2B_SALES_TEAM"] == rules.team_size_label(DOC, "6_15") and fields["B2B_ASSESSMENT_PRIORITIES"]
    assert fields["B2B_ASSESSMENT_URL"].startswith("https://site.test/assessments/ready/r/")
    assert fields["B2B_ASSESSMENT_DATE"] == "2026-12-25"  # 22:40 UTC is the next day in Riyadh
    assert set(fields) <= {f.perstag for f in CONTACT_FIELDS}
    assert assessment_fields({"score": 0}) == {"B2B_ASSESSMENT_SCORE": "0"}


def _level(score: int) -> str:
    return next(lv["id"] for lv in DOC["levels"] if lv["min"] <= score <= lv["max"])


async def test_a_booking_from_a_result_tells_the_rep_the_score() -> None:
    repo = Repo()
    service = AssessmentService(repo, SETTINGS)
    reply, _ = await _submit(service)
    context = await service.booking_context(reply["token"])
    lead = BookingLead(company="X", full_name="A B", phone="+966551234567", email="a@b.co", employees_band="", sales_employees=5,
                       country_code="SA", country_name="السعودية")
    comments = build_lead_draft(lead, origin_id="1", assigned_user_id=None, assessment=context).comments
    assert "55 من 100" in comments and context["url"] in comments and "عدد موظفي المبيعات" in comments
    assert await service.booking_context("nope") is None


# --------------------------------------------------------------------------- analytics


def _response(total: int | None, *, size: str = "1_5", source: str | None = None, answered: int = 12) -> tuple[dict, list[dict]]:
    rid = str(uuid4())
    given = answers(total) if total else dict(list(answers(11).items())[:answered])
    result = rules.score(DOC, given) if total else None
    row = {"response_id": rid, "status": "completed" if total else "started", "score": result["score"] if result else None,
           "level_id": result["level_id"] if result else None, "result": result, "team_size": size if total else None,
           "utm_source": source, "started_at": datetime(2026, 12, 24, 22, 30), "completed_at": datetime(2026, 12, 24, 22, 40) if total else None}
    return row, [{"response_id": rid, "question_id": q, "option_id": o} for q, o in given.items()]


def _analytics(rows, **over):
    from app.platform.calendar import BusinessCalendar

    return analytics(**{"docs": [DOC], "responses": [r for r, _ in rows], "answers": [a for _, group in rows for a in group],
                        "days": [date(2026, 12, 24), date(2026, 12, 25)], "tz": BusinessCalendar().tz, "finished_only": False, **over})


def test_analytics_numbers() -> None:
    out = _analytics([_response(11, source="meta"), _response(44, size="6_15"), _response(None, answered=3)])
    assert out["totals"] == {"started": 3, "completed": 2, "completion_rate": 66.7, "avg_score": 50.0}
    funnel = {step["key"]: (step["count"], step["lost"]) for step in out["funnel"]}
    assert funnel["q3"] == (3, 0) and funnel["q4"] == (2, 1) and funnel["completed"] == (2, 0)
    assert [s["points"] for s in out["series"]] == [[0, 3], [0, 2]]  # 22:30 UTC is already the 25th in Riyadh
    assert out["scores"][0]["count"] == out["scores"][9]["count"] == 1 and sum(s["count"] for s in out["scores"]) == 2
    assert [lv["count"] for lv in out["levels"]] == [1, 0, 0, 1]
    assert out["axes"][0] == {"id": "process", "label": "عملية البيع", "average": 50.0, "strong": 1, "medium": 0, "weak": 1}
    q1 = out["questions"][0]
    assert q1["answered"] == 2 and [o["percent"] for o in q1["options"]] == [50.0, 0.0, 0.0, 50.0]  # drop-outs not counted
    assert out["by_team_size"][0]["rows"][0]["counts"] == [1, 1, 0, 0]
    assert {s["source"]: s["completed"] for s in out["sources"]} == {"(none)": 1, "meta": 1}


def test_analytics_when_empty_filtered_or_across_versions() -> None:
    assert _analytics([])["totals"]["avg_score"] is None and _analytics([], docs=[])["questions"] == []
    filtered = _analytics([_response(11)], finished_only=True)
    assert filtered["funnel"] is None and filtered["totals"]["started"] is None
    newer = copy.deepcopy(DOC)
    newer["questions"].pop(2)
    newer["questions"][0]["label"] = "صياغة جديدة"
    merged = {q["id"]: q for q in _analytics([_response(11)], docs=[newer, DOC])["questions"]}
    assert merged["q3"]["retired"] and merged["q1"]["label"] == "صياغة جديدة" and not merged["q1"]["retired"]


# --------------------------------------------------------------------------- many people at once


async def test_the_database_session_is_closed_before_the_background_delivery(monkeypatch) -> None:
    """Held through the delivery, 15 people finishing together emptied the pool and got 503."""
    import httpx
    from fastapi import FastAPI

    from app.core.config import get_settings
    from app.modules.sales.infrastructure.database import get_crm_session
    from app.modules.sales.presentation import assessments_router as module

    seen: list[str] = []

    async def session():
        yield object()
        seen.append("closed")

    class Service:
        def __init__(self, *_): ...

        async def submit(self, *_, **__):
            return {"token": "t"}, "r1"

    async def deliver(*_):
        seen.append("delivery")

    async def no_limit(*_, **__): ...

    monkeypatch.setattr(module, "AssessmentService", Service)
    monkeypatch.setattr(module, "deliver_response", deliver)
    monkeypatch.setattr(module, "_limit", no_limit)
    monkeypatch.setattr(module, "require_intake_key", lambda *_: None)
    app = FastAPI()
    app.include_router(module.router)
    app.dependency_overrides[get_crm_session] = session
    app.dependency_overrides[module._public] = lambda: None
    app.dependency_overrides[get_settings] = lambda: SETTINGS
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        reply = await client.post("/crm/assessments/ready/submit", json={"respondent": KEY})
    assert reply.status_code == 200 and seen == ["closed", "delivery"]


def test_times_leave_the_database_marked_as_utc() -> None:
    from datetime import UTC, datetime

    from app.modules.sales.infrastructure.assessment_repository import _row

    row = _row({"completed_at": datetime(2026, 12, 24, 21, 30), "score": 5})
    assert row["completed_at"] == datetime(2026, 12, 24, 21, 30, tzinfo=UTC) and row["score"] == 5


# --------------------------------------------------------------------------- a new assessment


class Drafts:
    def __init__(self, source=None) -> None:
        self.source, self.made = source, {}

    async def get(self, _):
        return self.source

    async def create(self, **values):
        self.made = {**values, "assessment_id": str(uuid4()), "status": "draft", "revision": 1, "live_version_id": None,
                     "created_at": None, "updated_at": None}
        return self.made

    async def versions(self, _):
        return []


async def test_a_new_assessment_is_blank_and_can_not_be_published_until_written() -> None:
    view = await AssessmentService(Drafts(), SETTINGS).create(title="جاهزية التسويق", slug="marketing", copy_from=None, by="x")
    draft = view["draft"]
    assert draft["title"] == draft["intro"]["title"] == "جاهزية التسويق" and len(draft["questions"]) == 1
    assert {"/summary", "/axes/0/label", "/questions/0/label", "/questions/0/options/0/label", "/levels/0/title"} <= {
        i["path"] for i in view["issues"]}
    # Only texts are missing: the structure itself is already valid.
    assert {i["message"] for i in view["issues"]} == {"مطلوب"}


async def test_a_copy_keeps_the_content_and_the_team_settings() -> None:
    source = {"draft": DOC, "settings": {"notify": ["a@b.co"], "assigned_by_id": 3}}
    view = await AssessmentService(Drafts(source), SETTINGS).create(title="نسخة", slug="copy", copy_from=str(uuid4()), by=None)
    assert view["draft"] == {**DOC, "title": "نسخة"} and view["settings"] == source["settings"] and view["issues"] == []
