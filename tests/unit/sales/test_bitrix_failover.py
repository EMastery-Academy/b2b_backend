"""Bitrix fallback layer: webhook → Bitrix24 app proxy, scope gaps, form leads."""

import json
from types import SimpleNamespace

import httpx
import pytest

from app.modules.sales.application.forms import FormNotifier
from app.modules.sales.domain.forms import FORMS_ORIGINATOR, extract_contact, form_lead_draft, load_forms
from app.modules.integrations.infrastructure.bitrix.client import BitrixClient, BitrixError, FailoverBitrixClient
from app.modules.sales.workflows import activities
from tests.unit.sales.crm_fakes import bitrix, record

pytestmark = pytest.mark.anyio


def _endpoint(name: str, responder, calls: list) -> tuple[str, BitrixClient]:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((name, request.url.path.rsplit("/", 1)[-1]))
        return responder(request)

    client = BitrixClient(
        f"https://{name}.example/rest/1/x/", transport=httpx.MockTransport(handler), requests_per_second=1000, max_attempts=2
    )
    return name, client


def _blocked(_):
    return httpx.Response(403, json={"error": "FEATURE_NOT_AVAILABLE_ON_CURRENT_PLAN", "error_description": "plan"})


def _ok(_):
    return httpx.Response(200, json={"result": {"ID": "10"}})


async def test_refused_webhook_fails_over_and_cools_down() -> None:
    calls: list = []
    client = FailoverBitrixClient([_endpoint("webhook", _blocked, calls), _endpoint("proxy", _ok, calls)], cooldown=300)

    assert await client.call("profile") == {"ID": "10"}
    assert await client.call("crm.lead.get", {"id": 1}) == {"ID": "10"}
    # The second call skips the webhook during its cooldown.
    assert calls == [("webhook", "profile.json"), ("proxy", "profile.json"), ("proxy", "crm.lead.get.json")]
    status = {row["endpoint"]: row for row in client.status()}
    assert status["webhook"]["available"] is False and "FEATURE_NOT_AVAILABLE" in status["webhook"]["last_error"]
    assert status["proxy"]["last_used"] is True


async def test_method_errors_are_not_failed_over() -> None:
    calls: list = []
    not_found = lambda _: httpx.Response(400, json={"error": "NOT_FOUND", "error_description": "Not found"})  # noqa: E731
    client = FailoverBitrixClient([_endpoint("webhook", not_found, calls), _endpoint("proxy", _ok, calls)])
    with pytest.raises(BitrixError) as exc:
        await client.call("crm.lead.get", {"id": 99})
    assert exc.value.code == "NOT_FOUND" and [c[0] for c in calls] == ["webhook"]


async def test_a_write_that_may_have_run_is_never_repeated_elsewhere() -> None:
    calls: list = []
    boom = lambda _: httpx.Response(500, json={"error": "INTERNAL_SERVER_ERROR"})  # noqa: E731
    client = FailoverBitrixClient([_endpoint("webhook", boom, calls), _endpoint("proxy", _ok, calls)])
    with pytest.raises(BitrixError):
        await client.call("crm.activity.add", {"fields": {}}, retry=False)  # e.g. sending an email
    assert [c[0] for c in calls] == ["webhook"]
    # The same 5xx on a read (safe to repeat) goes to the proxy.
    assert await client.call("crm.lead.get", {"id": 1}) == {"ID": "10"}


async def test_scope_gap_tries_the_next_endpoint_without_marking_it_down() -> None:
    calls: list = []
    no_scope = lambda _: httpx.Response(403, json={"error": "insufficient_scope"})  # noqa: E731
    client = FailoverBitrixClient([_endpoint("proxy", no_scope, calls), _endpoint("webhook", _ok, calls)])
    assert await client.call("tasks.task.add", {"fields": {}}) == {"ID": "10"}
    assert all(row["available"] for row in client.status())


# ------------------------------------------------------------------ form leads


def test_team_training_mapping_matches_the_support_team_lead_php() -> None:
    form = load_forms(None, None)["team-training-48h"]
    payload = {"full_name": "سارة أحمد", "phone": "0501234567", "email": "sara@elite.sa", "company": "النخبة",
               "employees": "22", "job_title": "مديرة المبيعات", "notes": "نحتاج تدريب سريع"}
    draft = form_lead_draft(form, "abc", payload, extract_contact(payload))
    assert draft.title == "النخبة" and draft.first_name == "سارة أحمد" and draft.position == "مديرة المبيعات"
    assert draft.last_name == ""  # whole name in the first name, not repeated
    assert draft.extra == {"UF_CRM_1763654826992": "22"} and draft.assignee_id == "16"
    assert draft.comments.startswith("نحتاج تدريب سريع")
    assert draft.phones == ("0501234567",)
    # Unlike lead.php: a source, and an origin that makes retries idempotent.
    assert draft.source_description.startswith("ابدأ تدريب فريقك") and draft.origin_id == "form:abc"
    assert draft.originator == FORMS_ORIGINATOR
    # In the Bitrix dialect: the support team's lead.php fields.
    fields = bitrix(None)._lead_fields(draft)
    assert fields["TITLE"] == "النخبة" and fields["NAME"] == "سارة أحمد" and fields["POST"] == "مديرة المبيعات"
    assert "LAST_NAME" not in fields and fields["ASSIGNED_BY_ID"] == 16
    assert fields["PHONE"] == [{"VALUE": "0501234567", "VALUE_TYPE": "WORK"}]
    assert fields["UF_CRM_1763654826992"] == "22" and fields["ORIGINATOR_ID"] == FORMS_ORIGINATOR
    assert form.public and form.allowed_origins == (
        "https://business.emasteryacademy.com",
        "https://mastery-business.pages.dev",  # the Astro site's Pages preview
    )


class FakeCrm:
    def __init__(self, existing=None, fail=None) -> None:
        self.existing, self.fail, self.added = existing, fail, []

    async def find_lead_by_origin(self, origin, originator="mastery-backend"):
        assert originator == FORMS_ORIGINATOR
        if self.fail:
            raise self.fail
        return self.existing

    async def add_lead(self, fields):
        self.added.append(fields)
        return 3500


class Repo:
    def __init__(self) -> None:
        self.marks, self.bumps = [], []

    async def mark_form_submission(self, submission_id, **values):
        self.marks.append(values)

    async def bump_form_bitrix_attempts(self, submission_id, error):
        self.bumps.append(error)


ROW = {
    "submission_id": "AAAA-1", "form_key": "team-training-48h", "bitrix_lead_id": None,
    "payload_json": json.dumps({"full_name": "سارة", "phone": "0501", "email": "s@x.sa", "company": "النخبة"}),
}
SETTINGS = SimpleNamespace(crm_forms="{}", crm_form_secrets="{}")


async def test_form_lead_is_created_once() -> None:
    repo, crm = Repo(), FakeCrm()
    assert await FormNotifier(repo, None, SETTINGS, crm=bitrix(crm)).sync_bitrix(ROW) == "created"
    assert crm.added[0]["ORIGIN_ID"] == "form:aaaa-1" and repo.marks[-1]["bitrix_lead_id"] == 3500
    # Retried after a timeout that had in fact created it: found by origin, not added again.
    repo2, crm2 = Repo(), FakeCrm(existing=3500)
    assert await FormNotifier(repo2, None, SETTINGS, crm=bitrix(crm2)).sync_bitrix(ROW) == "exists" and crm2.added == []


async def test_bitrix_down_is_recorded_for_the_worker_retry() -> None:
    repo = Repo()
    crm = FakeCrm(fail=BitrixError("crm.lead.list", "FEATURE_NOT_AVAILABLE_ON_CURRENT_PLAN"))
    assert await FormNotifier(repo, None, SETTINGS, crm=bitrix(crm)).sync_bitrix(ROW) == "failed"
    assert "FEATURE_NOT_AVAILABLE" in repo.bumps[0]
    off = {**ROW, "form_key": "unknown"}
    assert await FormNotifier(Repo(), None, SETTINGS, crm=bitrix(crm)).sync_bitrix(off) == "skipped"


# ------------------------------------------------------------------ scope gaps on the app proxy


class TaskCrm:
    def __init__(self) -> None:
        self.comments = []

    async def add_task(self, **kwargs):
        raise BitrixError("tasks.task.add", "insufficient_scope")

    async def add_comment(self, *, entity_type, entity_id, text):
        self.comments.append(text)
        return 77

    async def get_user(self, user_id):
        raise BitrixError("user.get", "insufficient_scope")

    async def get_lead(self, lead_id):
        return {"ID": str(lead_id), "TITLE": "النخبة", "ASSIGNED_BY_ID": "14"}


async def test_task_without_scope_becomes_a_timeline_comment_and_users_come_from_the_directory(monkeypatch) -> None:
    crm = TaskCrm()
    settings = SimpleNamespace(
        crm_users='{"14": {"NAME": "Ebrahim", "LAST_NAME": "", "EMAIL": "ebrahim@emasteryacademy.com"}}',
        crm_manager_user_id=None, crm_assignee_user_ids="14", bitrix24_domain="crm.example.com",
    )
    target = activities._Target(entity="lead", bitrix_id=3410, record=record("lead", {"ID": "3410", "ASSIGNED_BY_ID": "14"}), lead_row=None,
                                customer_email=None, customer_phone=None, customer_name="سارة", company="النخبة",
                                assigned_user_id=14)

    async def load_target(entity, bitrix_id, lead_id):
        return target

    monkeypatch.setattr(activities, "_crm", lambda: bitrix(crm, settings))
    monkeypatch.setattr(activities, "_settings", lambda: settings)
    monkeypatch.setattr(activities, "_load_target", load_target)
    ref = await activities._perform(
        {"action": "task", "entity": "lead", "bitrix_id": 3410,
         "params": {"title": "تواصل مع {company}", "description": "اتصل اليوم", "deadline": "2026-12-02T12:00:00+00:00"}},
        settings,
    )
    assert ref == "comment:77 (task scope unavailable)"
    assert crm.comments[0].startswith("📌 مهمة لـ Ebrahim") and "تواصل مع النخبة" in crm.comments[0]
